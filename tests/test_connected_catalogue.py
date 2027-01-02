"""Existing provider snapshots, no external API, no purchase or new provider code."""
from datetime import datetime, timezone, timedelta
import json
from unittest.mock import patch

from core.permissions import AccessDenied, Feature
from database.models import Plan
from modules.connected_catalogue import connected_catalogue, _peer_coverage
from modules.partner_catalogs import _cache_key, _row, scoped_key
from modules.provider_comparison import compare_cached_provider_catalogs
from tests.base import A, B, Base
from tests.foxreload_fixture import save_fox
from tests.resellcodes_fixture import save_rsc

GAME = "PUBG Mobile"


class ConnectedCatalogueTest(Base):
    def setUp(self):
        super().setUp()
        self.now=datetime.now(timezone.utc)
        self.give(A,Plan.ULTRA); self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.ctx=self.perms.authorize(A,Feature.PLUGINS)
        self.scope_a=self.ctx.scope
        self.scope_a.update_settings({"active_connection_id":self.cid})
        self.connect_test_account(B,"seller-b")

    def load(self, **kwargs):
        body=dict(shop=str(self.cid),game=GAME,reauthorize=lambda:self.perms.authorize(A,Feature.PLUGINS,audit=False),now=self.now)
        return connected_catalogue(self.ctx,**(body|kwargs))

    def rsc(self, rows):
        save_rsc(self.scope_a,{"categories_by_game":{"topups:PUBG Mobile":{"categories":[
            dict(category_id="rsc-cat",game=GAME,name="PUBG Mobile GLOBAL Auto",region="GLOBAL",variant="Auto",fulfillment_type="direct_topup")]}},
            "offers_by_category":{"topups:rsc-cat":{"data":{"offers":rows},"loaded_at":self.now.isoformat()}}})

    def fox(self, rows):
        save_fox(self.scope_a,{"categories_by_game":{GAME:{"categories":[dict(id="fox-cat",game=GAME,name="PUBG Mobile Global Auto")]}},
            "products_by_category":{"fox-cat":{"loaded_at":self.now.isoformat(),"data":{"category":dict(id="fox-cat",name="PUBG Mobile Global Auto"),
                "game":GAME,"currency":"RUB","products":rows}}}})

    def partner(self,key,rows):
        scoped=scoped_key(self.scope_a,key)
        self.scope_a.save_plugin_connection(scoped,"b"*32)
        cache=_cache_key(scoped,self.scope_a.get_plugin_connection(scoped),GAME)
        self.scope_a.save_provider_catalog_cache(cache,{"game":GAME,"rows":rows})
        return scoped,cache

    def test_source_specific_products_no_group_or_reference_claim(self):
        self.rsc([dict(offer_id="rsc-60",name="60 UC",price_usd="0.90",stock=4,platform="mobile"),
                  dict(offer_id="rsc-120",name="120 UC",price_usd="1.80",stock=0,platform="mobile"),
                  dict(offer_id="rsc-180",name="180 UC",price_usd="2.80",platform="mobile")])
        self.fox([dict(id="fox-60",name="60 UC",price="75",currency="RUB",quantity=3,deliveryType="direct_topup",platform="mobile")])
        self.partner("bulkepin",[_row("bulk-cat:1",GAME,"60 UC","0.88","USD",None,"GLOBAL","mobile","direct_topup",preview=True)])
        self.partner("gtd",[_row("gtd-60",GAME,"60 UC","1.2","USDT",None,"GLOBAL","",None,preview=True)])
        self.partner("topix",[_row("topix-60",GAME,"60 UC","0.5","USD",None,"","mobile",None,preview=True)])
        self.scope_a.save_provider_catalog_cache("g2bulk_public",dict(games=[
            dict(code="pubg-a",name=GAME,currency="USD",topup_info=dict(fields=["userid"],notes=""),
                 catalogues=[dict(id=7,name="60 UC",amount="0.85",variant="Auto",platform="mobile",stock=5,region="GLOBAL")])]))
        result=self.load()
        self.assertFalse(result["coverage_complete"]); self.assertFalse(result["can_submit"])
        by={(r["provider"],r["sku_id"]):r for r in result["rows"]}
        self.assertEqual(by["ReSellCodes","rsc-60"]["status"],"available")
        self.assertEqual(by["FoxReload","fox-60"]["status"],"available")
        self.assertEqual(by["ReSellCodes","rsc-120"]["status"],"out")
        self.assertEqual(by["ReSellCodes","rsc-180"]["status"],"unknown")
        self.assertEqual(by["FoxReload","fox-60"]["catalogue_id"],"fox-cat")
        self.assertTrue(by["ReSellCodes","rsc-60"]["stable_sku"])
        for row in result["rows"]:
            self.assertFalse(row["can_submit"])
            if row["provider"] in ("Bulk Epin","Topix","Game TopUp Distribution","G2Bulk"):
                self.assertEqual(row["status"],"reference",row)
                self.assertIsNone(row["source_ref"])
        # A product-first row may point to already confirmed exact connected peers,
        # but fresh API sticker prices alone still do not prove landed cost.
        rsc_peer = by["ReSellCodes","rsc-60"]["peer_comparison"]
        fox_peer = by["FoxReload","fox-60"]["peer_comparison"]
        self.assertEqual(rsc_peer["connected_exact_peers"],
                         [{"provider":"FoxReload","source_ref":by["FoxReload","fox-60"]["source_ref"],
                           **{key:by["FoxReload","fox-60"][key] for key in ("title","price","currency","observed_at")}}])
        self.assertEqual(fox_peer["connected_exact_peers"],
                         [{"provider":"ReSellCodes","source_ref":by["ReSellCodes","rsc-60"]["source_ref"],
                           **{key:by["ReSellCodes","rsc-60"][key] for key in ("title","price","currency","observed_at")}}])
        self.assertEqual(rsc_peer["reason"],"landed_cost_unverified")
        for row in result["rows"]:
            self.assertFalse(row["peer_comparison"]["can_rank"])
            self.assertFalse(row["peer_comparison"]["coverage_complete"])
            if row["status"] != "available":
                self.assertEqual(row["peer_comparison"]["peer_count"],0)
        coverage={r["provider"]:r for r in result["coverage"]}
        self.assertTrue(coverage["ReSellCodes"]["credential_verified"])
        self.assertEqual(coverage["Topix"]["coverage"],"partial")
        self.assertFalse(coverage["G2Bulk"]["credential_verified"])
        self.assertTrue(coverage["G2Bulk"]["public"])
        self.assertNotIn("secret_ref",json.dumps(result))
        self.assertNotIn("b"*32,json.dumps(result))
        self.assertEqual({r["provider"] for r in self.load(status="available")["rows"]},{"ReSellCodes","FoxReload"})
        self.assertEqual([r["sku_id"] for r in self.load(status="out")["rows"]],["rsc-120"])

    def test_game_search_and_bounded_page(self):
        self.rsc([dict(offer_id=f"rsc-{100+n}",name=f"{100+n} UC",price_usd="1",stock=1,platform="mobile")
                  for n in range(25)])
        first=self.load(status="available")
        self.assertEqual(len(first["rows"]),20); self.assertTrue(first["has_more"])
        second=self.load(status="available",page=2)
        self.assertEqual(len(second["rows"]),5); self.assertFalse(second["has_more"])
        self.assertEqual(len(self.load(search="rsc-124",status="available")["rows"]),1)
        other=self.load(game="Steam")
        self.assertTrue(all(not r["supported_game"] for r in other["coverage"] if r["provider"] in ("Topix","FoxReload","Bulk Epin")))
        self.assertEqual(other["rows"],[])
        with self.assertRaises(ValueError):self.load(page=301)
        with self.assertRaises(ValueError):self.load(search="x"*101)

    def test_product_search_matches_observed_terms_across_fields_before_paging(self):
        self.rsc([dict(offer_id="rsc-60", name="60 UC", price_usd="0.9", stock=1, platform="mobile"),
                  dict(offer_id="rsc-120", name="120 UC", price_usd="1.8", stock=0, platform="mobile")])
        for query in ("GLOBAL 60 UC", "uc   60 MOBILE", "auto rsc-cat 60"):
            with self.subTest(query=query):
                result = self.load(search=query, status="available")
                self.assertEqual([row["sku_id"] for row in result["rows"]], ["rsc-60"])
                self.assertFalse(result["coverage_complete"])
        self.assertEqual(self.load(search="60 UC PC", status="available")["rows"], [])
        self.assertEqual(self.load(search="120 UC", status="available")["rows"], [])
        self.assertEqual([row["sku_id"] for row in self.load(search="UC 120", status="out")["rows"]], ["rsc-120"])

    def test_unbound_old_cache_not_exposed_and_stale_prices_reference(self):
        self.rsc([dict(offer_id="rsc-60",name="60 UC",price_usd="0.9",stock=1,platform="mobile")])
        current=self.scope_a.get_provider_catalog_cache("resellcodes_rest")["payload"]
        with self.db.tx() as c:
            c.execute("UPDATE provider_catalog_cache SET payload_json=? WHERE user_id=? AND provider_key=?",
                      (json.dumps(current),self.scope_a.user_id,"resellcodes_rest"))
        self.assertEqual(self.load()["rows"],[])
        self.assertFalse(self.load()["coverage"][0]["credential_verified"])
        self.rsc([dict(offer_id="rsc-60",name="60 UC",price_usd="0.9",stock=1,platform="mobile")])
        older=self.load(now=self.now+timedelta(minutes=11))
        self.assertEqual(older["rows"][0]["status"],"reference")
        self.assertIsNone(older["rows"][0]["source_ref"])
        self.assertEqual(older["rows"][0]["peer_comparison"]["peer_count"],0)

    def test_scope_isolation_and_same_key_refresh_race(self):
        self.rsc([dict(offer_id="rsc-60",name="60 UC",price_usd="0.9",stock=1,platform="mobile")])
        other=self.perms.authorize(B,Feature.PLUGINS)
        self.assertEqual(connected_catalogue(other,shop=str(other.scope.connection_id),game=GAME,
            reauthorize=lambda:other,now=self.now)["rows"],[])
        with self.assertRaises(AccessDenied):self.load(shop=str(other.scope.connection_id))
        with self.assertRaises(AccessDenied):self.load(reauthorize=lambda:other)

        def changed(ctx,game):
            result=compare_cached_provider_catalogs(ctx,game)
            self.rsc([dict(offer_id="rsc-60",name="60 UC",price_usd="1.1",stock=1,platform="mobile")])
            return result
        with patch("modules.connected_catalogue.compare_cached_provider_catalogs",changed):
            with self.assertRaisesRegex(ValueError,"снимок изменились"):self.load()
        self.assertEqual(self.load()["rows"][0]["price"],"1.1")

    def test_reference_cap_and_unparsed_coverage_never_claim_complete(self):
        # Synthetic old cache larger than the current reader's small page; the
        # comparison adapter exposes only the first 40 unmatched references.
        self.partner("topix",[_row(f"topix-{i}",GAME,f"{100+i} UC","0.5","USD",None,"","",None,preview=True)
                              for i in range(45)])
        result=self.load(status="reference")
        source=next(entry for entry in result["coverage"] if entry["provider"]=="Topix")
        self.assertEqual(result["matched_loaded"],40)
        self.assertEqual(source["reference_cap_omitted"],5)
        self.assertEqual(source["projection_gap"],5)
        self.assertTrue(source["truncated"])
        self.assertFalse(result["coverage_complete"])

    def test_peer_projection_excludes_duplicate_refs_same_vendor_and_ambiguous_groups(self):
        def row(ref, provider, **changes):
            return dict(source_ref=ref, provider=provider, status="available", connected=True, public=False) | changes

        def group(*refs, **changes):
            return dict(confirmed=True, identity_confirmed=True, prices_fresh=True,
                        offers=[dict(link_ref=ref) for ref in refs]) | changes

        rows = [row("one","FoxReload"),row("same","FoxReload"),row("two","ReSellCodes"),
                row("three","Topix"),row("dup","Bulk Epin"),row("dup","Bulk Epin"),
                row("public","G2Bulk",public=True),row("unknown","GTD",status="unknown"),
                row("foreign","GTD",connected=False)]
        groups = [group("one","two"),group("one","three"),group("one","same"),
                  group("same","public","unknown","foreign","dup"),
                  group("same","two",identity_confirmed=False)]
        _peer_coverage(rows,groups)
        by={r["source_ref"]:r["peer_comparison"] for r in rows}
        self.assertEqual(by["one"]["reason"],"ambiguous_peer_group")
        self.assertEqual(by["two"]["peer_count"],0)
        self.assertTrue(all(r["peer_comparison"]["peer_count"]==0 for r in rows))
        self.assertTrue(all(not r["peer_comparison"]["can_rank"] for r in rows))

    def test_loaded_brands_beyond_comparison_allowlist_never_infer_peer_equivalence(self):
        from modules.yupay_catalog import game_cache_key
        self.scope_a.save_plugin_connection("yupay_reseller","a"*32)
        stamp=self.now.isoformat()
        def brand(name,slug,items):
            return dict(name=name,slug=slug,section="topups",category_slug="top-ups",region=None,loaded_at=stamp,
                products=[dict(category_slug="top-ups",fulfillment_type="direct_topup",skus=[dict(
                    sku_id=ref,sku_code=ref,name=title,kind="fixed",currency="USD",price_usd=price,in_stock=True,available=True)
                    for ref,title,price in items])])
        a="12345678-aaaa-4aaa-8aaa-000000000001";b="12345678-aaaa-4aaa-8aaa-000000000002";c="12345678-aaaa-4aaa-8aaa-000000000003"
        payload=dict(catalog_schema_version=2,priority_game="catalogue",brands=[
            brand("Warspear Online","warspear",[(a,"200 Miracle Coins","1.12")]),
            brand("MadOut 2","madout-2",[(b,"100 Gold + 200 Cash","1.25"),(c,"100 Gold","0.67")])])
        self.scope_a.save_provider_catalog_cache(game_cache_key("catalogue"),payload,expected_ref="a"*32)
        loaded=self.load(game="loaded",status="reference")
        self.assertEqual({row["title"] for row in loaded["game_choices"]},{"Warspear Online","MadOut 2"})
        self.assertEqual({row["sku_id"] for row in loaded["rows"]},{a,b,c})
        for row in loaded["rows"]:
            self.assertIsNone(row["source_ref"]);self.assertIsNone(row["unit"]);self.assertIsNone(row["quantity"])
            self.assertFalse(row["can_submit"]);self.assertFalse(row["stable_sku"])
            self.assertEqual(row["reason"],"exact_equivalence_unverified")
        self.assertEqual([row["sku_id"] for row in self.load(game="loaded",status="reference",search="200 Miracle Coins")["rows"]],[a])
        choice=next(row["id"] for row in loaded["game_choices"] if row["title"]=="MadOut 2")
        result=self.load(game=choice,status="reference",search="200 Cash")
        self.assertEqual([row["sku_id"] for row in result["rows"]],[b])
        self.assertEqual(self.load(game="loaded",status="available")["rows"],[])
        self.assertEqual(self.load(game="loaded:"+"0"*32,status="reference")["coverage"][0]["reason"],"not_loaded_or_unverified")
        self.scope_a.save_plugin_connection("yupay_reseller","b"*32)
        self.assertEqual(self.load(game="loaded",status="reference")["game_choices"],[])
