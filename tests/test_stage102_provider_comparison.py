from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from core.permissions import Feature
from modules.plugin_manager import KOSellClient, PluginError
from modules.provider_comparison import (
    compare_cached_provider_catalogs,
    normalize_delivery,
    normalize_region,
    parse_denomination,
    _build_pairs,
    _infer_yupay_delivery,
    _stock,
)
from tests.base import Base, OWNER


class ProviderComparisonStage102Tests(Base):
    def setUp(self):
        super().setUp()
        # Provider snapshots must be fresh for tests that exercise price ranking.
        self.now = datetime.now(timezone.utc)
        self.ctx = self.perms.authorize(OWNER, Feature.PLUGINS)

    def _save_re_sell(self, region: str = "GLOBAL"):
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {
            "categories_by_game": {
                "topups:PUBG Mobile": {"categories": [{
                    "category_id": "pubg_mobile_auto", "game": "PUBG Mobile",
                    "name": f"PUBG Mobile {region} Auto", "region": region,
                    "variant": "Auto", "fulfillment_type": "direct_topup",
                }]}
            },
            "offers_by_category": {
                "topups:pubg_mobile_auto": {"data": {"offers": [{
                    "offer_id": "60_uc", "name": "60 UC", "price_usd": "0.9000", "stock": 4,
                    "platform": "mobile",
                }]}}
            },
        })

    def _save_fox(self, region: str = "GLOBAL"):
        self.ctx.scope.save_provider_catalog_cache("foxreload_rest", {
            "categories_by_game": {
                "PUBG Mobile": {"categories": [{
                    "id": "fox-pubg-auto", "game": "PUBG Mobile",
                    "name": f"PUBG Mobile {region} Auto",
                }]}
            },
            "products_by_category": {
                "fox-pubg-auto": {"data": {
                    "game": "PUBG Mobile", "currency": "RUB",
                    "category": {"id": "fox-pubg-auto", "name": f"PUBG Mobile {region} Auto"},
                    "products": [{
                        "id": "fox-60-uc", "name": "PUBG Mobile 60 UC", "price": "75.00",
                        "currency": "RUB", "quantity": 3, "deliveryType": "direct_topup", "platform": "mobile",
                    }],
                }}
            },
        })

    def test_verified_item_pair_margin_and_single_refresh(self):
        import json
        import shutil
        import subprocess
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import ANY, AsyncMock

        from bot.services.plugin_ops import PluginOpsMixin
        from core.permissions import AccessDenied

        connection = self.connect_test_account(OWNER, "store-A")
        self.ctx = self.perms.authorize(OWNER, Feature.PLUGINS)
        self._save_fox()
        # A lone supplier must have precise platform metadata; missing fields
        # are not upgraded by owner confirmation or a price alone.
        cache = self.ctx.scope.get_provider_catalog_cache("foxreload_rest")["payload"]
        product = cache["products_by_category"]["fox-pubg-auto"]["data"]["products"][0]
        product["platform"] = "Mobile"
        self.ctx.scope.save_provider_catalog_cache("foxreload_rest", cache)
        item_id = "12345678-1234-1234-1234-123456789012"
        item = dict(id=item_id, name="PUBG Mobile 60 UC", price=150, status="APPROVED")
        self.ctx.scope.update_settings({"commission_by_item": {item_id: 20}, "withdraw_fee_percent": 5})
        for provider in ("resellcodes_rest", "foxreload_rest"):
            self.ctx.scope.save_plugin_connection(provider, "a" * 32)
        client = SimpleNamespace(get_item=AsyncMock(return_value=item), verified_account_id=lambda: "store-A")
        manager = SimpleNamespace(foxreload_category_products=AsyncMock(return_value={}))
        service = PluginOpsMixin()
        service.perms, service.plugin_manager = self.perms, manager
        service._api = AsyncMock(return_value=(self.ctx, connection, client))
        game = "PUBG Mobile"
        lone = service.miniapp_plugin_provider_comparison(OWNER, game)
        self.assertFalse(lone["groups"])
        standalone, = lone["standalone_offers"]
        body = dict(scope=lone["item_scope"], item_id=item_id, game=game)
        with self.assertRaises(AccessDenied):
            asyncio.run(service.miniapp_supplier_item(OWNER, dict(body, scope="other")))
        client.get_item.assert_not_awaited()
        card = asyncio.run(service.miniapp_supplier_item(OWNER, body))
        self.assertEqual((card["commission"], card["withdrawal"]), (20, 5))
        asyncio.run(service.miniapp_supplier_item(OWNER, dict(body, refresh=standalone["link_ref"])))
        manager.foxreload_category_products.assert_awaited_once_with(ANY, "fox-pubg-auto", force_refresh=True)
        manager.foxreload_category_products.reset_mock()
        self._save_re_sell()
        data = service.miniapp_plugin_provider_comparison(OWNER, game)
        group, = data["groups"]
        fox = next(row for row in group["offers"] if row["provider"] == "FoxReload")
        self.assertEqual(fox["link_ref"], standalone["link_ref"])
        self.assertFalse(data["standalone_offers"])
        asyncio.run(service.miniapp_supplier_item(OWNER, dict(body, refresh=fox["link_ref"])))
        manager.foxreload_category_products.assert_awaited_once_with(ANY, "fox-pubg-auto", force_refresh=True)
        self.assertEqual(manager.foxreload_category_products.await_args.args[0].scope.connection_id, connection)
        cache = self.ctx.scope.get_provider_catalog_cache("foxreload_rest")["payload"]
        cache["products_by_category"]["fox-pubg-auto"]["data"]["products"][0]["price"] = "80"
        self.ctx.scope.save_provider_catalog_cache("foxreload_rest", cache)
        updated = service.miniapp_plugin_provider_comparison(OWNER, game)
        self.assertIn(fox["link_ref"], [o["link_ref"] for o in updated["groups"][0]["offers"]])
        self._save_fox("Europe")
        shifted = service.miniapp_plugin_provider_comparison(OWNER, game)
        self.assertFalse(shifted["groups"])
        self.assertNotIn(fox["link_ref"], [o["link_ref"] for o in shifted["standalone_offers"]])
        self.assertEqual(item["price"], 150)
        client.verified_account_id = lambda: "store-B"
        with self.assertRaises(ValueError):
            asyncio.run(service.miniapp_supplier_item(OWNER, body))
        if shutil.which("node"):
            js = Path(__file__).with_name("supplier_item_scenario.mjs")
            run = subprocess.run(["node", str(js)], input=json.dumps(dict(data=data, lone=lone, card=card, updated=updated)),
                                 text=True, capture_output=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stderr)

    def test_denomination_normalization_handles_local_units_bonus_and_duration(self):
        self.assertEqual(parse_denomination("PUBG Mobile", "60 UC"), ("60", "uc"))
        self.assertEqual(parse_denomination("Free Fire", "100+10 Diamonds"), ("110", "diamond"))
        self.assertEqual(parse_denomination("Roblox", "199 Robux"), ("199", "robux"))
        self.assertEqual(parse_denomination("Roblox", "10 USD"), ("10", "usd"))
        self.assertIsNone(parse_denomination("Genshin Impact", "Blessing 30 days"))

    def test_ambiguous_nominal_cannot_create_false_price_match(self):
        for title in ("2×60 UC", "2x 60 UC", "60 UC x2", "60-100 UC",
                      "100 UC (50% bonus)", "60 UC (6 bonus)", "60 UC + bonus",
                      "Level 10 + 60 UC", "30 days 60 UC", "60 UC + 6 UC + 1",
                      "60 UC first-time top-up", "60 UC + 0", "-60 UC"):
            with self.subTest(title=title):
                self.assertIsNone(parse_denomination("PUBG Mobile", title))
        self.assertEqual(parse_denomination("PUBG Mobile", "60 UC + 6 UC"), ("66", "uc"))
        self.assertEqual(parse_denomination("PUBG Mobile", "60 UC + 6 bonus"), ("66", "uc"))
        self.assertEqual(parse_denomination("PUBG Mobile", "1,000 UC"), ("1000", "uc"))
        self.assertEqual(parse_denomination("PUBG Mobile", "60", "UC"), ("60", "uc"))
        self._save_re_sell()
        self._save_fox()
        cache = self.ctx.scope.get_provider_catalog_cache("foxreload_rest")["payload"]
        cache["products_by_category"]["fox-pubg-auto"]["data"]["products"][0]["name"] = "60 UC x2"
        self.ctx.scope.save_provider_catalog_cache("foxreload_rest", cache)
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertFalse(result["groups"])
        self.assertEqual(result["stats"]["FoxReload"]["unparsed_denomination"], 1)

    def test_region_and_delivery_are_normalized_but_distinct(self):
        self.assertEqual(normalize_region("Игровая валюта · Европа"), "EUROPE")
        self.assertEqual(normalize_region("Free Fire GLOBAL"), "GLOBAL")
        self.assertEqual(normalize_delivery("login_topup"), "login_topup")
        self.assertEqual(normalize_delivery("code"), "redeem_code")
        self.assertEqual(normalize_delivery("redeem_code"), "redeem_code")
        self.assertEqual(normalize_delivery("esim"), "esim")
        self.assertEqual(normalize_delivery("banking_card_topup"), "banking_card_topup")

    def test_country_and_broad_server_regions_are_distinct(self):
        for raw, region in (("Southeast Asia", "SEA"), ("SEA", "SEA"), ("Asia", "ASIA"),
                            ("UAE", "UAE"), ("MENA", "MENA"), ("Middle East", "MIDDLE_EAST"),
                            ("Middle East & North Africa", "MENA"), ("EU", "EU"), ("Europe", "EUROPE"),
                            ("North America", "NORTH_AMERICA"), ("USA", "USA"),
                            ("LATAM", "LATAM"), ("Brazil", "BRAZIL"), ("ID", "INDONESIA")):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_region(raw), region)
        self.assertIsNone(normalize_region("Global / SEA"))
        self.assertIsNone(normalize_region("UID or player ID"))
        self.assertIsNone(normalize_region("SA"))  # Saudi Arabia or South America.
        for left, right in (("UAE", "MENA"), ("SEA", "ASIA"), ("EU", "Europe"),
                            ("USA", "North America"), ("Brazil", "LATAM")):
            with self.subTest(left=left, right=right):
                self._save_re_sell(left)
                self._save_fox(right)
                self.assertFalse(compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")["groups"])
        self._save_re_sell("SEA")
        self._save_fox("Southeast Asia")
        self.assertTrue(compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")["groups"][0]["confirmed"])

    def test_comparison_reads_saved_catalogs_and_pairs_same_sku(self):
        self._save_re_sell()
        self._save_fox()
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["matched_groups"], 1)
        self.assertEqual(result["unique_skus_with_pairs"], 1)
        self.assertEqual(result["groups"][0]["nominal"], "60 UC")
        self.assertTrue(result["groups"][0]["confirmed"])
        providers = {row["provider"] for row in result["groups"][0]["offers"]}
        self.assertEqual(providers, {"ReSellCodes", "FoxReload"})
        self.assertEqual(result["stats"]["ReSellCodes"]["candidates"], 1)
        self.assertEqual(result["stats"]["FoxReload"]["candidates"], 1)
        fox = next(row for row in result["groups"][0]["offers"] if row["provider"] == "FoxReload")
        self.assertEqual(fox["stock_value"], "3")
        self.assertIn("PUBG Mobile", fox["category"])

    def test_explicit_region_conflict_is_not_presented_as_a_price_pair(self):
        self._save_re_sell("GLOBAL")
        self._save_fox("Европа")
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["incompatible_pairs"], 1)

    def test_missing_stock_is_preview_not_silently_dropped(self):
        self._save_re_sell()
        self._save_fox()
        cache = self.ctx.scope.get_provider_catalog_cache("resellcodes_rest")
        offer = cache["payload"]["offers_by_category"]["topups:pubg_mobile_auto"]["data"]["offers"][0]
        offer.pop("stock")
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", cache["payload"])
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(len(result["groups"]), 1)
        self.assertFalse(result["groups"][0]["confirmed"])
        self.assertTrue(any("остаток" in reason for reason in result["groups"][0]["reasons"]))

    def test_comparison_supports_legacy_flat_catalog_snapshots(self):
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {
            "currency": "USD",
            "categories": [{"category_id": "old-resell-pubg", "game": "PUBG Mobile",
                            "name": "PUBG Mobile GLOBAL Auto", "region": "GLOBAL",
                            "variant": "Auto", "fulfillment_type": "direct_topup"}],
            "offers": [{"category_id": "old-resell-pubg", "game": "PUBG Mobile",
                        "name": "60 UC", "price_usd": "0.91", "stock": 5,
                        "region": "GLOBAL", "variant": "Auto", "fulfillment_type": "direct_topup"}],
        })
        self.ctx.scope.save_provider_catalog_cache("foxreload_rest", {
            "currency": "RUB",
            "matched_categories": [{"id": "old-fox-pubg", "game": "PUBG Mobile",
                                     "name": "PUBG Mobile GLOBAL Auto"}],
            "products": [{"id": "old-fox-product", "_pa_game": "PUBG Mobile",
                          "_pa_category": "PUBG Mobile GLOBAL Auto", "name": "60 UC",
                          "price": "74.00", "currency": "RUB", "quantity": 9,
                          "deliveryType": "direct_topup"}],
        })
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["matched_groups"], 1)
        self.assertEqual({row["provider"] for row in result["groups"][0]["offers"]},
                         {"ReSellCodes", "FoxReload"})

    def test_yupay_can_resolve_game_from_brand_and_product_name(self):
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {
            "brands": [{"name": "PUBG", "slug": "pubg", "products": [{
                "name": "PUBG Mobile UC", "slug": "pubg-mobile-uc", "skus": [{
                    "name": "60 UC", "sku_code": "pubg-60", "price_usd": "0.88",
                    "kind": "direct_topup", "region": "GLOBAL",
                }]
            }]}]
        })
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(result["stats"]["YuPay"]["candidates"], 1)

    def test_catalog_cache_is_user_scoped(self):
        self._save_re_sell()
        other = self.perms.authorize_basic(1001)
        result = compare_cached_provider_catalogs(other, "PUBG Mobile")
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["groups"], [])

    def test_three_providers_are_returned_in_one_sku_group(self):
        self._save_re_sell()
        self._save_fox()
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {
            "brands": [{"name": "PUBG", "slug": "pubg", "products": [{
                "name": "PUBG Mobile UC", "slug": "pubg-mobile-uc", "skus": [{
                    "name": "60 UC", "sku_code": "pubg-60", "price_usd": "0.85",
                    "kind": "top-up", "region": "GLOBAL", "stock": 10,
                }]
            }]}]
        })
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["matched_groups"], 1)
        self.assertEqual(len(result["groups"][0]["offers"]), 3)
        self.assertEqual({row["provider"] for row in result["groups"][0]["offers"]},
                         {"ReSellCodes", "FoxReload", "YuPay"})


    def test_resellcodes_catalog_with_short_pubg_brand_keeps_uc_offers(self):
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {
            "categories_by_game": {"topups:PUBG": {"categories": [{
                "category_id": "pubg-uc-global", "game": "PUBG",
                "name": "PUBG Global UC Auto", "region": "GLOBAL",
                "fulfillment_type": "direct_topup",
            }]}},
            "offers_by_category": {"topups:pubg-uc-global": {"data": {"offers": [{
                "offer_id": "pubg-60-unknown-cash", "name": "60 Unknown Cash",
                "price_usd": "0.90", "stock": 5,
            }]}}},
        })
        self._save_fox()
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["stats"]["ReSellCodes"]["candidates"], 1)
        self.assertEqual(result["groups"][0]["nominal"], "60 UC")
        offer = result["groups"][0]["offers"][0]
        self.assertEqual(offer["product_type"], "currency")
        self.assertEqual(offer["unit"], "uc")

    def test_pubg_unknown_cash_alias_is_recognized_as_uc(self):
        self.assertEqual(parse_denomination("PUBG Mobile", "60 Unknown Cash"), ("60", "uc"))
        self.assertEqual(parse_denomination("PUBG Mobile", "325 UnknownCash"), ("325", "uc"))

    def test_supplier_short_brand_pubg_is_normalized_to_pubg_mobile(self):
        from modules.provider_comparison import normalize_game
        self.assertEqual(normalize_game("PUBG"), "PUBG Mobile")
        self.assertEqual(normalize_game("pubgm"), "PUBG Mobile")
        self.assertEqual(normalize_game("PUBG Mobile"), "PUBG Mobile")

    def test_pubg_wow_coins_are_not_uc_even_when_context_mentions_uc(self):
        self.assertEqual(parse_denomination("PUBG Mobile", "60 WOW Coins", "PUBG Mobile UC"),
                         ("60", "wow_coin"))
        self.assertEqual(parse_denomination("PUBG Mobile", "60 UC", "PUBG Mobile WOW Coins"),
                         ("60", "uc"))

    def test_elite_pass_is_a_named_pass_not_a_100_uc_denomination(self):
        self.assertIsNone(parse_denomination("PUBG Mobile", "Elite Pass LV1-100", "PUBG Mobile UC"))

    def test_different_pubg_product_types_never_pair(self):
        from modules.provider_comparison import _candidate
        candidates = []
        stats = {name: {"candidates": 0, "unparsed_denomination": 0, "invalid_price": 0, "other_game": 0}
                 for name in ("ReSellCodes", "YuPay")}
        common = dict(game_value="PUBG Mobile", price_row={"price_usd": "1.00", "stock": 5},
                      default_currency="USD", region_text="GLOBAL", delivery_value="direct_topup")
        _candidate(candidates, stats["ReSellCodes"], provider="ReSellCodes", title="60 UC",
                   extra_context="PUBG Mobile UC", **common)
        _candidate(candidates, stats["YuPay"], provider="YuPay", title="60 WOW Coins",
                   extra_context="PUBG Mobile UC", **common)
        _candidate(candidates, stats["ReSellCodes"], provider="ReSellCodes", title="100 UC",
                   extra_context="PUBG Mobile UC", **common)
        _candidate(candidates, stats["YuPay"], provider="YuPay", title="Elite Pass LV1-100",
                   extra_context="PUBG Mobile UC", **common)
        groups, _, _ = _build_pairs(candidates)
        self.assertEqual(groups, [])


    def test_numeric_sku_in_elite_pass_context_is_not_uc(self):
        from modules.provider_comparison import _candidate
        rows = []
        stats = {"YuPay": {"candidates": 0, "unparsed_denomination": 0, "invalid_price": 0, "other_game": 0}}
        _candidate(rows, stats["YuPay"], provider="YuPay", game_value="PUBG Mobile",
                   title="100", price_row={"price_usd": "10.00"}, default_currency="USD",
                   extra_context="PUBG Mobile Elite Pass LV1-100")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["product_type"], "pass")
        self.assertEqual(rows[0]["unit"], "")

    def test_unknown_metadata_is_not_attached_to_arbitrary_region_or_delivery(self):
        base = {"game": "PUBG Mobile", "product_key": "currency:uc:60", "quantity": "60",
                "unit": "uc", "nominal": "60 UC", "product_type": "currency",
                "currency": "USD", "variant": None, "stock_known": True, "available": True,
                "currency_assumed": False, "source_id": "x"}
        candidates = [
            {**base, "provider": "FoxReload", "title": "60 UC GLOBAL", "price": "0.8",
             "region": "GLOBAL", "delivery": "direct_topup"},
            {**base, "provider": "YuPay", "title": "60 UC EUROPE CODE", "price": "0.9",
             "region": "EUROPE", "delivery": "redeem_code"},
            {**base, "provider": "ReSellCodes", "title": "60 UC", "price": "0.7",
             "region": None, "delivery": None},
        ]
        groups, _, incompatible = _build_pairs(candidates)
        self.assertEqual(groups, [])
        self.assertGreaterEqual(incompatible, 1)


    def test_g2bulk_product_vouchers_are_read_and_compared_when_currency_is_explicit(self):
        self._save_re_sell()
        self.ctx.scope.save_provider_catalog_cache("g2bulk_public", {
            "games": [], "products": [{"id": 10, "title": "60 UC Voucher",
                "category_title": "PUBG Mobile UC Vouchers", "unit_price": "0.84", "stock": 1006}],
        })
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile", "USD")
        self.assertEqual(result["stats"]["G2Bulk"]["raw_offers"], 1)
        self.assertEqual(result["stats"]["G2Bulk"]["candidates"], 1)
        # A G2Bulk voucher is a redeemable code, while the ReSellCodes entry
        # in this fixture is a direct top-up. Equal nominal alone is not enough.
        self.assertFalse(any(any(offer["provider"] == "G2Bulk" for offer in group["offers"])
                             for group in result["groups"]))
        self.assertEqual(result["stats"]["G2Bulk"]["currency_assumed"], 1)
        self.assertEqual(result["stats"]["G2Bulk"]["unpaired_candidates"], 1)


    def test_uc_wow_coins_and_elite_pass_are_never_cross_matched(self):
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {
            "categories_by_game": {"topups:PUBG Mobile": {"categories": [
                {"category_id": "uc-100", "game": "PUBG Mobile", "name": "PUBG Mobile Global UC",
                 "region": "GLOBAL", "fulfillment_type": "direct_topup"}
            ]}},
            "offers_by_category": {"topups:uc-100": {"data": {"offers": [
                {"offer_id": "uc-100", "name": "100 UC", "price_usd": "1.0", "stock": 5}
            ]}}},
        })
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {"brands": [{
            "name": "PUBG Mobile", "products": [
                {"name": "World of Wonder", "skus": [{"sku_code": "wow-100", "name": "100 WOW Coins", "price": "1.0"}]},
                {"name": "Elite Pass LV1-100", "skus": [{"sku_code": "elite-100", "name": "Elite Pass LV1-100", "price": "1.0"}]},
            ]
        }]})
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["stats"]["ReSellCodes"]["candidates"], 1)
        self.assertEqual(result["stats"]["YuPay"]["candidates"], 2)
        self.assertEqual(result["stats"]["YuPay"]["unpaired_candidates"], 2)

    def test_g2bulk_manual_currency_is_preview_not_confirmed(self):
        self._save_re_sell()
        self.ctx.scope.save_provider_catalog_cache("g2bulk_public", {
            "games": [{"target_game": "PUBG Mobile", "code": "pubgm", "catalogues": [
                {"id": 1, "name": "60 UC", "amount": "0.85"}
            ]}],
        })
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile", "USD")
        self.assertEqual(result["stats"]["G2Bulk"]["currency_assumed"], 1)
        pair = next(group for group in result["groups"] if any(
            offer["provider"] == "G2Bulk" for offer in group["offers"]))
        self.assertFalse(pair["confirmed"])
        self.assertTrue(any("валюта цены задана вручную" in reason for reason in pair["reasons"]))

    def test_g2bulk_numeric_pubg_sku_uses_explicit_category_unit_context(self):
        self.ctx.scope.save_provider_catalog_cache("g2bulk_public", {
            "games": [{"name": "PUBG Mobile", "currency": "USD", "catalogues": [{
                "id": "pubg-uc-60", "name": "60", "price": "0.90",
                "product_type": "UC", "region": "GLOBAL", "deliveryType": "direct_topup",
                "variant": "auto",
            }]}]
        })
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["stats"]["G2Bulk"]["recognized_units"], ["UC"])
        self.assertIn("UC", result["recognized_units"])
        self.assertEqual(result["candidate_count"], 1)

    def test_g2bulk_legacy_wrong_edition_and_failed_snapshot_are_not_ranked(self):
        self.ctx.scope.save_provider_catalog_cache("g2bulk_public", {
            "games": [
                {"target_game":"Mobile Legends", "name":"Mobile Legends Adventure", "currency":"USD",
                 "catalogues":[{"id": 7, "name":"60 Diamonds", "amount":"0.20"}]},
                {"target_game":"Mobile Legends", "name":"Mobile Legends", "currency":"USD",
                 "catalogues":[{"id": 8, "name":"60 Diamonds", "amount":"1.20", "region":"GLOBAL",
                                "platform":"mobile", "stock":True, "deliveryType":"direct_topup"}]},
            ],
        })
        self.ctx.scope.mark_provider_catalog_sync_error("g2bulk_public", "game_mismatch")
        result = compare_cached_provider_catalogs(self.ctx, "Mobile Legends")
        self.assertEqual(result["stats"]["G2Bulk"]["candidates"], 1)
        self.assertFalse(any(group["confirmed"] for group in result["groups"]))
        self.assertFalse(any(row["provider"]=="G2Bulk" for row in result["standalone_offers"]))
        self.assertNotIn("0.20", str(result["unmatched"]["G2Bulk"]))

    def test_g2bulk_without_currency_is_reported_not_guessed(self):
        self.ctx.scope.save_provider_catalog_cache("g2bulk_public", {
            "games": [{"target_game": "PUBG Mobile", "code": "pubgm", "catalogues": [
                {"id": 1, "name": "60 UC", "amount": "0.85"}
            ]}],
        })
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["stats"]["G2Bulk"]["raw_offers"], 1)
        self.assertEqual(result["stats"]["G2Bulk"]["missing_currency"], 1)
        self.assertEqual(result["stats"]["G2Bulk"]["candidates"], 0)

    def test_g2bulk_with_explicit_currency_is_included(self):
        self._save_re_sell()
        self.ctx.scope.save_provider_catalog_cache("g2bulk_public", {
            "games": [{"target_game": "PUBG Mobile", "code": "pubgm", "currency": "USD",
                        "catalogues": [{"id": 1, "name": "60 UC", "amount": "0.85"}]}],
        })
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["stats"]["G2Bulk"]["candidates"], 1)
        self.assertTrue(any({offer["provider"] for offer in group["offers"]} == {"ReSellCodes", "G2Bulk"}
                            for group in result["groups"]))


    def test_realistic_660_wow_coins_data_is_not_ranked_without_same_region_and_variant(self):
        # Mirrors the user's live result: ReSellCodes Global/Auto direct top-up;
        # YuPay fixed-price SKU whose required_fields describe player-ID top-up,
        # but YuPay does not expose a region or Auto/Fast mode for this SKU.
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {
            "categories_by_game": {"topups:PUBG Mobile": {"categories": [{
                "category_id": "pubg_mobile_auto", "game": "PUBG Mobile",
                "name": "PUBG Mobile (Auto)", "note": None,
                "region": None, "variant": None, "fulfillment_type": "direct_topup",
            }]}},
            "offers_by_category": {"topups:pubg_mobile_auto": {"data": {"offers": [{
                "offer_id": "660_wow_coins", "name": "660 WOW Coins",
                "price_usd": "9.2819",
            }]}}},
        })
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {"brands": [{
            "name": "PUBG Mobile", "slug": "pubg-mobile", "products": [{
                "name": "WOW Coins — режим World of Wonder",
                "slug": "pubg-wow-coins", "category_slug": "top-ups",
                "required_fields": [{"key": "player_id", "label": "Player ID", "type": "text"}],
                "skus": [{"name": "660 WOW Coins", "sku_code": "pubgm-wow-660",
                          "price_usd": "9.47", "kind": "fixed"}],
            }],
        }]})
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["matched_groups"], 1)  # same commodity/nominal candidate only
        group = result["groups"][0]
        self.assertEqual(group["nominal"], "660 WOW Coins")
        self.assertFalse(group["identity_confirmed"])
        self.assertFalse(group["confirmed"])
        self.assertTrue(any("регион" in reason for reason in group["reasons"]))
        self.assertTrue(any("Auto/Fast" in reason for reason in group["reasons"]))
        yupay = next(row for row in group["offers"] if row["provider"] == "YuPay")
        self.assertEqual(yupay["delivery"], "direct_topup")  # inferred from player_id
        self.assertEqual(yupay["sku_kind"], "fixed")
        self.assertIsNone(yupay["region"])
        self.assertIsNone(yupay["variant"])
        self.assertEqual(yupay["raw_delivery"], "")
        self.assertIn("category_slug", yupay["delivery_evidence"])

    def test_yupay_fixed_is_price_kind_not_delivery(self):
        self.assertIsNone(normalize_delivery("fixed"))
        self.assertEqual(_infer_yupay_delivery([{"key": "player_id", "label": "Player ID"}])[0],
                         "direct_topup")
        # An email field alone is not enough to infer that the provider logs in.
        self.assertIsNone(_infer_yupay_delivery([{"key": "email", "label": "Email"}])[0])

    def test_kosell_401_403_and_502_are_not_conflated(self):
        class Response:
            headers = {}
            def __init__(self, status_code):
                self.status_code = status_code
            def json(self):
                return {}

        class FakeHttp:
            def __init__(self, status_code):
                self.response = Response(status_code)
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def request(self, *args, **kwargs):
                return self.response

        for status, expected_code in ((401, "invalid_api_key"), (403, "permission_denied"), (502, "upstream_error")):
            with self.subTest(status=status), patch(
                "modules.plugin_manager.httpx.AsyncClient", return_value=FakeHttp(status)
            ):
                with self.assertRaises(PluginError) as caught:
                    asyncio.run(KOSellClient("kosell-test-key-123456").balance())
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(caught.exception.code, expected_code)
                if status == 502:
                    self.assertIn("не доказательство неверного API-ключа", str(caught.exception))

    def test_kosell_403_keeps_safe_provider_reason(self):
        class Response:
            status_code = 403
            headers = {}
            def json(self):
                return {"detail": {"code": "rentals_permission_required"}}

        class FakeHttp:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def request(self, *args, **kwargs): return Response()

        with patch("modules.plugin_manager.httpx.AsyncClient", return_value=FakeHttp()):
            with self.assertRaises(PluginError) as caught:
                asyncio.run(KOSellClient("kosell-test-key-123456").catalog())
        self.assertEqual(caught.exception.code, "permission_denied")
        self.assertIn("rentals_permission_required", str(caught.exception))
        self.assertIn("поддержку KOSell", str(caught.exception))


    def test_resell_slug_can_identify_auto_but_does_not_invent_other_metadata(self):
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {
            "categories_by_game": {"topups:PUBG Mobile": {"categories": [{
                "category_id": "pubg_mobile_auto", "game": "PUBG Mobile",
                "name": "PUBG Mobile", "region": None, "variant": None,
                "fulfillment_type": "direct_topup",
            }]}},
            "offers_by_category": {"topups:pubg_mobile_auto": {"data": {"offers": [{
                "offer_id": "wow-660", "name": "660 WOW Coins", "price_usd": "9.28",
            }]}}},
        })
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {"brands": [{
            "name": "PUBG Mobile", "products": [{"name": "WOW Coins", "category_slug": "top-ups",
                "required_fields": [{"key": "player_id"}], "skus": [{
                    "name": "660 WOW Coins", "sku_code": "wow-660-yupay",
                    "price_usd": "9.47", "kind": "fixed",
                }]}],
        }]})
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        group = next(group for group in result["groups"] if group["nominal"] == "660 WOW Coins")
        offer = next(row for row in group["offers"] if row["provider"] == "ReSellCodes")
        self.assertEqual(offer["region"], "GLOBAL")
        self.assertEqual(offer["variant"], "auto")
        self.assertEqual(offer["delivery"], "direct_topup")
        self.assertFalse(group["identity_confirmed"])

    def test_yupay_category_slug_maps_delivery_but_never_infers_region(self):
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {
            "categories_by_game": {"topups:PUBG Mobile": {"categories": [{
                "category_id": "pubg_mobile_auto", "game": "PUBG Mobile",
                "name": "PUBG Mobile (Auto)", "region": None, "variant": None,
                "fulfillment_type": "direct_topup",
            }]}},
            "offers_by_category": {"topups:pubg_mobile_auto": {"data": {"offers": [{
                "offer_id": "wow-660", "name": "660 WOW Coins", "price_usd": "9.28",
            }]}}},
        })
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {"brands": [{
            "name": "PUBG Mobile", "products": [{"name": "WOW Coins",
                "category_slug": "top-ups", "required_fields": [{"key": "player_id"}],
                "skus": [{"name": "660 WOW Coins", "sku_code": "wow-660-yupay",
                          "kind": "fixed", "price_usd": "9.47", "stock": None}]}]
        }]})
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        group = next(group for group in result["groups"] if group["nominal"] == "660 WOW Coins")
        yupay = next(row for row in group["offers"] if row["provider"] == "YuPay")
        resell = next(row for row in group["offers"] if row["provider"] == "ReSellCodes")
        self.assertEqual(yupay["delivery"], "direct_topup")
        self.assertIsNone(yupay["region"])
        self.assertEqual(yupay["stock_mode"], "on_demand")
        self.assertTrue(yupay["stock_known"])
        self.assertTrue(yupay["available"])
        self.assertEqual(resell["region"], "GLOBAL")  # provider contract default
        self.assertEqual(resell["variant"], "auto")   # parsed from the (Auto) subcategory suffix
        self.assertFalse(group["identity_confirmed"])
        self.assertFalse(group["prices_fresh"] is False)

    def test_yupay_gift_card_category_is_not_direct_topup(self):
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {"brands": [{
            "name": "Roblox", "category_slug": "gift-cards", "products": [{"name": "Roblox Gift Card",
                "skus": [{"name": "10 USD", "sku_code": "rbx-10", "kind": "fixed", "price_usd": "10.0"}]}]
        }]})
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {
            "categories_by_game": {"gift_cards:Roblox": {"categories": [{
                "category_id": "roblox-usd", "game": "Roblox", "name": "Roblox USD",
                "region": "GLOBAL", "fulfillment_type": "gift_card_code",
            }]}},
            "offers_by_category": {"gift_cards:roblox-usd": {"data": {"offers": [{
                "offer_id": "rbx-10-rsc", "name": "10 USD", "price_usd": "9.80", "stock": 5,
            }]}}},
        })
        result = compare_cached_provider_catalogs(self.ctx, "Roblox")
        group = next(group for group in result["groups"] if group["nominal"] == "10 USD")
        yupay = next(row for row in group["offers"] if row["provider"] == "YuPay")
        self.assertEqual(yupay["delivery"], "gift_card_code")
        self.assertEqual(yupay["category_slug"], "gift-cards")

    def test_yupay_unit_and_amount_rates_are_not_treated_as_full_sku_prices(self):
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {"brands": [{
            "name": "PUBG Mobile", "category_slug": "top-ups", "products": [{"name": "PUBG Mobile UC",
                "skus": [
                    {"name": "UC per unit", "sku_code": "unit-uc", "kind": "unit", "unit_price_usd": "0.01", "unit": "UC"},
                    {"name": "Steam balance", "sku_code": "amount-uc", "kind": "amount", "unit_price_usd": "0.90"},
                ]}]
        }]})
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(result["stats"]["YuPay"]["raw_offers"], 2)
        self.assertEqual(result["stats"]["YuPay"]["variable_price_skus"], 2)
        self.assertEqual(result["stats"]["YuPay"]["candidates"], 0)

    def test_required_field_inference_uses_exact_keys_not_substrings(self):
        self.assertIsNone(_infer_yupay_delivery([{"key": "guide", "label": "Guide"}])[0])
        self.assertEqual(_infer_yupay_delivery([{"key": "player_id"}])[0], "direct_topup")

    def test_stock_uses_quantity_when_stock_is_null(self):
        self.assertEqual(_stock({"stock": None, "quantity": 7}), (True, True))
        self.assertEqual(_stock({"stock": None, "quantity": 0}), (True, False))

    def test_cheaper_unknown_platform_does_not_displace_verified_mobile(self):
        self._save_re_sell()
        self._save_fox()
        cache = self.ctx.scope.get_provider_catalog_cache("foxreload_rest")["payload"]
        products = cache["products_by_category"]["fox-pubg-auto"]["data"]["products"]
        products.append({**products[0], "id": "cheap-unknown", "name": "60 UC",
                         "price": "30", "platform": None})
        self.ctx.scope.save_provider_catalog_cache("foxreload_rest", cache)
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        group, = result["groups"]
        self.assertTrue(group["confirmed"])
        fox = next(row for row in group["offers"] if row["provider"] == "FoxReload")
        self.assertEqual((fox["source_id"], fox["price"], fox["platform"]),
                         ("fox-60-uc", "75.00", "mobile"))
        self.assertEqual(result["unmatched"]["FoxReload"][0]["source_id"], "cheap-unknown")
        products[:] = [products[-1]]
        self.ctx.scope.save_provider_catalog_cache("foxreload_rest", cache)
        group, = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")["groups"]
        self.assertFalse(group["confirmed"])
        self.assertFalse(group["identity_confirmed"])

    def test_active_yupay_unbound_legacy_snapshot_is_reference_only(self):
        self._save_re_sell()
        self._save_fox()
        self.ctx.scope.save_plugin_connection("yupay_reseller", "a" * 32)
        payload = {"brands": [{
            "name": "PUBG Mobile", "region": "GLOBAL", "category_slug": "top-ups",
            "products": [{"name": "PUBG Mobile Auto", "variant": "Auto",
                          "skus": [{"name": "60 UC", "sku_code": "old",
                                    "price_usd": "0.1", "stock": 3, "in_stock": True,
                                    "platform": "mobile"}]}]}]}
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", payload)
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual({o["provider"] for o in result["groups"][0]["offers"]}, {"FoxReload", "ReSellCodes"})
        self.assertTrue(result["groups"][0]["confirmed"])
        self.assertFalse(any(o["provider"] == "YuPay" for o in result["standalone_offers"]))
        reference, = result["unmatched"]["YuPay"]
        self.assertIn("принадлежность", reference["reason"])
        self.assertEqual(reference["source_id"], "old")
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {**payload, "credential_bound": True},
                                                   expected_ref="a" * 32)
        bound = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        self.assertEqual(len(bound["groups"][0]["offers"]), 3)
        self.assertTrue(bound["groups"][0]["confirmed"])

    def test_yupay_duplicate_keeps_available_exact_offer(self):
        self._save_re_sell()
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {"brands": [{
            "name": "PUBG Mobile", "region": "GLOBAL", "category_slug": "top-ups",
            "products": [{"name": "PUBG Mobile Auto", "variant": "Auto",
                          "skus": [
                              {"name": "60 UC", "sku_code": "cheap", "price_usd": "0.1", "stock": 1, "in_stock": False, "platform": "mobile"},
                              {"name": "60 UC", "sku_code": "valid", "price_usd": "0.8", "stock": None, "in_stock": True, "platform": "mobile"},
                          ]}]}]})
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        group, = result["groups"]
        self.assertTrue(group["confirmed"])
        offer = next(row for row in group["offers"] if row["provider"] == "YuPay")
        self.assertEqual(offer["source_id"], "valid")
        self.assertTrue(offer["available"])
        self.assertEqual(result["unmatched"]["YuPay"][0]["source_id"], "cheap")
        self.assertFalse(result["unmatched"]["YuPay"][0]["available"])

    def test_yupay_conflicting_structured_region_cannot_rank(self):
        self._save_re_sell("USA")
        self.ctx.scope.save_provider_catalog_cache("yupay_reseller", {"brands": [{
            "name": "PUBG Mobile", "region": "BR", "category_slug": "top-ups",
            "products": [{"name": "PUBG Mobile Auto", "variant": "Auto",
                          "skus": [{"name": "60 UC", "sku_code": "conflict", "price_usd": "0.1",
                                    "region": "US", "stock": 3, "in_stock": True}]}]}]})
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        group, = result["groups"]
        self.assertFalse(group["confirmed"])
        offer = next(row for row in group["offers"] if row["provider"] == "YuPay")
        self.assertIsNone(offer["region"])

    def test_yupay_robux_v2_failed_brand_is_reference_only(self):
        from modules.yupay_catalog import game_cache_key
        key = game_cache_key("Roblox")
        brand = {"name": "Robux", "slug": "robux", "section": "vouchers",
                 "category_slug": "gift-cards", "region": "GLOBAL", "loaded_at": self.now.isoformat(),
                 "last_refresh_failed": True, "products": [{"name": "Robux", "category_slug": "gift-cards",
                 "skus": [{"name": "100 Robux", "sku_code": "valid", "price_usd": "1.00",
                           "kind": "fixed", "stock": None, "in_stock": True},
                          {"name": "60 UC", "sku_code": "wrong", "price_usd": "1.00",
                           "kind": "fixed", "stock": 1, "in_stock": True}]}]}
        self.ctx.scope.save_plugin_connection("yupay_reseller", "a" * 32)
        self.ctx.scope.save_provider_catalog_cache(key, {"catalog_schema_version": 2, "complete": False,
            "partial": True, "done": 1, "total": 1, "brands": [brand]}, expected_ref="a" * 32)
        data = compare_cached_provider_catalogs(self.ctx, "Roblox")
        self.assertEqual(data["stats"]["YuPay"]["candidates"], 1)
        row, = data["unmatched"]["YuPay"]
        self.assertEqual(row["unit"], "robux")
        self.assertEqual(row["cache_loaded_at"], "")
        self.assertTrue(row["available"])

    def test_stale_catalog_prices_are_not_ranked(self):
        self._save_re_sell()
        self._save_fox()
        # Make one provider cache explicitly old while preserving its product data.
        with self.db.tx() as conn:
            conn.execute("UPDATE provider_catalog_cache SET last_success_at=? WHERE user_id=? AND provider_key=?",
                         ("2026-12-01T12:00:00Z", self.ctx.user_id, "foxreload_rest"))
        result = compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")
        group = result["groups"][0]
        self.assertFalse(group["prices_fresh"])
        self.assertFalse(group["confirmed"])
        self.assertTrue(any("старше 30 минут" in reason for reason in group["reasons"]))


if __name__ == "__main__":
    unittest.main()
