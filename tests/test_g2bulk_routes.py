"""Route collisions through the scoped comparison and saved-price refresh."""
import asyncio
import hashlib
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

from core.permissions import Feature
from modules.provider_comparison import compare_cached_provider_catalogs
from modules.supplier_item import _refresh
from tests.base import Base, OWNER


class G2BulkRoutes(Base):
    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.ctx = self.perms.authorize(OWNER, Feature.PLUGINS)

    def game(self, code, name="60 UC", region="GLOBAL", amount="0.85"):
        return dict(code=code, name="PUBG Mobile", currency="USD",
                    topup_info=dict(fields=["userid"], notes=""),
                    catalogues=[dict(id=7, name=name, amount=amount, variant="Auto",
                                     platform="mobile", stock=5, region=region)])

    def compare(self, *games):
        self.ctx.scope.save_provider_catalog_cache("g2bulk_public", dict(games=list(games)))
        return compare_cached_provider_catalogs(self.ctx, "PUBG Mobile")

    def peer(self):
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {
            "categories_by_game": {"topups:PUBG Mobile": {"categories": [
                dict(category_id="pubg", game="PUBG Mobile", name="PUBG Mobile Global Auto",
                     region="GLOBAL", variant="Auto", fulfillment_type="direct_topup")]}},
            "offers_by_category": {"topups:pubg": {"data": {"offers": [
                dict(offer_id="60_uc", name="60 UC", price_usd="0.9", stock=4, platform="mobile")]}}}})

    def test_same_numeric_id_different_game_codes(self):
        a, b = self.game("pubg-a"), self.game("pubg-b", amount="0.72")
        original = self.compare(a, b)["standalone_offers"]
        refs = {r["catalog_id"]: r["link_ref"] for r in original}
        self.assertEqual(set(refs), {"pubg-a", "pubg-b"})
        self.assertEqual(len(set(refs.values())), 2)
        a["catalogues"][0].update(id=999, amount="0.55")
        again = self.compare(b, a)["standalone_offers"]
        self.assertEqual(refs, {r["catalog_id"]: r["link_ref"] for r in again})

    def test_peer_does_not_hide_other_route(self):
        self.peer()
        for region in ("GLOBAL", "EU"):
            result = self.compare(self.game("pubg-a"), self.game("pubg-b", region=region))
            matched = [row for group in result["groups"] for row in group["offers"] if row["provider"] == "G2Bulk"]
            remaining = result["unmatched"]["G2Bulk"]
            self.assertEqual({r["catalog_id"] for r in matched + remaining}, {"pubg-a", "pubg-b"})
            self.assertEqual(len(matched + remaining), 2)
            self.assertEqual(len({r["source_id"] for r in matched + remaining}), 2)
            if region == "EU":
                self.assertEqual([r["catalog_id"] for r in remaining], ["pubg-b"])

    def test_best_equivalent_route_with_peer_before_or_after_g2bulk(self):
        self.peer()
        for peer in ("ReSellCodes", "FoxReload"):
            if peer == "FoxReload":
                self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {})
                self.ctx.scope.save_provider_catalog_cache("foxreload_rest", {
                    "categories_by_game": {"PUBG Mobile": {"categories": [
                        dict(id="fox", game="PUBG Mobile", name="PUBG Mobile Global Auto")]}},
                    "products_by_category": {"fox": {"data": dict(game="PUBG Mobile", currency="USD",
                        category=dict(id="fox", name="PUBG Mobile Global Auto"),
                        products=[dict(id="uc", name="PUBG Mobile 60 UC", price="0.95",
                                       currency="USD", quantity=3, deliveryType="direct_topup", platform="mobile")])}}})
            for cheap, costly in (("pubg-a", "pubg-b"), ("pubg-b", "pubg-a")):
                a, b = self.game(cheap, amount="0.72"), self.game(costly)
                for games in ((a, b), (b, a)):
                    result = self.compare(*games)
                    group, = result["groups"]
                    self.assertTrue(group["confirmed"])
                    chosen, = [row for row in group["offers"] if row["provider"] == "G2Bulk"]
                    self.assertEqual((chosen["catalog_id"], chosen["price"]), (cheap, "0.72"))
                    other, = result["unmatched"]["G2Bulk"]
                    self.assertEqual((other["catalog_id"], other["price"]), (costly, "0.85"))
                    self.assertIn(costly, [row["catalog_id"] for row in result["standalone_offers"]])

    def test_different_requirements_do_not_resolve_an_ambiguous_pair_by_price(self):
        self.peer()
        a, b = self.game("pubg-a"), self.game("pubg-b", amount="0.72")
        b["topup_info"]["fields"].append("serverid")
        result = self.compare(a, b)
        self.assertFalse(result["groups"])
        self.assertEqual(len(result["unmatched"]["G2Bulk"]), 2)

    def test_full_name_and_duplicate_or_missing_routes(self):
        game = self.game("pubg")
        item = game["catalogues"][0]
        prefix = "60 UC " + " " * 200
        for names in ((prefix + "A", prefix + "B"), ("60 UC", "60  UC"), (prefix + "A",)):
            game["catalogues"] = [dict(item, name=name, amount=price)
                                  for name, price in zip(names, ("0.85", "0.72"))]
            result = self.compare(game)
            self.assertFalse(result["standalone_offers"])
            rows = result["unmatched"]["G2Bulk"]
            self.assertEqual([row["price"] for row in rows], ["0.85", "0.72"][:len(names)])
            self.assertEqual(len({row["source_id"] for row in rows}), len(names))
            self.assertTrue(all(row["preview"] and not row.get("link_ref") for row in rows))
        self.peer()
        game["catalogues"] = [dict(item, name=prefix + suffix) for suffix in ("A", "B")]
        result = self.compare(game)
        self.assertFalse(any(g["identity_confirmed"] for g in result["groups"]))
        self.assertEqual(len(result["unmatched"]["G2Bulk"]), 2)
        self.ctx.scope.save_provider_catalog_cache("resellcodes_rest", {})
        for entries in [(self.game("pubg"), self.game("pubg", amount="0.76")), (self.game(None),)]:
            self.assertFalse(self.compare(*entries)["standalone_offers"])

    def test_legacy_reference_requires_reselection_before_refresh(self):
        row, = self.compare(self.game("pubg"))["standalone_offers"]
        old = dict(row, catalog_family=None, catalog_id=None, source_id="7")
        fields = ("provider", "catalog_id", "catalog_family", "category", "category_slug", "source_id",
                  "game", "product_key", "region", "delivery", "variant", "platform", "currency", "title")
        payload = json.dumps([old[k] for k in fields], ensure_ascii=False)
        legacy = "v1-" + hashlib.sha256(payload.encode()).hexdigest()
        manager = AsyncMock()
        for ref, code in ((legacy, "pubg"), (legacy, "pubg-other"), (row["link_ref"], "pubg-other")):
            self.compare(self.game(code))
            with self.assertRaisesRegex(ValueError, "выберите предложение заново"):
                asyncio.run(_refresh(manager, self.ctx, "PUBG Mobile", ref))
        manager.g2bulk_catalog.assert_not_awaited()
