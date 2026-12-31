import unittest

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from database.models import Plan
from modules.partner_catalogs import PROVIDERS, _cache_key, scoped_key
from modules.platform_vouchers import BRANDS
from modules.plugin_manager import PluginManager
from modules.provider_comparison import MOBILE_GAMES
from tests.base import A, OWNER, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


class TestPartnerManagement(Base, unittest.IsolatedAsyncioTestCase):
    config_overrides = {"telegram_bot_token": TOKEN}

    async def asyncSetUp(self):
        # No secret store is available to the real service on this read path.
        service = BotService(self.repo, self.perms, self.users, self.lic, self.delivery_manager(),
                             self.config, plugin_manager=PluginManager(self.repo, None))
        self.client = TestClient(TestServer(create_app(self.config, service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def listing(self, actor, query=""):
        response = await self.client.get("/api/plugins" + query,
                                         headers={"Authorization": "tma " + signed_init_data(actor)})
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def test_latest_snapshot_scoped_to_shop_and_key_revision(self):
        shop = self.connect_test_account(OWNER)
        scope = self.scope(OWNER)
        key = scoped_key(scope, "topix")
        scope.save_plugin_connection(key, "a" * 32)
        cache_key = _cache_key(key, scope.get_plugin_connection(key))
        scope.save_provider_catalog_cache(cache_key, {"game": "Roblox", "rows": [{"raw": "private"}]})
        scope.mark_provider_catalog_sync_error(cache_key, "provider_timeout")
        result = await self.listing(OWNER, "?game=Steam&shop=999&telegram_id=999")
        roster = result["partner_management"]
        self.assertEqual(roster, (await self.listing(OWNER, "?game=Free+Fire"))["partner_management"])
        self.assertEqual(roster["shop"], str(shop))
        self.assertNotIn("private", str(result))
        self.assertNotIn("a" * 32, str(result))
        rows = {row["key"]: row for row in roster["rows"]}
        self.assertEqual(set(rows), set(PROVIDERS))
        for provider, row in rows.items():
            self.assertIn(row["action_game"], BRANDS if provider == "reloadly" else MOBILE_GAMES)
            self.assertEqual(row["connected"], provider == "topix")
        self.assertTrue(next(p for p in result["plugins"] if p["key"] == "topix")["connected"])
        self.assertEqual(rows["topix"]["snapshot_game"], "Roblox")
        self.assertEqual(rows["topix"]["snapshot_count"], 1)
        self.assertEqual(rows["topix"]["last_error_code"], "provider_timeout")
        self.assertTrue(rows["topix"]["loaded"])
        scope.save_plugin_connection(key, "b" * 32)
        changed = (await self.listing(OWNER))["partner_management"]
        self.assertFalse(any(row["loaded"] for row in changed["rows"]))
        second = self.connect_test_account(OWNER, "another")
        scope.update_settings({"active_connection_id": second})
        other = (await self.listing(OWNER, f"?shop={shop}"))["partner_management"]
        self.assertEqual(other["shop"], str(second))
        self.assertFalse(any(row["connected"] for row in other["rows"]))

    async def test_reloadly_mobile_snapshot_keeps_voucher_action(self):
        scope = self.scope(OWNER)
        key = scoped_key(scope, "reloadly")
        scope.save_plugin_connection(key, "d" * 32)
        cache_key = _cache_key(key, scope.get_plugin_connection(key))
        scope.save_provider_catalog_cache(cache_key, {"game": "Roblox", "rows": []})
        scope.mark_provider_catalog_sync_error(cache_key, "private_diagnostic")
        roster = (await self.listing(OWNER))["partner_management"]
        row = next(row for row in roster["rows"] if row["key"] == "reloadly")
        self.assertEqual(row["snapshot_game"], "Roblox")
        self.assertIn(row["action_game"], BRANDS)
        self.assertIsNone(row["last_error_code"])

    async def test_role_boundaries(self):
        self.assertEqual((await self.client.get("/api/plugins")).status, 401)
        self.give(A, Plan.ULTRA)
        scope = self.scope(A)
        for actor, role in [(7101, "operator"), (7102, "analyst")]:
            self.assertTrue(scope.team_member_add(actor, role))
            self.accept_team_invite(actor)
        scope.save_plugin_connection(scoped_key(scope, "reloadly"), "c" * 32)
        roster = (await self.listing(7101))["partner_management"]
        self.assertEqual({r["key"] for r in roster["rows"]}, set(PROVIDERS) - {"reloadly"})
        denied = await self.client.get("/api/plugins", headers={"Authorization": "tma " + signed_init_data(7102)})
        self.assertEqual(denied.status, 403)
