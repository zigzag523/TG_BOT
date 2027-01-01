"""Normal signed Mini App, real scoped repositories, synthetic Playerok boundary."""
import json
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from core.permissions import Feature
from modules.plugin_manager import PluginManager
from tests import test_stage102_provider_comparison as comparison
from tests.base import OWNER, A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data

ROOT = "/api/plugins/comparison"


class CardRoutes(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = {"mock_mode": False, "telegram_bot_token": TOKEN, "rate_limit_requests": 100}

    async def asyncSetUp(self):
        self.now = datetime.now(timezone.utc)
        cid = self.connect_test_account(OWNER, "store-A")
        self.ctx = self.perms.authorize(OWNER, Feature.PLUGINS)
        scope = self.ctx.scope
        comparison.ProviderComparisonStage102Tests._save_fox(self)
        comparison.ProviderComparisonStage102Tests._save_re_sell(self)
        for name, key, path in [
            ("foxreload_rest", "products_by_category", "fox-pubg-auto"),
            ("resellcodes_rest", "offers_by_category", "topups:pubg_mobile_auto"),
        ]:
            if not scope.get_plugin_connection(name):
                scope.save_plugin_connection(name, "a" * 32)
            payload = scope.get_provider_catalog_cache(name)["payload"]
            entry = payload[key][path]["data"]
            (entry.get("products") or entry["offers"])[0]["platform"] = "Mobile"
            scope.save_provider_catalog_cache(name, payload, expected_ref="a" * 32)
        item_id = "12345678-1234-1234-1234-123456789012"
        scope.update_settings({"commission_by_item": {item_id: 20}, "withdraw_fee_percent": 5})
        self.item = dict(id=item_id, name="PUBG Mobile 60 UC", price=150, status="APPROVED")
        client = SimpleNamespace(get_item=AsyncMock(return_value=self.item), verified_account_id=lambda: "store-A")
        self.svc.plugin_manager = PluginManager(self.repo, self.secrets)
        self.svc._api = AsyncMock(return_value=(self.ctx, cid, client))
        self.http = TestClient(TestServer(create_app(self.config, self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        self.headers = {"Authorization": "tma " + signed_init_data(OWNER),
                        "Origin": str(self.http.make_url("/").origin())}
        self.data = await self.catalog()
        self.body = dict(scope=self.data["item_scope"], item_id=item_id, game="PUBG Mobile")
        self.card = await self.post()
        self.refs = [o["link_ref"] for o in self.data["groups"][0]["offers"]]

    async def catalog(self):
        response = await self.http.get(ROOT, headers=self.headers)
        self.assertEqual(response.status, 200, await response.text())
        self.assertNotIn("a" * 32, await response.text())
        return await response.json()

    async def post(self, status=200, headers=None, **changes):
        response = await self.http.post(ROOT + "/item", json={**self.body, **changes},
                                        headers=self.headers if headers is None else headers)
        self.assertEqual(response.status, status, await response.text())
        self.assertIn("no-store", response.headers["Cache-Control"])
        if status == 200:
            return await response.json()

    async def test_preview(self):
        self.assertEqual(self.card["routes"], [])
        saved = await self.post(version=self.card["version"], routes=self.refs)
        self.assertFalse(saved["can_submit"])
        self.assertEqual((await self.post())["routes"], self.refs)
        self.ctx.scope.delete_plugin_connection("foxreload_rest")
        disconnected = await self.catalog()
        run = subprocess.run(["node", str(Path(__file__).with_name("supplier_item_scenario.mjs"))],
                             input=json.dumps(dict(data=self.data, card=self.card, saved=saved,
                                                   disconnected=disconnected)),
                             text=True, capture_output=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((await self.post(version=saved["version"], routes=[]))["routes"], [])
        await self.post(400, version=saved["version"], routes=self.refs)

    async def test_boundaries(self):
        save = dict(version=self.card["version"], routes=self.refs)
        await self.post(401, headers={}, **save)
        await self.post(403, headers={"Authorization": self.headers["Authorization"]}, **save)
        await self.post(403, headers={**self.headers, "Origin": "https://other.invalid"}, **save)
        await self.post(403, headers={**self.headers, "Authorization": "tma " + signed_init_data(A)}, **save)
        await self.post(403, scope="other", **save)
        await self.post(400, **save, price=1)
        for refs in [["v1-" + "0" * 64], self.refs * 2, [None]]:
            await self.post(400, version=save["version"], routes=refs)
        self.assertEqual((await self.post())["routes"], [])
        await self.post(**save)
        self.item["description"] = "another SKU"
        await self.post(400, **save)
        self.assertEqual((await self.post())["routes"], [])
        self.ctx.scope.update_settings({"stats_visible": False})
        await self.post(403)
        await self.post(403, **save)

    async def test_explicit_listing_conflict_cannot_save_new_routes(self):
        for title in ("Roblox 100 Robux", "PUBG Mobile 100 UC",
                      "PUBG Mobile 60 WOW Coins", "PUBG Mobile 60 UC Europe"):
            with self.subTest(title=title):
                self.item["name"] = title
                card = await self.post()
                self.assertEqual(card["compatibility_status"], "conflict" if title.startswith("Roblox") else "unverified")
                self.assertFalse(card["can_submit"])
                await self.post(400, version=card["version"], routes=self.refs)
                self.assertEqual((await self.post())["routes"], [])

    async def test_ambiguous_title_only_preview_and_removal_of_old_conflicting_routes(self):
        self.item["name"] = "Roblox or PUBG Mobile 100 Robux / 60 UC"
        card = await self.post()
        saved = await self.post(version=card["version"], routes=self.refs)
        self.assertEqual(saved["compatibility_status"], "unverified")
        self.assertFalse(saved["can_submit"])
        self.assertEqual(saved["routes"], self.refs)
        self.item["name"] = "Roblox 100 Robux"
        card = await self.post()
        # Simulate a historical compatibility-unverified preview persisted before this fix.
        self.ctx.scope.card_preview_routes(self.item["id"], "PUBG Mobile", card["version"], self.refs)
        self.assertEqual((await self.post())["routes"], self.refs)
        self.assertEqual((await self.post(version=card["version"], routes=[]))["routes"], [])
        await self.post(400, version=card["version"], routes=self.refs)


    async def test_historical_same_game_wrong_nominal_or_region_is_conflict_on_read(self):
        absent = "v1-" + "0" * 64
        for title, reason in (("PUBG Mobile 100 UC", "номинал"),
                              ("PUBG Mobile 60 WOW Coins", "единица товара"),
                              ("PUBG Mobile 60 UC Europe", "регион")):
            with self.subTest(title=title):
                self.item["name"] = title
                card = await self.post()
                refs = [*self.refs, absent]
                self.ctx.scope.card_preview_routes(self.item["id"], "PUBG Mobile", card["version"], refs)
                current = await self.post()
                self.assertEqual(current["compatibility_status"], "conflict")
                self.assertIn(reason, current["compatibility_reason"])
                self.assertEqual(current["routes"], refs)
                self.assertFalse(current["can_submit"])
                # Removal remains possible even if a historical ref no longer resolves.
                current = await self.post(version=card["version"], routes=[absent])
                self.assertEqual(current["compatibility_status"], "unverified")
                self.assertEqual(current["routes"], [absent])
                self.assertFalse(current["can_submit"])
                cleared = await self.post(version=card["version"], routes=[])
                self.assertEqual(cleared["routes"], [])
