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
                dict(offer_id="60_uc", name="60 UC", price_usd="0.9", stock=4)]}}}})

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

    def test_full_name_and_duplicate_or_missing_routes(self):
        game = self.game("pubg")
        item = game["catalogues"][0]
        prefix = "60 UC " + " " * 200
        game["catalogues"] = [dict(item, name=prefix + suffix) for suffix in ("A", "B")]
        offers = self.compare(game)["standalone_offers"]
        self.assertEqual(len({r["link_ref"] for r in offers}), 2)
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
