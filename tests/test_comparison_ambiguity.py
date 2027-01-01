from datetime import datetime, timezone
import unittest
from types import SimpleNamespace

from bot.services.plugin_ops import PluginOpsMixin
from modules.provider_comparison import normalize_game, normalize_region
from tests.resellcodes_fixture import save_rsc
from tests.foxreload_fixture import save_fox
from tests.base import Base, OWNER


class ParserTests(unittest.TestCase):
    def test_edition_markers(self):
        for name in ("Mobile Legends: Adventure", "Mobile Legends Adventure", "PUBG Mobile Lite",
                     "PUBG MOBILE (BGMI)", "BGMI", "PUBG Mobile India", "Free Fire MAX", "FreeFireMAX"):
            with self.subTest(name=name):
                self.assertIsNone(normalize_game(name))
        for alias, game in (("PUBG", "PUBG Mobile"), ("PUBGM", "PUBG Mobile"),
                            ("Mobile Legends: Bang Bang", "Mobile Legends"), ("MLBB", "Mobile Legends"),
                            ("Garena Free Fire", "Free Fire"), ("FreeFire", "Free Fire")):
            self.assertEqual(normalize_game(alias), game)

    def test_restricted_regions(self):
        for region in ("global except China", "Worldwide excluding X", "Global (excl. CN)",
                       "GLOBAL / CN", "EU + China", "Worldwide, not China", "non-global",
                       "not Europe", "Global without CN", "GLOBAL кроме Китая", "не глобал",
                       "весь мир за исключением Китая", "Global & Africa", "Global - CN", "GLOBAL-CN"):
            with self.subTest(region=region):
                self.assertIsNone(normalize_region(region))
        for raw, region in (("GLOBAL", "GLOBAL"), ("WW", None), ("ID", "INDONESIA"),
                            ("SEA", "SEA"), ("RU", "RUSSIA"), ("EU", "EU"),
                            ("Middle East & North Africa", "MENA"), ("Worldwide", "GLOBAL")):
            self.assertEqual(normalize_region(raw), region)


class ComparisonTests(Base):
    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.service = PluginOpsMixin()
        self.service.perms = self.perms
        self.service.plugin_manager = SimpleNamespace()

    def compare(self, game="PUBG Mobile", supplier_game=None, region="GLOBAL", title=None, note=""):
        scope = self.scope(OWNER)
        pack = "60 UC" if game == "PUBG Mobile" else "100 Diamonds"
        save_rsc(scope, {
            "categories_by_game": {"game": {"categories": [dict(category_id="a", game=game,
                name=game, note=note, region=region, fulfillment_type="direct_topup")]}},
            "offers_by_category": {"topups:a": {"data": {"offers": [
                dict(offer_id="a1", name=pack, price_usd="1", stock=2, platform="mobile")]}}}})
        save_fox(scope, {
            "categories_by_game": {"game": {"categories": [dict(id="b", game=supplier_game or game,
                                                                 name="GLOBAL")]}},
            "products_by_category": {"b": {"data": {"products": [
                dict(id="b1", name=title or pack, price="2", currency="USD", quantity=3,
                     platform="mobile", deliveryType="direct_topup")]}}}})
        return self.service.miniapp_plugin_provider_comparison(OWNER, game)

    def test_distinct_editions_do_not_pair(self):
        for game, edition in (("Mobile Legends", "Mobile Legends Adventure"),
                              ("PUBG Mobile", "PUBG Mobile Lite"), ("PUBG Mobile", "PUBG MOBILE BGMI"),
                              ("Free Fire", "Free Fire MAX")):
            with self.subTest(edition=edition):
                self.assertTrue(self.compare(game)["groups"][0]["confirmed"])
                self.assertFalse(self.compare(game, edition)["groups"])
        self.assertFalse(self.compare(title="PUBG Mobile Lite 60 UC")["groups"])

    def test_no_confirmed_pair_or_link_for_restricted_offer(self):
        self.assertTrue(self.compare()["groups"][0]["confirmed"])
        self.assertTrue(self.compare(note="No bonus")["groups"][0]["confirmed"])
        for params in (dict(region="Global except China"), dict(region="Worldwide excluding X"),
                       dict(note="Global except China")):
            with self.subTest(params=params):
                result = self.compare(**params)
                group, = result["groups"]
                self.assertFalse(group["confirmed"])
                self.assertFalse(group["identity_confirmed"])
                restricted = next(r for r in group["offers"] if r["provider"] == "ReSellCodes")
                self.assertIsNone(restricted["region"])
                self.assertNotIn("link_ref", restricted)
                self.assertFalse(any(r["provider"] == "ReSellCodes" for r in result["standalone_offers"]))
