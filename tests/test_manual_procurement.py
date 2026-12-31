import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from database.shared_catalog import SQLiteSharedCatalog
from bot.miniapp.server import create_app
from modules.procurement_sandbox.contracts import MockSupplier
from playerok.mock import MockPlayerokClient, MockPlayerokStore
from playerok.mock_procurement import MockProcurement
from tests.base import A, B, Base, Plan
from tests.test_miniapp_server import TOKEN, signed_init_data

ROOT = "/api/procurement/mock/"


class Manual(Base, unittest.IsolatedAsyncioTestCase):
    config_overrides = dict(mock_mode=True, telegram_bot_token=TOKEN, rate_limit_requests=100)

    async def asyncSetUp(self):
        SQLiteSharedCatalog(self.db).seed_isolated_demo()
        manager = self.delivery_manager()
        for user in (A, B):
            self.give(user, Plan.ULTRA)
            uid = self.scope(user).user_id
            cid = self.connect_test_account(user, f"mock-account-{uid}")
            ctx = self.perms.authorize_basic(user)
            client = MockPlayerokClient(MockPlayerokStore(self.db), uid)
            shop = ctx.scope.get_connection(cid)
            manager._install_verified_client(ctx, cid, shop.credentials_ref, shop.playerok_account_id, client)
            if user == A:
                self.ctx, self.client = ctx, client
        self.engine = MockProcurement(self.perms, manager, {})
        self.service = SimpleNamespace(perms=self.perms, connections=manager)
        self.http = TestClient(TestServer(create_app(self.config, self.service)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    async def api(self, path, body, status=200, user=A):
        headers = {"Authorization": "tma " + signed_init_data(user), "Origin": str(self.http.make_url("/").origin())}
        response = await self.http.post(ROOT + path, json=body, headers=headers)
        data = await response.json()
        self.assertEqual(response.status, status, data)
        return data

    async def quote(self, policy="STOP", cap=110):
        body = dict(product="demo-60", ceiling=cap, policy=policy)
        preview = await self.api("preview", body)
        self.assertTrue(preview["can_submit"])
        return dict(body, version=preview["version"], request_id="a"*32, confirm=True)

    async def test_atomic_and_shared(self):
        await self.engine.open_demo(self.ctx, self.client, 120)
        body = await self.quote()
        await asyncio.gather(*(self.api("execute", body) for _ in range(4)))
        status = await self.api("status", dict(request_id=body["request_id"]))
        self.assertEqual((status["state"], status["total"]), ("SUCCESS", 100))
        self.assertEqual((await self.engine.balance(self.ctx, self.client)).available, 20)
        await self.api("execute", dict(body, request_id="b"*32), 409)
        self.now += timedelta(minutes=2)
        self.assertEqual(await self.api("execute", body), status)
        await self.api("execute", dict(await self.quote(), request_id="c"*32), 409)
        with self.db.tx(False) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mock_procurement_orders").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mock_playerok_deals").fetchone()[0], 0)

    async def test_consent_and_isolation(self):
        body = await self.quote()
        await self.api("execute", dict(body, confirm=1), 400)
        await self.api("execute", dict(body, ceiling=111), 409)
        await self.api("execute", body, 409, B)
        await self.api("execute", body)
        await self.api("execute", dict(body, policy="NEXT"), 409)
        await self.api("status", dict(request_id=body["request_id"]), 404, B)
        self.now += timedelta(minutes=2)
        await self.api("execute", dict(body, request_id="b"*32), 409)

    async def test_lost_response(self):
        body = await self.quote("NEXT")
        original = MockSupplier.submit

        async def lost(supplier, attempt, offer):
            await original(supplier, attempt, offer)
            raise TimeoutError

        with patch.object(MockSupplier, "submit", lost):
            first = await self.api("execute", body)
        self.assertEqual((first["state"], first["balance"]["held"]), ("UNKNOWN", 100))
        with patch.object(MockSupplier, "submit") as submit:
            self.assertEqual(await self.api("execute", body), first)
            self.now += timedelta(minutes=2)
            await self.api("execute", dict(await self.quote(), request_id="b"*32), 409)
            rows = await asyncio.gather(*(self.api("reconcile", dict(request_id=body["request_id"])) for _ in range(2)))
            submit.assert_not_called()
        self.assertEqual(rows[0]["balance"]["spent"], 100)
        self.assertEqual(rows[1]["state"], "SUCCESS")

    async def test_no_receipt_and_revoked_connection(self):
        body = await self.quote("NEXT")
        key = dict(request_id=body["request_id"])
        with patch.object(MockSupplier, "submit", side_effect=TimeoutError) as submit:
            first = await self.api("execute", body)
            self.assertEqual(first["state"], "UNKNOWN")
            self.assertEqual(await self.api("reconcile", key), first)
            self.assertEqual(await self.api("execute", body), first)
            submit.assert_awaited_once()
        self.service.connections._verified_clients.clear()
        await self.api("status", key, 403)
        await self.api("execute", body, 403)

    async def test_fallback(self):
        original = MockSupplier.submit
        for i, (policy, cap, state, expected) in enumerate((
                ("STOP", 110, "DECLINED", "DECLINED"), ("NEXT", 109, "REFUNDED", "REFUNDED"),
                ("NEXT", 110, "DECLINED", "SUCCESS"), ("NEXT", 110, "REFUNDED", "SUCCESS"))):
            async def refuse(supplier, attempt, offer):
                if offer.provider == "Demo-B":
                    supplier.outcome = state
                return await original(supplier, attempt, offer)

            self.now += timedelta(minutes=1)
            body = dict(await self.quote(policy, cap), request_id=str(i)*32)
            with patch.object(MockSupplier, "submit", refuse):
                row = await self.api("execute", body)
            self.assertEqual(row["state"], expected)
            self.assertEqual(row["sequence"], 2 if expected == "SUCCESS" else 1)
        self.assertEqual(row["balance"]["spent"], 220)
        orders = (await self.api("history", {}))["orders"]
        self.assertEqual(len(orders), 4)
        self.assertEqual((orders[0]["state"], orders[0]["provider"], orders[0]["total"]), ("SUCCESS", "Demo-A", 110))

    async def test_history_recovers_lost_response_after_reopen(self):
        original = MockSupplier.submit

        async def lost(supplier, attempt, offer):
            await original(supplier, attempt, offer)
            raise TimeoutError

        with patch.object(MockSupplier, "submit", lost):
            await self.api("execute", await self.quote())
        await self.http.close()
        self.http = TestClient(TestServer(create_app(self.config, self.service)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        with patch.object(MockSupplier, "submit") as submit:
            page = await self.api("history", {})
            self.assertIsNone(page["next_cursor"])
            order, = page["orders"]
            self.assertEqual(set(order), {"request_id", "product", "state", "provider", "total", "timestamp"})
            self.assertEqual(order["state"], "UNKNOWN")
            self.assertEqual(order["timestamp"], int(self.now.timestamp()))
            await self.api("reconcile", {"request_id": order["request_id"]})
            self.assertEqual((await self.api("history", {}))["orders"][0]["state"], "SUCCESS")
            submit.assert_not_called()

    async def test_history_scope_and_pagination(self):
        for i, product in enumerate(("demo-60", "demo-120")):
            params = dict(product=product, ceiling=110, policy="STOP")
            quote = await self.api("preview", params)
            await self.api("execute", dict(params, request_id=str(i)*32, confirm=True, version=quote["version"]))
        page = await self.api("history", {"limit": 1})
        cursor = page["next_cursor"]
        self.assertEqual(cursor, "1"*32)
        self.assertEqual(page["orders"][0]["product"], "demo-120")
        last = await self.api("history", {"cursor": cursor, "limit": 1})
        self.assertEqual(last["orders"][0]["product"], "demo-60")
        self.assertIsNone(last["next_cursor"])
        self.assertEqual((await self.api("history", {}, user=B))["orders"], [])
        await self.api("history", {"cursor": cursor}, 400, B)
        for body in ({"limit": True}, {"limit": 51}, {"limit": 0}, {"cursor": 1}, {"user_id": 1}):
            await self.api("history", body, 400)
        cid = self.connect_test_account(A, "another-shop")
        self.scope(A).set_active_connection(cid)
        ctx = self.perms.authorize_basic(A)
        shop = ctx.scope.get_connection(cid)
        client = MockPlayerokClient(MockPlayerokStore(self.db), ctx.user_id)
        with patch.object(client, "verified_account_id", return_value=shop.playerok_account_id):
            self.service.connections._install_verified_client(ctx, cid, shop.credentials_ref, shop.playerok_account_id, client)
            self.assertEqual((await self.api("history", {}))["orders"], [])
        self.service.connections._verified_clients.clear()
        await self.api("history", {}, 403)

    async def test_production_404(self):
        async with TestClient(TestServer(create_app(replace(self.config, mock_mode=False), self.service))) as http:
            for action in ("preview", "execute", "status", "reconcile", "history"):
                self.assertEqual((await http.post(ROOT + action, json={})).status, 404)
