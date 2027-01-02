"""One signed Mini App action with real cache, mocked upstreams and concurrent retries."""
from tests.foxreload_fixture import save_fox
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.services.plugin_ops import PluginOpsMixin
from modules.partner_catalogs import _cache_key, scoped_key
from modules.plugin_manager import PluginError, PluginManager
from tests.base import Base, OWNER
from tests.test_miniapp_server import TOKEN, signed_init_data


class ComparisonRefresh(Base):
    def test_partial_refresh(self):
        self.now = datetime.now(timezone.utc)
        shop = self.connect_test_account(OWNER, "mock-shop")
        service = PluginOpsMixin()
        service.perms = self.perms
        manager = service.plugin_manager = PluginManager(self.repo, Mock())
        scope = service._plugin_ctx(OWNER).scope
        for key in ("yupay_reseller", "resellcodes_rest", "foxreload_rest",
                    scoped_key(scope, "digiflazz"), "gamesdrop_9999"):
            scope.save_plugin_connection(key, "a" * 32)
        game = "PUBG Mobile"
        key = scoped_key(scope, "digiflazz")
        scope.save_provider_catalog_cache(_cache_key(key, scope.get_plugin_connection(key)),
                                          {"game": game, "rows": []})
        scope.save_provider_catalog_cache("resellcodes_rest", {
            "categories_by_game": {"topups:PUBG Mobile": {"categories": [
                {"category_id": name, "game": game, "fulfillment_type": "direct_topup"}
                for name in ("selected", "never-opened")]}},
            "offers_by_category": {"topups:selected": {"data": {"offers": []}}}}, expected_ref="a" * 32)
        save_fox(scope, {
            "categories_by_game": {game: {"categories": [{"id": "tree-only", "game": game}]}}})
        old = {"brands": [{"name": "old-price"}]}
        scope.save_provider_catalog_cache("yupay_reseller", old)
        with self.db.tx() as c:
            c.execute("UPDATE provider_catalog_cache SET last_success_at='2020-01-01T00:00:00Z' "
                      "WHERE provider_key='yupay_reseller'")
        manager.yupay_provider.execute = AsyncMock(side_effect=PluginError("unavailable", "private"))
        manager._resellcodes = Mock()
        offers = manager._resellcodes.return_value.category_offers = AsyncMock(return_value={"offers": []})
        manager.foxreload_catalog = AsyncMock(return_value={"categories":[{"id":"tree-only","game":game}]})
        manager.foxreload_category_products = AsyncMock(return_value={"cached": True})
        started, finish, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        refresh = service.miniapp_refresh_prices

        async def observed(actor, body):
            if started.is_set():
                joined.set()
            return await refresh(actor, body)

        service.miniapp_refresh_prices = observed

        async def public(*args):
            started.set()
            await finish.wait()
            return {"catalog_schema_version": 3, "games": [], "products": [], "categories": [],
                    "game_count": 0, "sku_count": 0, "product_count": 0}

        manager.g2bulk_provider.execute = AsyncMock(side_effect=public)

        async def scenario():
            config = replace(self.config, telegram_bot_token=TOKEN)
            async with TestClient(TestServer(create_app(config, service))) as client:
                headers = {"Authorization": "tma " + signed_init_data(OWNER),
                           "Origin": str(client.make_url("/").origin())}
                body = {"shop": str(shop), "game": game, "rsc": "topups:selected"}

                async def post(payload):
                    return await client.post("/api/plugins/comparison/refresh", headers=headers, json=payload)

                denied = await post(dict(body, shop="9999"))
                self.assertEqual(denied.status, 400)
                first = asyncio.create_task(post(body))
                await asyncio.wait_for(started.wait(), 3)
                second = asyncio.create_task(post(body))
                await asyncio.wait_for(joined.wait(), 3)
                finish.set()
                a, b = await asyncio.gather(first, second)
                self.assertEqual((a.status, b.status), (200, 200))
                result = await a.json()
                self.assertEqual(result, await b.json())
                self.assertNotIn("private", str(result))
                states = {row["provider"]: row["status"] for row in result["results"]}
                self.assertEqual(len(states), 13)
                self.assertEqual(states["G2Bulk"], "updated")
                self.assertEqual(states["YuPay"], "error")
                self.assertEqual(states["ReSellCodes"], "updated")
                self.assertEqual(states["FoxReload"], "cached")
                self.assertEqual(states["Digiflazz"], "cached")
                self.assertEqual(states["GamesDrop"], "disconnected")
                self.assertTrue(all(row["checked_at"] for row in result["results"]))
                self.assertEqual(scope.get_provider_catalog_cache("yupay_reseller")["payload"], old)
                self.assertEqual(scope.get_provider_catalog_cache("g2bulk_public")["sync_status"], "ok")
                repeat = await post(body)
                followup = {row["provider"]: row["status"] for row in (await repeat.json())["results"]}
                self.assertEqual(followup["G2Bulk"], "cached")
                self.assertEqual(followup["ReSellCodes"], "cached")
                self.assertEqual(followup["YuPay"], "limited")

        with patch("modules.comparison_refresh.manage_catalog", new_callable=AsyncMock) as partner:
            asyncio.run(scenario())
            partner.assert_not_awaited()
        manager.g2bulk_provider.execute.assert_awaited_once()
        manager.yupay_provider.execute.assert_awaited_once()
        offers.assert_awaited_once_with("selected", family="topups")
        self.assertEqual(manager.foxreload_category_products.await_count, 2)

    def test_voucher_refresh_uses_connected_yupay_read_only_catalog(self):
        shop = self.connect_test_account(OWNER, "mock-voucher-shop")
        service = PluginOpsMixin()
        service.perms = self.perms
        manager = service.plugin_manager = PluginManager(self.repo, Mock())
        scope = service._plugin_ctx(OWNER).scope
        scope.save_plugin_connection("yupay_reseller", "b" * 32)
        scope.save_plugin_connection(scoped_key(scope, "reloadly"), "c" * 32)
        manager.yupay_catalog = AsyncMock(return_value={"brands": []})
        manager.g2bulk_catalog = AsyncMock(return_value={"products": []})
        with patch("modules.comparison_refresh.manage_catalog", new_callable=AsyncMock) as partner:
            result = asyncio.run(service.miniapp_refresh_prices(OWNER, {"shop": str(shop), "game": "Steam"}))
            self.assertEqual(partner.await_args.args[2:], ("reloadly", "Steam", "refresh"))
            self.assertEqual(partner.await_count, 1)
        states = {row["provider"]: row["status"] for row in result["results"]}
        self.assertEqual(states["YuPay"], "updated")
        self.assertEqual(states["G2Bulk"], "updated")
        self.assertEqual(states["FoxReload"], "unsupported")
        self.assertEqual(states["Reloadly"], "updated")
        manager.yupay_catalog.assert_awaited_once()


    def test_refresh_discovers_both_rsc_roblox_families_without_manual_selection(self):
        shop = self.connect_test_account(OWNER, "mock-roblox-shop")
        service = PluginOpsMixin()
        service.perms = self.perms
        manager = service.plugin_manager = PluginManager(self.repo, Mock())
        scope = service._plugin_ctx(OWNER).scope
        scope.save_plugin_connection("resellcodes_rest", "b" * 32)
        manager.g2bulk_catalog = AsyncMock(return_value={"products":[]})
        async def discover(ctx, *, game, family):
            self.assertEqual(game, "Roblox")
            categories = [{"category_id":f"{family}-{i}", "game":game,
                           "fulfillment_type":"gift_card_code" if family == "gift_cards" else "direct_topup"}
                          for i in range(5 if family == "gift_cards" else 1)]
            payload = (ctx.scope.get_provider_catalog_cache("resellcodes_rest") or {}).get("payload", {})
            payload.setdefault("categories_by_game", {})[f"{family}:Roblox"] = {"categories":categories}
            ctx.scope.save_provider_catalog_cache("resellcodes_rest", payload)
            return {"categories":categories}
        manager.resellcodes_catalog = AsyncMock(side_effect=discover)
        manager.resellcodes_category_offers = AsyncMock(return_value={"offers":[]})
        result = asyncio.run(service.miniapp_refresh_prices(OWNER, {"shop":str(shop), "game":"Roblox"}))
        row = next(row for row in result["results"] if row["provider"] == "ReSellCodes")
        self.assertEqual((row["status"],row["done"],row["total"],row["skipped"]),("updated",3,3,3))
        self.assertEqual(manager.resellcodes_category_offers.await_count,3)
        self.assertEqual({call.kwargs["family"] for call in manager.resellcodes_category_offers.await_args_list}, {"gift_cards", "topups"})
        self.assertEqual(manager.resellcodes_catalog.await_count, 2)
