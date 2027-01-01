"""One read-only scenario through both catalog adapters and the comparison entry point."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

from core.permissions import Feature
from modules.plugin_manager import G2BulkClient, ReSellCodesClient
from modules.provider_comparison import compare_cached_provider_catalogs, normalize_game
from tests.resellcodes_fixture import save_rsc
from tests.base import Base, OWNER


class PlatformVoucherTests(Base):
    def test_fixed_codes_by_country_and_face(self):
        self.now = datetime.now(timezone.utc)
        ctx = self.perms.authorize(OWNER, Feature.PLUGINS)
        brands = {"Steam": "Steam Wallet", "PSN": "PlayStation Network",
                  "Xbox": "Xbox Gift Card", "Nintendo eShop": "Nintendo eShop",
                  "Apple iTunes": "App Store & iTunes", "Google Play": "Google Play"}
        categories, offers, products = {}, {}, []
        rsc = ReSellCodesClient("rsc_live_" + "0" * 48)
        for game, label in brands.items():
            category = dict(category_id=game.replace(" ", "_"), name=f"{label} (US)")
            rsc._get = AsyncMock(side_effect=lambda path, params: {"data": [category]})
            rows = asyncio.run(rsc.categories_for_game(game, family="gift_cards"))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rsc._get.call_args.args, ("/gift-cards/categories",))
            categories["gift_cards:" + game] = {"categories": rows}
            rsc._get = AsyncMock(return_value={"offers": [
                dict(card_id=game, name="10 USD", stock=3, price_usd="9.20")]})
            key = category["category_id"]
            offers["gift_cards:" + key] = dict(loaded_at=self.now.isoformat(),
                data=asyncio.run(rsc.category_offers(key, family="gift_cards")))
            rsc._get.assert_awaited_once_with(f"/gift-cards/categories/{key}/cards")
            products.append(dict(id=game, category_title=label + " United States",
                                 title={"PSN": "10$ PSN USA", "Apple iTunes": "Itunes 10$ US GiftCard",
                                        "Google Play": "10 USD Google Play USA"}.get(game, "USD 10.00"),
                                 unit_price=9.15, face_value=10, stock=-1))
        save_rsc(ctx.scope, dict(categories_by_game=categories,
                                                                      offers_by_category=offers))
        for index, (region, title, extra) in enumerate([
                ("UK", "10 GBP", {}), ("UK", "10 USD", {}), ("US", "10 GBP", {}),
                ("US", "$10", {}), ("", "10 USD", {}), ("US", "10 USD", {"region": "GB"}),
                ("US", "10 USD", {"face_value": 20}), ("US", "10 USD", {"type": "variable"}),
                ("US", "10 USD", {"deliveryType": "direct_topup"}), ("US", "Plus 10 USD", {}),
                ("US", "Game Key 10 USD", {}), ("US", "10 USD", {"min_quantity": 5})]):
            products.append(dict(id=str(index), category_title="PSN " + region, title=title,
                                 unit_price=1, stock=5, **extra))
        products.extend([dict(id="unknown", category_title="PSN US", title="10 USD", price=1, stock=2),
                         dict(id="pass", category_title="Xbox Game Pass US", title="10 USD", unit_price=1, stock=1),
                         dict(id="login", category_title="Steam Wallet Top Up US", title="10 USD", unit_price=1, stock=1),
                         dict(id="music", category_title="Apple Music US", title="10 USD", unit_price=1, stock=1),
                         dict(id="icloud", category_title="App Store iCloud+ US", title="10 USD", unit_price=1, stock=1),
                         dict(id="play-pass", category_title="Google Play Pass US", title="10 USD", unit_price=1, stock=1)])
        g2 = G2BulkClient()
        g2._get = AsyncMock(side_effect=lambda path: {"/v1/games": {"games": []},
                            "/v1/category": {"categories": []}, "/v1/products": {"products": products}}[path])
        ctx.scope.save_provider_catalog_cache("g2bulk_public", asyncio.run(g2.game_catalog()))
        for game in brands:
            result = compare_cached_provider_catalogs(ctx, game, "RUB")
            self.assertTrue(result["groups"], (game, result["unmatched"]))
            group, = result["groups"]
            self.assertTrue(group["confirmed"], group)
            self.assertEqual((group["region"], group["nominal"], group["delivery"]),
                             ("US", "10 USD", "gift_card_code"))
            self.assertEqual([o["price"] for o in group["offers"]], ["9.15", "9.20"])
            self.assertTrue(all(o.get("link_ref") for o in group["offers"]))
            if game == "PSN":
                unmatched = {o["source_id"]: o for o in result["unmatched"]["G2Bulk"]}
                self.assertEqual(unmatched["unknown"]["currency"], "?")
                self.assertEqual(unmatched["0"]["region"], "GB")
                self.assertIn("3", unmatched)
            else:
                self.assertEqual(result["candidate_count"], 2)
        for game in ("PUBG Mobile", "Mobile Legends", "Free Fire", "Roblox", "Genshin Impact"):
            self.assertEqual(normalize_game(game), game)

    def test_yupay_fixed_code_requires_explicit_country_and_exact_sku(self):
        self.now = datetime.now(timezone.utc)
        ctx = self.perms.authorize(OWNER, Feature.PLUGINS)
        ctx.scope.save_plugin_connection("yupay_reseller", "a" * 32)
        brand = {"name": "Steam Wallet", "category_slug": "gift-cards", "products": []}
        ids = [f"12345678-aaaa-4aaa-8aaa-{i:012d}" for i in range(1, 6)]
        def product(index, **changes):
            sku = dict(sku_id=ids[index], name="10 USD", kind="fixed", price_usd="8.90",
                       stock=4, region_code="US")
            sku.update(changes)
            return dict(name="Steam Gift Card US", product_id=str(index), required_fields=[], skus=[sku])
        brand["products"] = [product(0), product(1, region_code=None), product(2, region_code="GB"),
                             product(3, kind="unit", price_usd="0.1"), product(4, stock=None)]
        ctx.scope.save_provider_catalog_cache("yupay_reseller", {"credential_bound": True, "brands": [brand]}, expected_ref="a" * 32)
        ctx.scope.save_provider_catalog_cache("g2bulk_public", {
            "catalog_schema_version": 2, "products_currency": "USD", "categories": [],
            "products": [dict(id="other", category_title="Steam Wallet US", title="10 USD",
                              unit_price="9.1", currency="USD", api_unit_price=True, stock=3)]})
        result = compare_cached_provider_catalogs(ctx, "Steam")
        candidates = [offer for group in result["groups"] for offer in group["offers"]
                      if offer["provider"] == "YuPay"]
        # Every exact pair with a YuPay offer has a dedicated, matching US region.
        self.assertTrue(any(o["source_id"] == ids[0] for o in candidates), result)
        self.assertTrue(any(g["confirmed"] and {o["provider"] for o in g["offers"]} == {"YuPay", "G2Bulk"}
                            for g in result["groups"]), result)
        self.assertFalse(any(o["source_id"] in ids[1:4] for o in candidates))
        reference = {o["source_id"]: o for o in result["unmatched"]["YuPay"]}
        self.assertIn(ids[1], reference)
        self.assertIsNone(reference[ids[1]]["region"])
        self.assertIn(ids[2], reference)
        self.assertNotIn(ids[3], reference)
        self.assertIn(ids[4], reference)
        self.assertFalse(reference[ids[4]]["stock_known"])
