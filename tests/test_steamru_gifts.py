import hashlib
import hmac
import json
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
from modules.steamru_gifts import SteamRuGifts
from tests.test_miniapp_server import TOKEN, signed_init_data

PATH = "/api/plugins/steamru/steam-gifts"


class SteamRuGiftAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.now = 100
        self.credentials = ["synthetic-key-123", "synthetic-secret-456"]
        self.secret_store = Mock()
        self.secret_store.get.return_value = json.dumps(self.credentials)
        self.connection = {"status": "active", "secret_ref": "revision-a"}
        self.scope = SimpleNamespace(user_id=10, connection_id=11, get_plugin_connection=Mock(
            side_effect=lambda key: self.connection if key == "steamru_11" else None))
        self.role = None
        self.game = dict(app_id=42, name="Example", image="https://ignored.invalid", secret="hidden")
        self.card = dict(**self.game, editions=[dict(edition="base", name="Base", regions=[
            dict(code="CIS", countries=["KG", "KZ"], price_usd=9.889),
            dict(code="TR", countries=["TR"], price_usd=7.5)])])
        self.response = None

        def handle(request):
            self.calls.append(request)
            if self.response is not None:
                return self.response
            data = (dict(games=[self.game], page=1, per_page=24, total=1, total_pages=1)
                    if request.url.path.endswith("/gifts") else self.card)
            return httpx.Response(200, json=dict(ok=True, data=data))

        service = PluginOpsMixin()
        service.plugin_manager = PluginManager(None, self.secret_store)
        service.plugin_manager.steamru_gifts = SteamRuGifts(self.secret_store, transport=httpx.MockTransport(handle),
                                                          clock=lambda: self.now)
        self.auth = Mock(side_effect=lambda actor, feature: SimpleNamespace(telegram_id=actor, user_id=10,
                         scope=self.scope, team_role=self.role))
        service.perms = SimpleNamespace(team_role_for=lambda actor: self.role, authorize=self.auth)
        config = Config(db_path=":memory:", owner_telegram_id=1, license_pepper="p"*32,
                        telegram_bot_token=TOKEN, rate_limit_requests=100)
        self.client = TestClient(TestServer(create_app(config, service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def get(self, suffix="?shop=11", actor=777, method="GET"):
        headers = {"Authorization": "tma " + signed_init_data(actor)} if actor else {}
        return await self.client.request(method, PATH + suffix, headers=headers)

    async def test_search_signed_existing_key_and_revision_cache(self):
        query = "?shop=11&search=Example&page=1&limit=24"
        response = await self.get(query)
        self.assertEqual(response.status, 200)
        self.auth.assert_called_once_with(777, Feature.PLUGINS)
        self.secret_store.get.assert_called_once_with("revision-a", 10)
        self.assertEqual((await response.json())["games"], [dict(appid=42, name="Example", available=None)])
        req, = self.calls
        self.assertEqual(req.method, "GET")
        self.assertEqual(req.url.host, "api.steam.ru")
        self.assertEqual(req.url.path, "/api/reseller/v1/catalog/gifts")
        self.assertEqual(dict(req.url.params), {"page":"1", "search":"Example", "per_page":"24"})
        self.assertEqual(req.headers["X-Reseller-Key"], self.credentials[0])
        message = "\n".join((req.method, req.url.raw_path.decode("ascii"), req.headers["X-Reseller-Timestamp"],
                             req.headers["X-Reseller-Nonce"], hashlib.sha256(req.content).hexdigest()))
        self.assertEqual(req.headers["X-Reseller-Signature"], hmac.new(
            self.credentials[1].encode(), message.encode(), hashlib.sha256).hexdigest())
        self.assertNotIn(self.credentials[1], repr(req.headers))
        await self.get(query)
        self.assertEqual(len(self.calls), 1)
        self.connection = dict(self.connection, secret_ref="revision-b")
        await self.get(query)
        self.assertEqual(len(self.calls), 2)
        self.connection = None
        self.assertEqual((await self.get(query)).status, 409)
        self.assertEqual(len(self.calls), 2)
        self.secret_store.put.assert_not_called()
        self.secret_store.delete.assert_not_called()

    async def test_detail_keeps_provider_edition_and_countries(self):
        body = await (await self.get("/42?shop=11")).json()
        self.assertEqual(body["provider"], "steamru")
        self.assertEqual(body["currency"], "USD")
        self.assertIsNone(body["prices_checked_at"])
        self.assertFalse(body["orderable"])
        self.assertEqual(body["editions"], [dict(edition_id="base", name="Base", regions=[
            dict(region="CIS", countries=["KG", "KZ"], indicative_price="9.889"),
            dict(region="TR", countries=["TR"], indicative_price="7.5")])])
        self.assertNotIn("sub_id", str(body))
        self.assertNotIn("hidden", str(body))
        self.assertNotIn(self.credentials[0], str(body))

    async def test_deny_before_reading_key_or_network(self):
        self.assertEqual((await self.get(actor=None)).status, 401)
        self.assertEqual((await self.get("?shop=12")).status, 400)
        self.assertEqual((await self.get("?shop=11&user_id=2")).status, 400)
        self.assertEqual((await self.get("/42?shop=11&search=x")).status, 400)
        self.assertEqual((await self.get(method="POST")).status, 405)
        self.role = "operator"
        self.assertEqual((await self.get()).status, 403)
        self.secret_store.get.assert_not_called()
        self.assertFalse(self.calls)

    async def test_malformed_responses_and_provider_auth(self):
        for data in (dict(self.card, app_id=43), dict(self.card, editions=self.card["editions"]*2),
                     dict(self.card, name=self.credentials[0]), dict(self.card, currency="RUB")):
            self.response = httpx.Response(200, json=dict(ok=True, data=data))
            response = await self.get("/42?shop=11")
            self.assertEqual(response.status, 502)
            self.assertNotIn(self.credentials[0], await response.text())
        self.response = httpx.Response(403, json={"error": {"message": self.credentials[1]}})
        response = await self.get("/42?shop=11")
        self.assertEqual(response.status, 502)
        self.assertNotIn(self.credentials[1], await response.text())
        self.response = httpx.Response(429, headers={"Retry-After": "15"})
        self.assertEqual((await self.get()).status, 429)
        before = len(self.calls)
        self.assertEqual((await self.get("/42?shop=11")).status, 429)
        self.assertEqual(len(self.calls), before)
        self.now += 16
        self.response = None
        self.assertEqual((await self.get("/42?shop=11")).status, 200)
