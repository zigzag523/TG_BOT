import unittest

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from tests.base import A, B, OWNER, Base, Plan
from tests.test_miniapp_server import TOKEN, signed_init_data

PRICES = "/api/shared-catalog/prices"
SOURCES = "/api/shared-catalog/sources"
SOURCE = SOURCES + "/mock-a"
ENABLE = {"mock": True, "enabled": True}


class CatalogApiCase(Base, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.give(A, Plan.ULTRA)
        service = BotService(self.repo, self.perms, self.users, self.lic, self.delivery_manager(), self.config)
        self.client = TestClient(TestServer(create_app(self.config, service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def request(self, tid, path, status=200, body=None, origin=None):
        headers = {"Authorization": "tma " + signed_init_data(tid),
                   "Origin": origin or str(self.client.make_url("/").origin())}
        async with self.client.request("GET" if body is None else "PUT", path,
                                       headers=headers, json=body) as response:
            self.assertEqual(response.status, status, await response.text())
            self.assertIn("no-store", response.headers["Cache-Control"])
            if status != 204:
                return await response.json()


class ProductionCatalogTests(CatalogApiCase):
    config_overrides = {"telegram_bot_token": TOKEN, "mock_mode": False}

    async def test_routes_absent_even_for_owner(self):
        await self.request(OWNER, PRICES, 404)
        await self.request(OWNER, SOURCES, 404)
        await self.request(OWNER, SOURCE, 404, ENABLE)


class SharedCatalogTests(CatalogApiCase):
    config_overrides = {"telegram_bot_token": TOKEN, "mock_mode": True}

    async def test_publication_and_byok_isolation(self):
        self.give(B, Plan.ULTRA)
        uid = self.repo.find_user_by_telegram_id(A).id
        self.repo.save_plugin_connection(uid, "demo", "a" * 32, '{"balance":777}')
        original = self.repo.get_plugin_connection(uid, "demo")
        registry = await self.request(OWNER, SOURCES)
        self.assertEqual([s["enabled"] for s in registry["sources"]], [False, False])
        notice = registry["notice"]
        self.assertIn("TEST", notice)
        self.assertTrue(all(s["currency"] == "TEST" for s in registry["sources"]))
        empty = {"mock": True, "notice": notice, "items": []}
        self.assertEqual(await self.request(A, PRICES), empty)
        await self.request(OWNER, SOURCE, 204, {**ENABLE, "price_minor": 12345})
        self.assertEqual(self.db.migrate(), [])
        for tid in (A, B):
            rows = (await self.request(tid, PRICES))["items"]
            self.assertEqual([(r["source"], r["sku"], r["price_minor"]) for r in rows],
                             [("mock-a", "a60", 12345), ("mock-a", "a120", 110)])
            for row in rows:
                self.assertEqual(set(row), {"mock", "source", "provider", "sku", "product",
                                            "currency", "price_minor", "expires_at"})
                self.assertEqual(row["currency"], "TEST")
                self.assertTrue(row["mock"])
        await self.request(OWNER, SOURCE, 204, {"mock": True, "enabled": False})
        self.assertEqual(await self.request(B, PRICES), empty)
        self.assertEqual(self.repo.get_plugin_connection(uid, "demo"), original)

    async def test_permissions(self):
        self.assertEqual((await self.client.get(PRICES)).status, 401)
        await self.request(B, PRICES, 403)
        await self.request(A, SOURCES, 403)
        await self.request(A, SOURCE + "?telegram_id=1", 403, ENABLE)
        await self.request(OWNER, SOURCE, 403, ENABLE, "https://invalid.example")
        self.assertEqual((await self.request(A, PRICES))["items"], [])

    async def test_strict_mock_input(self):
        for body in [{"enabled": True}, {**ENABLE, "mock": False}, {**ENABLE, "enabled": 1},
                     {**ENABLE, "api_key": "fixture"}, {**ENABLE, "balance": 30},
                     *({**ENABLE, "price_minor": p} for p in [None, True, -1, 0, 1.1, "10", 10**9])]:
            await self.request(OWNER, SOURCE, 400, body)
        await self.request(OWNER, SOURCES + "/live", 400, ENABLE)
        self.assertEqual((await self.request(A, PRICES))["items"], [])
