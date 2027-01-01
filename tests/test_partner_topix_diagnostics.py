"""Independent supplier contract fixtures; no real provider requests."""
import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet
from bot.miniapp.server import create_app
from bot.services.plugin_ops import PluginOpsMixin
from core.permissions import Feature
from core.secret_store import EncryptedFileSecretStore
from modules.partner_catalogs import _topix, scoped_key, snapshot, _cache_key, manage_catalog
from tests.base import Base, OWNER
from tests.test_miniapp_server import TOKEN, signed_init_data

KEY = "mock-only-topix-key"
ORIGIN = "https://example.org"


class TestPartnerTopixDiagnostics(Base):
    def test_regional_and_robux_labels_not_dropped_or_ranked(self):
        calls = []

        def respond(request):
            body = json.loads(request.content)
            self.assertEqual(body["api_key"], KEY)
            self.assertEqual(request.headers["origin"], ORIGIN)
            if request.url.path.endswith("topix_games_data"):
                return httpx.Response(200, json={"code": "200", "info": {
                    "robux_viaid": "Robux by username|mock", "roblox": "Roblox gift card|mock",
                    "unknown": "Mobile Legends|mock", "roblox_region": "Roblox regional catalogue|mock",
                }})
            calls.append(body["game"])
            # Each enabled code is given a share of the display.
            return httpx.Response(200, json={str(i): i + .5 for i in range(1, 11)})

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                return await _topix(client, "Roblox", KEY, ORIGIN)

        rows = asyncio.run(run())
        self.assertEqual(calls, ["robux_viaid", "roblox", "roblox_region"])
        self.assertEqual(len(rows), 10)
        self.assertEqual({row["source_id"].split(":")[0] for row in rows}, set(calls))
        self.assertEqual(rows[0]["supplier_type"], "Robux by username")
        self.assertTrue(all(row["preview"] and row["delivery"] is None and row["stock"] is None for row in rows))

    def test_known_region_aliases_stay_reference_only(self):
        from modules.partner_catalogs import _topix_game_matches
        self.assertTrue(_topix_game_matches("Free Fire", "freefire_global", "Free Fire Global"))
        self.assertTrue(_topix_game_matches("Mobile Legends", "mlbb_small_global", "MLBB Small Global"))
        self.assertFalse(_topix_game_matches("Mobile Legends", "mlbb_adventure", "Mobile Legends Adventure"))
        self.assertFalse(_topix_game_matches("PUBG Mobile", "bgmi", "BGMI"))
        self.assertFalse(_topix_game_matches("PUBG Mobile", "pubgm", "PUBG Mobile PC"))
        self.assertFalse(_topix_game_matches("Roblox", "roblox", "Free Fire"))

    def test_signed_http_failure_preserves_encrypted_key_and_snapshot(self):
        shop = self.connect_test_account(OWNER, "mock-shop")
        service = PluginOpsMixin()
        service.perms = self.perms
        directory = Path(self.tmp.name) / "partner_secrets"
        store = EncryptedFileSecretStore(directory, Fernet.generate_key())
        service.plugin_manager = SimpleNamespace(secrets=store)
        ctx = service._plugin_ctx(OWNER)
        scope = ctx.scope
        provider = "topix"
        game = "Free Fire"
        key = scoped_key(scope, provider)
        asyncio.run(manage_catalog(ctx, store, provider, game, "connect", KEY, ORIGIN,
            reauthorize=lambda: self.perms.authorize(OWNER, Feature.PLUGINS, audit=False)))
        before_ref = scope.get_plugin_connection(key)["secret_ref"]
        before_bytes = {p.name: p.read_bytes() for p in directory.glob("*.secret")}
        latest_key = _cache_key(key, scope.get_plugin_connection(key))
        api_status = 200

        def respond(request):
            body = json.loads(request.content)
            self.assertEqual(body["api_key"], KEY)
            if api_status != 200:
                return httpx.Response(api_status, json={"code": str(api_status), "message": "private " + KEY})
            if request.url.path.endswith("topix_games_data"):
                return httpx.Response(200, json={"code": "200", "info": {"freefire_global": "Free Fire Global|mock"}})
            return httpx.Response(200, json={"110": 1.2})

        async def scenario():
            nonlocal api_status
            config = replace(self.config, telegram_bot_token=TOKEN)
            async with TestClient(TestServer(create_app(config, service))) as client:
                headers = {"Authorization": "tma " + signed_init_data(OWNER),
                           "Origin": str(client.make_url("/").origin())}
                body = {"provider": provider, "game": game, "action": "refresh", "shop": str(shop)}
                async def post():
                    return await client.post("/api/plugins/comparison/catalog", headers=headers, json=body)
                response = await post()
                self.assertEqual(response.status, 200)
                old = snapshot(scope, key, game)[1]["payload"]
                for status, code, expected in ((401, "provider_auth", 502), (403, "topix_forbidden", 502),
                                                (404, "provider_not_found", 502), (429, "provider_rate_limited", 429),
                                                (502, "provider_unavailable", 502)):
                    with self.subTest(status=status):
                        with self.db.tx() as c:
                            c.execute("UPDATE provider_catalog_cache SET last_attempt_at='2020-01-01T00:00:00+00:00' "
                                      "WHERE provider_key=?", (latest_key,))
                        api_status = status
                        response = await post()
                        self.assertEqual(response.status, expected)
                        result = await response.json()
                        self.assertEqual(result["error"], code)
                        self.assertNotIn(KEY, json.dumps(result))
                        self.assertNotIn("private", json.dumps(result))
                        cached = snapshot(scope, key, game)[1]
                        self.assertEqual(cached["last_error_code"], code)
                        self.assertEqual(cached["payload"], old)
                        self.assertEqual(scope.get_plugin_connection(key)["secret_ref"], before_ref)
                self.assertEqual(before_bytes, {p.name: p.read_bytes() for p in directory.glob("*.secret")})

        actual = httpx.AsyncClient
        with patch("modules.partner_catalogs.httpx.AsyncClient",
                   side_effect=lambda **kw: actual(transport=httpx.MockTransport(respond), **kw)):
            asyncio.run(scenario())
