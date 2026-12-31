"""Test the signed Mini App routes against the same synthetic manager as Termux."""
import asyncio
from dataclasses import replace
import unittest
from uuid import uuid4
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import PermissionService
from playerok.listener import ListenerManager
from playerok.mock import MockPlayerokService
from playerok.mock_auto import AutoDemo
from playerok.mock_ui import IsolatedMockManager
from tests.base import OWNER, A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data

ROOT = "/api/procurement/mock/auto"


class AutoHTTP(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = {"mock_mode": True, "telegram_bot_token": TOKEN, "rate_limit_requests": 100}

    async def asyncSetUp(self):
        self.mock = MockPlayerokService(self.db, True, self.repo.now_iso)
        ctx = self.perms.authorize_basic(OWNER)
        self.manager = IsolatedMockManager(self.repo, self.secrets, self.mock, self.config, ctx.user_id)
        self.addAsyncCleanup(self.manager.shutdown)
        self.cid = await self.manager.seed(ctx)
        self.engine = AutoDemo(self.perms, self.manager)
        listeners = ListenerManager(self.repo, self.manager, self.perms, procurement_sandbox=self.engine)
        self.service = BotService(self.repo, self.perms, self.users, self.lic, self.manager,
                                  self.config, mock=self.mock, listeners=listeners)
        self.http = TestClient(TestServer(create_app(self.config, self.service)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        self.headers = {"Authorization": "tma " + signed_init_data(OWNER),
                        "Origin": str(self.http.make_url("/").origin())}
        self.shop = {"connection_id": self.cid}
        self.item = {**self.shop, "item_id": "item-001"}
        self.rule = {**self.item, "enabled": True, "consent": True, "product": "demo-60",
                     "routes": [["Demo-A", "a60"], ["Demo-B", "b60"]],
                     "max_minor": 120, "daily_minor": 500, "daily_count": 2}
        self.event = {**self.item, "event_id": str(uuid4())}

    async def post(self, name, data, status=200, headers=None):
        response = await self.http.post(ROOT+"/"+name, json=data, headers=self.headers if headers is None else headers)
        self.assertEqual(response.status, status, await response.text())
        return await response.json()

    async def get(self, name, data=None, status=200):
        response = await self.http.get(ROOT+"/"+name, params=self.shop if data is None else data, headers=self.headers)
        self.assertEqual(response.status, status, await response.text())
        self.assertIn("no-store", response.headers["Cache-Control"])
        return await response.json()

    async def publish(self, key, enabled, **fields):
        response = await self.http.put("/api/shared-catalog/sources/" + key, headers=self.headers,
                                       json=dict(mock=True, enabled=enabled, **fields))
        self.assertEqual(response.status, 204, await response.text())

    async def manual(self, action, body, status=200):
        response = await self.http.post("/api/procurement/mock/" + action, headers=self.headers, json=body)
        self.assertEqual(response.status, status, await response.text())
        return await response.json()

    async def test_catalog_reprice_invalidates_preview_and_binds_both_flows(self):
        await self.post("setup", {})
        await self.post("rule", self.rule)
        params = dict(product="demo-60", ceiling=120, policy="STOP")
        old = await self.manual("preview", params)
        order = dict(**params, confirm=True, request_id=uuid4().hex, version=old["version"])
        await self.publish("mock-a", True, price_minor=95)
        await self.manual("execute", order, 409)
        self.assertEqual((await self.get("balance"))["balance"]["available"], 1000)
        prices = await self.http.get("/api/shared-catalog/prices", headers=self.headers)
        rows = (await prices.json())["items"]
        self.assertEqual({r["sku"]: r["price_minor"] for r in rows}, {"a60": 95, "b60": 100, "a120": 110})
        fresh = await self.manual("preview", params)
        self.assertEqual(fresh["recommended"]["total"], 95)
        result = await self.manual("execute", dict(order, version=fresh["version"]))
        self.assertEqual((result["provider"], result["total"]), ("Demo-A", 95))
        self.assertEqual((await self.post("paid", self.event))["status"], "delivered")
        self.assertEqual((await self.get("balance"))["balance"]["spent"], 190)

    async def test_changed_after_supplier_quote_before_reserve(self):
        await self.post("setup", {})
        await self.post("rule", dict(self.rule, routes=[["Demo-B", "b60"]]))
        account = self.engine._accounts["Demo-B"]
        quote = account.quote

        async def change(sku):
            old = await quote(sku)
            await self.publish("mock-b", True, price_minor=115)
            return old

        with patch.object(account, "quote", change):
            self.assertEqual((await self.post("paid", self.event))["status"], "no_verified_offer")
        self.assertFalse(account.orders)
        self.assertEqual((await self.get("balance"))["balance"]["available"], 1000)

    async def test_withdrawn_source_no_new_reserve(self):
        await self.post("setup", {})
        rule = dict(self.rule, routes=[["Demo-B", "b60"]])
        await self.post("rule", rule)
        await self.publish("mock-b", False)
        await self.post("rule", rule, 400)
        self.assertEqual((await self.get("capabilities", {}))["items"][0]["routes"], [["Demo-A", "a60"]])
        self.assertEqual((await self.post("paid", self.event))["status"], "no_verified_offer")
        await self.publish("mock-a", False)
        self.assertFalse((await self.get("capabilities", {}))["available"])
        for product in ("demo-60", "demo-120"):
            data = await self.manual("preview", dict(product=product, ceiling=120))
            self.assertIsNone(data["recommended"])
            self.assertFalse(data["can_submit"])
        self.assertEqual((await self.get("balance"))["balance"]["available"], 1000)

    async def test_signed_full_cycle_duplicate_and_reconcile(self):
        caps = await self.get("capabilities", {})
        self.assertIs(caps["available"], True)
        self.assertEqual(caps["balance"]["available"], 0)
        self.assertEqual(caps["items"][1]["routes"], [["Demo-A", "a120"]])
        setup = await self.post("setup", {})
        self.assertEqual(setup["currency"], "TEST")
        self.assertIs(setup["demo"], True)
        self.assertEqual(setup["items"][0]["routes"], self.rule["routes"])
        self.assertEqual(setup["balance"]["available"], 1000)
        self.assertIsNone((await self.get("rule", self.item))["rule"])
        await self.post("paid", self.event, 400)
        saved = await self.post("rule", self.rule)
        self.assertEqual(saved["rule"]["source"], "SHARED")
        self.assertEqual(saved["rule"]["net_bps"], 8000)
        self.assertEqual(saved, await self.get("rule", self.item))
        twin = await asyncio.gather(self.post("paid", self.event), self.post("paid", self.event))
        self.assertCountEqual([r["status"] for r in twin], ["UNKNOWN", "duplicate"])
        self.assertEqual((await self.get("balance"))["balance"]["held"], 100)
        self.assertEqual((await self.post("setup", {}))["balance"]["available"], 900)
        await self.publish("mock-b", False)
        self.assertEqual((await self.post("paid", self.event))["status"], "duplicate")
        case = {**self.shop, "deal_id": twin[0]["deal_id"]}
        self.assertEqual((await self.post("reconcile", case))["status"], "delivered")
        self.assertEqual((await self.post("reconcile", case))["status"], "ignored")
        history = await self.get("history")
        order, = history["orders"]
        self.assertEqual((order["provider"], order["total"], order["result"]), ("Demo-B", 100, "SUCCESS"))
        self.assertTrue(order["delivered_at"])
        self.assertNotIn("attempt_id", order)
        self.assertNotIn("chat_id", order)
        self.assertEqual((await self.get("balance"))["balance"],
                         dict(available=900, held=0, spent=100, loss=0))
        owner = self.perms.authorize_basic(OWNER)
        messages = self.mock.store.list_messages(owner.user_id)
        self.assertEqual(sum(m["text"].startswith("Демо •") for m in messages), 1)
        self.assertIsNone(owner.scope.get_deal_by_playerok_id(case["deal_id"]))
        self.assertIsNone((await self.post("rule", {**self.item, "enabled": False}))["rule"])
        await self.post("paid", {**self.item, "event_id": str(uuid4())}, 400)

    async def test_scope_identity_origin_and_mutation_rejections(self):
        await self.post("setup", {}, 401, {})
        await self.post("setup", {}, 403, {"Authorization": self.headers["Authorization"]})
        await self.post("setup", {}, 403, {**self.headers, "Origin": "https://foreign.example"})
        foreign = {**self.headers, "Authorization": "tma " + signed_init_data(A)}
        await self.post("setup", {}, 403, foreign)
        await self.post("setup", {"amount": 1}, 400)
        await self.post("rule", self.rule, 403, foreign)
        await self.get("history", {"connection_id": self.cid+1}, 403)
        await self.get("balance", {}, 400)
        for key in ("balance", "history", "rule"):
            response = await self.http.get(ROOT+"/"+key, params=self.shop, headers=foreign)
            self.assertEqual(response.status, 403)
        for change, status in ((dict(consent=1), 403), (dict(enabled="yes"), 403),
                               (dict(source="PERSONAL"), 400), (dict(connection_id=True), 400),
                               (dict(routes=[["other", "a60"]]), 400), (dict(product="demo-120"), 400),
                               (dict(item_id="*"), 400), (dict(daily_minor=0), 400),
                               (dict(total=1), 400), (dict(user_id=1), 400), (dict(max_minor=None), 400)):
            await self.post("rule", {**self.rule, **change}, status)
        await self.post("paid", {**self.event, "price": 10000}, 400)
        await self.post("paid", {**self.event, "event_id": "arbitrary"}, 400)
        await self.post("reconcile", {**self.shop, "deal_id": "deal-002"}, 400)
        self.assertEqual((await self.get("balance"))["balance"]["available"], 0)
        self.assertIsNone((await self.get("rule", self.item))["rule"])

    async def test_exact_item_route_uses_fresh_offer_only(self):
        from datetime import timedelta
        await self.post("setup", {})
        await self.post("rule", {**self.rule, "routes": [["Demo-A", "a60"]]})
        self.now += timedelta(minutes=5)
        self.assertEqual((await self.post("paid", self.event))["status"], "delivered")
        self.assertEqual((await self.get("balance"))["balance"]["spent"], 110)
        self.assertIsNone((await self.get("rule", {**self.shop, "item_id": "item-002"}))["rule"])
        await self.post("paid", {**self.event, "item_id": "item-002"}, 400)

    async def test_routes_absent_in_production_and_ordinary_mock(self):
        prod = replace(self.config, mock_mode=False)
        with self.assertRaises(PermissionError):
            AutoDemo(PermissionService(self.repo, prod), self.manager)
        with self.assertRaises(PermissionError):
            AutoDemo(self.perms, self.mgr)
        for config, service in ((prod, self.service), (self.config, self.svc)):
            app = create_app(config, service)
            self.assertFalse([r for r in app.router.resources() if r.canonical.startswith(ROOT)])
            async with TestClient(TestServer(app)) as http:
                for name in ("setup", "paid", "rule", "reconcile", "balance", "history", "capabilities"):
                    response = await http.request("GET" if name in ("balance", "history", "capabilities") else "POST",
                                                  ROOT+"/"+name, headers=self.headers)
                    self.assertEqual(response.status, 404)

    async def test_disable_pending_retains_spend_without_delivery(self):
        await self.post("setup", {})
        await self.post("rule", self.rule)
        pending = await self.post("paid", self.event)
        await self.post("rule", {**self.item, "enabled": False})
        result = await self.post("reconcile", {**self.shop, "deal_id": pending["deal_id"]})
        self.assertEqual(result["status"], "delivery_review")
        row, = (await self.get("history"))["orders"]
        self.assertIsNone(row["delivered_at"])
        self.assertEqual(row["review"], "delivery_review")
        self.assertEqual((await self.get("balance"))["balance"]["spent"], 100)

    async def test_second_fixture_requires_its_own_mapping(self):
        await self.post("setup", {})
        second = {**self.rule, "item_id": "item-002", "product": "demo-120"}
        await self.post("rule", second, 400)
        await self.post("rule", {**second, "routes": [["Demo-A", "a120"]]})
        response = await self.post("paid", {**self.event, "item_id": "item-002"})
        self.assertEqual(response["status"], "delivered")
        order, = (await self.get("history"))["orders"]
        self.assertEqual((order["item_id"], order["sku"]), ("item-002", "a120"))
