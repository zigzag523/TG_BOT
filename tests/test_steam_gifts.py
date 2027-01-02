import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.services.plugin_ops import PluginOpsMixin
from config import Config
from core.permissions import Feature
from modules.plugin_manager import PluginManager
from plugins.g2bulk_steam import SteamGifts
from tests.test_miniapp_server import TOKEN, signed_init_data

PATH = "/api/plugins/g2bulk/steam-gifts"


class SteamAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.now = 100
        self.game = dict(appid=42, name="Example", available=None, from_price=1,
                         store_url="https://example.invalid", secret="hidden")
        self.detail = dict(success=True, game=self.game, prices_checked_at="2026-12-24T08:00:00Z",
                           currency="USD", editions=[
                               dict(name="Base", sub_id=1, regions=[dict(region="TR", price=14.935),
                                                                   dict(region="US", price=19)]),
                               dict(name="Plus", sub_id=2, regions=[dict(region="TR", price=27)])])
        self.response = None

        def handle(request):
            self.calls.append(request)
            if self.response is not None:
                return self.response
            if request.url.path.endswith("/games"):
                return httpx.Response(200, json=dict(success=True, games=[self.game], page=1,
                                                     limit=24, has_more=False))
            return httpx.Response(200, json=self.detail)

        service = PluginOpsMixin()
        service.plugin_manager = PluginManager(None, None)
        service.plugin_manager.steam_gifts = SteamGifts(transport=httpx.MockTransport(handle),
                                                        clock=lambda: self.now)
        self.scope = SimpleNamespace(user_id=10, connection_id=11)
        self.auth = Mock(side_effect=lambda actor, feature: SimpleNamespace(telegram_id=actor, scope=self.scope))
        service.perms = SimpleNamespace(team_role_for=lambda actor: None, authorize=self.auth)
        config = Config(db_path=":memory:", owner_telegram_id=1, license_pepper="p"*32,
                        telegram_bot_token=TOKEN, rate_limit_requests=100)
        self.client = TestClient(TestServer(create_app(config, service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def get(self, suffix="", actor=777, method="GET"):
        headers = {"Authorization": "tma " + signed_init_data(actor)} if actor else {}
        return await self.client.request(method, PATH + suffix, headers=headers)

    async def test_search_signed_scope_and_expiry(self):
        query = "?search=Example+2&page=1&limit=24"
        result = await self.get(query)
        self.assertEqual(result.status, 200)
        self.auth.assert_called_once_with(777, Feature.PLUGINS)
        self.assertEqual((await result.json())["games"], [dict(appid=42, name="Example", available=None)])
        req, = self.calls
        self.assertEqual(str(req.url), "https://api.g2bulk.com/v1/steam/games?page=1&limit=24&search=Example+2")
        self.assertEqual(req.method, "GET")
        self.assertFalse(set(req.headers) & {"authorization", "cookie", "x-api-key"})
        await self.get(query)
        self.assertEqual(len(self.calls), 1)
        await self.get(query, actor=778)
        self.scope.connection_id = 12
        await self.get(query)
        self.now += 121
        await self.get(query)
        self.assertEqual(len(self.calls), 4)
        self.auth.side_effect = PermissionError("denied")
        self.assertEqual((await self.get(query)).status, 403)
        self.assertEqual(len(self.calls), 4)

    async def test_detail_exact_packages(self):
        self.game["available"] = True
        body = await (await self.get("/42")).json()
        self.assertEqual(str(self.calls[0].url), "https://api.g2bulk.com/v1/steam/games/42")
        self.assertEqual(body["currency"], "USD")
        self.assertFalse(body["orderable"])
        self.assertNotIn("hidden", str(body))
        self.assertNotIn("from_price", str(body))
        self.assertEqual(body["prices_checked_at"], self.detail["prices_checked_at"])
        self.assertEqual([(e["sub_id"], r["region"], r["indicative_price"]) for e in body["editions"]
                          for r in e["regions"]], [(1, "TR", "14.935"), (1, "US", "19"), (2, "TR", "27")])

    async def test_currency_and_duplicate_identity_fail_closed(self):
        self.detail.pop("currency")  # The public example does not have a currency field.
        body = await (await self.get("/42")).json()
        self.assertEqual(body["currency"], "USD")
        self.assertFalse(body["orderable"])
        self.now += 121
        for detail in (dict(self.detail, currency="EUR"),
                       dict(self.detail, editions=[dict(name="Base", sub_id=1,
                           regions=[dict(region="US", price=19, currency="EUR")])])):
            self.response = httpx.Response(200, json=detail)
            self.assertEqual((await self.get("/42")).status, 502)
        self.response = httpx.Response(200, json=dict(success=True, games=[self.game, self.game],
                                                     page=1, limit=24, has_more=False))
        self.assertEqual((await self.get()).status, 502)

    async def test_reject_before_upstream(self):
        self.assertEqual((await self.get(actor=None)).status, 401)
        for method in ("POST", "DELETE", "HEAD"):
            self.assertEqual((await self.get(method=method)).status, 405)
        for suffix in ("?page=0", "?limit=49", "?search=https://example.org", "?search=" + "a"*81,
                       "?page=1&page=1", "?user_id=2", "/42?search=x", "/0", "/-1", "/43x", "/4294967296"):
            self.assertEqual((await self.get(suffix)).status, 400, suffix)
        self.assertFalse(self.calls)

    async def test_errors_not_cached(self):
        for response in [httpx.Response(302, headers={"location": "https://example.invalid"}),
                         httpx.Response(200, content=b"x"*262145),
                         httpx.Response(200, json=dict(self.detail, success=False)),
                         httpx.Response(200, json=dict(self.detail, game=dict(self.game, appid=13))),
                         httpx.Response(200, json=dict(self.detail, game=dict(self.game, available=1))),
                         httpx.Response(200, json=dict(self.detail, prices_checked_at="yesterday")),
                         httpx.Response(200, json=dict(self.detail, editions=self.detail["editions"]*2))]:
            self.response = response
            self.assertEqual((await self.get("/42")).status, 502)
        self.assertEqual(len(self.calls), 7)
        self.response = httpx.Response(404)
        self.assertEqual((await self.get("/42")).status, 404)
        self.response = None
        self.detail["prices_checked_at"] = None
        self.assertIsNone((await (await self.get("/42")).json())["prices_checked_at"])

    async def test_cooldown_and_local_limit(self):
        self.response = httpx.Response(429, headers={"retry-after": "15"})
        self.assertEqual((await (await self.get()).json())["retry_after"], 15)
        self.assertEqual((await self.get("/42")).status, 429)
        self.assertEqual(len(self.calls), 1)
        self.now += 16
        self.response = None
        for i in range(11):
            self.assertEqual((await self.get("?search=test" + str(i))).status, 200)
        self.assertEqual((await self.get("/42")).status, 429)
        self.assertEqual(len(self.calls), 12)
