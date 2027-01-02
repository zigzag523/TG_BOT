import asyncio
import unittest
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from database.shared_catalog import SQLiteSharedCatalog
from bot.miniapp.server import create_app
from modules.procurement_preview import PRODUCTS, select_offer
from modules.procurement_sandbox.contracts import Offer, Result, Rule
from tests.base import A, B, Base, Plan
from tests.test_miniapp_server import TOKEN, signed_init_data

PATH = "/api/procurement/mock/preview"


class Selection(unittest.TestCase):
    product = PRODUCTS["demo-60"]
    valid = Offer("one", "sku", product, 90, 8, 2, "RUB", True, True, True, 150, 500, "1")

    rule = Rule(product, (("one", "sku"), ("one", "duplicate"), ("two", "sku")), 110, 110, 1)

    def test_incomplete_or_incompatible(self):
        cheap = replace(self.valid, base=1)
        rejected = [replace(cheap, **{key: value}) for key, value in (
            ("observed_at", 201), ("expires_at", 200), ("currency", "USD"), ("available", False),
            ("confirmed", None), ("orderable", False), ("fee", None), ("markup", -1), ("base", True),
            ("sku", "other"), ("provider", "personal"), ("version", "unknown"))]
        for field in vars(self.product):
            rejected.append(replace(cheap, product=replace(self.product, **{field: "other"})))
        self.assertEqual(select_offer(self.rule, [*rejected, self.valid], now=200, ceiling=100), self.valid)
        self.assertIsNone(select_offer(self.rule, [self.valid], now=400, ceiling=100))
        unknown = replace(self.product, variant="unknown")
        with self.assertRaises(ValueError):
            select_offer(replace(self.rule, product=unknown), [replace(self.valid, product=unknown)], now=200, ceiling=100)

    def test_only_confirmed_final_failures_allow_next(self):
        second = replace(self.valid, provider="two", base=80, fee=28)
        offers = [second, replace(self.valid, sku="duplicate"), self.valid]
        for state in ("SUCCESS", "UNKNOWN", "CANCELLED", "PENDING", "DECLINED", "REFUNDED"):
            attempts = [("one", Result(state))]
            self.assertIsNone(select_offer(self.rule, offers, now=200, ceiling=110, attempts=attempts))
            result = select_offer(self.rule, offers, now=200, ceiling=110, policy="NEXT", attempts=attempts)
            self.assertEqual(result, second if state in ("DECLINED", "REFUNDED") else None)
            self.assertIsNone(select_offer(self.rule, offers, now=200, ceiling=109, policy="NEXT", attempts=attempts))
        self.assertIsNone(select_offer(self.rule, offers, now=200, ceiling=110, policy="NEXT",
                                      attempts=[("zero", Result("UNKNOWN")), ("one", Result("REFUNDED"))]))

    def test_price_and_currency(self):
        foreign = replace(self.valid, currency="USD", base=1)
        self.assertIsNone(select_offer(self.rule, [foreign], now=200, ceiling=100))
        self.assertIsNone(select_offer(replace(self.rule, max_minor=99), [self.valid], now=200, ceiling=100))
        for invalid in (None, 99, True, 100.0):
            self.assertIsNone(select_offer(self.rule, [self.valid], now=200, ceiling=invalid))


class Preview(Base, unittest.IsolatedAsyncioTestCase):
    config_overrides = dict(mock_mode=True, telegram_bot_token=TOKEN, rate_limit_requests=100)
    body = dict(product="demo-60", ceiling=110)

    async def asyncSetUp(self):
        SQLiteSharedCatalog(self.db).seed_isolated_demo()
        for user in (A, B):
            self.give(user, Plan.ULTRA)
            self.connect_test_account(user, str(user))
        self.service = SimpleNamespace(perms=self.perms)
        self.client = TestClient(TestServer(create_app(self.config, self.service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def api(self, body, status=200, user=A):
        headers = {"Authorization": "tma " + signed_init_data(user), "Origin": str(self.client.make_url("/").origin())}
        response = await self.client.post(PATH, headers=headers, json=body)
        data = await response.json()
        self.assertEqual(response.status, status, data)
        self.assertIn("no-store", response.headers["Cache-Control"])
        return data

    async def test_manual_preview(self):
        data = await self.api(self.body)
        self.assertEqual((data["recommended"]["provider"], data["recommended"]["total"]), ("Demo-B", 100))
        self.assertEqual(data["alternatives"][0]["total"], 110)
        self.assertEqual((data["eligible"], data["checked"], data["policy"]), (2, 2, "STOP"))
        self.assertNotIn("sku", str(data))
        self.assertFalse(data["can_submit"])
        self.assertIsNone((await self.api(dict(self.body, ceiling=99)))["recommended"])
        single = await self.api(dict(self.body, product="demo-120", policy="NEXT"))
        self.assertEqual(single["message"], "Доступный вариант.")
        self.assertEqual(single["policy"], "NEXT")
        self.assertEqual(single["alternatives"], [])

    async def test_scope_and_expiry(self):
        rows = await asyncio.gather(*(self.api(self.body, user=u) for u in (A, B, A, B)))
        self.assertEqual(rows[:2], rows[2:])
        self.assertNotEqual(rows[0]["version"], rows[1]["version"])
        self.scope(A).set_active_connection(self.connect_test_account(A, "other"))
        new = await self.api(self.body)
        self.assertNotEqual(new["version"], rows[0]["version"])
        self.now += timedelta(minutes=5)
        self.assertNotEqual(new["version"], (await self.api(self.body))["version"])

    async def test_auth_and_input(self):
        self.assertEqual((await self.client.post(PATH, json=self.body)).status, 401)
        self.assertEqual((await self.client.post(PATH, json=self.body, headers={
            "Authorization": "tma " + signed_init_data(A)})).status, 403)
        await self.api(self.body, 403, 99999)
        for bad in (dict(ceiling=True), dict(ceiling=100.0), dict(provider="own"), dict(policy=""),
                    dict(attempts=[]), dict(product="unknown"), dict(connection_id=1), dict(total=1)):
            await self.api(dict(self.body, **bad), 400)
        await self.api({"product": "demo-60"}, 400)
        app = create_app(replace(self.config, mock_mode=False), self.service)
        self.assertNotIn(PATH, {r.canonical for r in app.router.resources()})
