"""Signed local YuPay V2 read paths; no network or real credentials."""
import httpx
from datetime import datetime, timezone
from uuid import UUID
from database.models import Plan
from modules.yupay_catalog import game_cache_key
from tests.test_miniapp_server import signed_init_data
from tests import test_yupay_readiness as fixture


class V2Catalog(fixture.OwnerReadiness):
    async def get_catalog(self, *, game="Roblox", force=False, status=200):
        r = await self.http.get("/api/plugins/yupay/catalog", params={"game": game, "refresh": str(int(force))},
            headers={"Authorization": "tma " + signed_init_data(fixture.OWNER)})
        self.assertEqual(r.status, status, await r.text())
        self.assertNotIn(fixture.KEY, await r.text())
        return await r.json()

    async def test_normal_v2_lookup_and_comparison_cache(self):
        self.now = datetime.now(timezone.utc)
        self.save()
        self.give(fixture.OWNER, Plan.ULTRA)
        scope = self.scope(fixture.OWNER)
        legacy = {"brands": [{"name": "Other game"}]}
        scope.save_provider_catalog_cache("yupay_reseller", legacy)
        self.responses = {
            "/merchant/v2/topups": {"brands": [fixture.BRAND, {"name": "Other", "slug": "other"}]},
            "/merchant/v2/vouchers": {"brands": [fixture.CARD]},
            "/merchant/v2/topups/roblox": {"brand": fixture.BRAND, "skus": [fixture.SKU, dict(fixture.SKU, sku_id=str(UUID(int=3)), price_usd=None)]},
            "/merchant/v2/vouchers/roblox-gift-cards": {"brand": fixture.CARD, "skus": [dict(fixture.GIFT, in_stock=False, fields=None, price_usd="9.7700")]},
        }
        result = await self.get_catalog()
        self.assertEqual(self.calls, list(self.responses))
        self.assertTrue(result["partial"])
        self.assertEqual((result["done"], result["total"], result["rejected_skus"]), (2, 2, 1))
        brands = {b["section"]: b for b in result["brands"]}
        self.assertEqual(brands["topups"]["products"][0]["skus"][0]["sku_id"], fixture.SKU["sku_id"])
        gift = brands["vouchers"]["products"][0]["skus"][0]
        self.assertFalse(gift["in_stock"])
        self.assertEqual(gift["stock"], 0)
        self.assertEqual(gift["price_usd"], "9.7700")
        self.assertEqual(scope.get_provider_catalog_cache("yupay_reseller")["payload"], legacy)
        self.assertIsNone(self.scope(fixture.A).get_provider_catalog_cache(game_cache_key("Roblox")))
        response = await self.http.get("/api/plugins/comparison", params={"game": "Roblox"}, headers={"Authorization": "tma " + signed_init_data(fixture.OWNER)})
        self.assertEqual(response.status, 200, await response.text())
        comparison = await response.json()
        self.assertTrue(comparison["stats"]["YuPay"]["connected"])
        self.assertEqual(comparison["stats"]["YuPay"]["brands_total"], 2)
        self.assertEqual(comparison["stats"]["YuPay"]["raw_offers"], 2)
        self.calls.clear()
        self.assertTrue((await self.get_catalog())["cached"])
        self.assertEqual(self.calls, [])
        self.responses["/merchant/v2/topups"] = httpx.Response(429)
        self.assertTrue((await self.get_catalog(force=True))["stale"])
        self.assertEqual(scope.get_provider_catalog_cache("yupay_reseller")["payload"], legacy)
        # Key rotation must invalidate only game-specific V2 snapshots; old key may not save.
        previous = scope.get_plugin_connection("yupay_reseller")["secret_ref"]
        self.save()
        self.assertIsNone(scope.get_provider_catalog_cache(game_cache_key("Roblox")))
        with self.assertRaises(ValueError):
            scope.save_provider_catalog_cache(game_cache_key("Roblox"), {}, expected_ref=previous)

    async def test_partial_catalog_rotates_and_preserves_last_good_other_brands(self):
        self.now = datetime.now(timezone.utc)
        self.save()
        self.give(fixture.OWNER, Plan.ULTRA)
        brands = [dict(fixture.BRAND, slug=f"roblox-{i}") for i in range(13)]
        self.responses = {"/merchant/v2/topups": {"brands": brands}, "/merchant/v2/vouchers": {"brands": []}}
        self.responses.update({f"/merchant/v2/topups/{b['slug']}": {"brand": b, "skus": [dict(fixture.SKU, sku_id=str(UUID(int=i+1)))]} for i,b in enumerate(brands)})
        a = await self.get_catalog(force=True)
        self.assertEqual((a["done"], a["total"], a["partial"]), (12, 13, True))
        self.assertEqual(len(self.calls), 14)
        self.calls.clear()
        b = await self.get_catalog(force=True)
        self.assertEqual(self.calls[2], "/merchant/v2/topups/roblox-12")
        self.assertEqual((b["done"], b["total"], b["complete"]), (13, 13, True))
        self.assertEqual(len(b["brands"]), 13)

    async def test_product_first_unclassified_brands_and_partial_refresh(self):
        self.save()
        self.give(fixture.OWNER, Plan.ULTRA)
        other = dict(name="Unclassified service", slug="other-game", region=None)
        third = dict(name="Third game", slug="third-game", region=None)
        self.responses = {
            "/merchant/v2/topups": {"brands": [other, third]},
            "/merchant/v2/vouchers": {"brands": []},
            "/merchant/v2/topups/other-game": {"brand": other, "skus": [fixture.SKU]},
            "/merchant/v2/topups/third-game": {"brand": third, "skus": [dict(fixture.SKU, sku_id=str(UUID(int=3)))]},
        }
        a = await self.get_catalog(game="catalogue")
        self.assertTrue(a["complete"])
        self.assertEqual({b["slug"] for b in a["brands"]}, {"other-game", "third-game"})
        self.assertEqual(a["done"], 2)
        self.assertIsNone(self.scope(fixture.A).get_provider_catalog_cache(game_cache_key("catalogue")))
        self.responses["/merchant/v2/topups/other-game"] = httpx.Response(503)
        b = await self.get_catalog(game="catalogue", force=True)
        self.assertTrue(b["partial"])
        self.assertEqual(b["done"], 1)
        self.assertTrue(next(x for x in b["brands"] if x["slug"] == "other-game")["last_refresh_failed"])
