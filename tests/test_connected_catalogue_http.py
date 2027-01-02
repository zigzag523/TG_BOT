"""Real signed Mini App connected catalogue endpoint; local cached provider rows only."""
from datetime import datetime, timezone
import json
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from database.models import Plan
from modules.plugin_manager import PluginManager
from modules.provider_comparison import compare_cached_provider_catalogs
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data
from tests.resellcodes_fixture import save_rsc

PATH = "/api/plugins/catalogue/connected"
GAME = "PUBG Mobile"


class SignedConnectedCatalogue(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides=dict(mock_mode=False,telegram_bot_token=TOKEN,rate_limit_requests=100)

    async def asyncSetUp(self):
        self.now=datetime.now(timezone.utc)
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.other=self.connect_test_account(B,"seller-b")
        self.seller=self.scope(A)
        self.seed("0.90")
        self.svc.plugin_manager=PluginManager(self.repo,self.secrets)
        self.http=TestClient(TestServer(create_app(self.config,self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        self.enterContext(patch("httpx.AsyncClient",side_effect=AssertionError("supplier network forbidden")))
        self.enterContext(patch.object(self.secrets,"get",side_effect=AssertionError("secret reads forbidden")))

    def seed(self,price):
        save_rsc(self.seller,{"categories_by_game":{"topups:PUBG Mobile":{"categories":[
            dict(category_id="rsc-cat",game=GAME,name="PUBG Mobile GLOBAL Auto",region="GLOBAL",variant="Auto",fulfillment_type="direct_topup")]}},
            "offers_by_category":{"topups:rsc-cat":{"data":{"offers":[
                dict(offer_id="rsc-60",name="60 UC",price_usd=price,stock=4,platform="mobile")]},"loaded_at":self.now.isoformat()}}})

    async def read(self,actor=A,expected=200,query=None,**changes):
        headers={"Authorization":"tma "+signed_init_data(actor)} if actor is not None else {}
        params=dict(shop=str(self.cid),game=GAME,status="all",page="1",search="")
        params.update(changes)
        response=await self.http.get(PATH+"?"+(urlencode(params) if query is None else query),headers=headers)
        text=await response.text()
        self.assertEqual(response.status,expected,text)
        self.assertIn("no-store",response.headers["Cache-Control"])
        self.assertNotIn("secret_ref",text)
        self.assertNotIn("a"*32,text)
        if expected!=200: self.assertNotIn("0.90",text)
        return await response.json()

    async def test_signed_exact_cache_success_and_denial(self):
        result=await self.read(status="available",search="rsc-60")
        self.assertEqual(result["shop"],str(self.cid))
        row,=result["rows"]
        self.assertEqual((row["sku_id"],row["price"],row["status"]),("rsc-60","0.90","available"))
        self.assertFalse(row["can_submit"])
        self.assertFalse(result["coverage_complete"])
        await self.read(actor=None,expected=401)
        await self.read(actor=B,expected=403)
        await self.read(shop=str(self.other),expected=403)
        different=await self.read(actor=B,shop=str(self.other))
        self.assertEqual(different["rows"],[])
        for actor,role in ((981234,"operator"),(981235,"analyst")):
            self.seller.team_member_add(actor,role)
            self.accept_team_invite(actor)
            await self.read(actor=actor,expected=403)

    async def test_duplicate_unknown_and_invalid_query_denied(self):
        base=urlencode(dict(shop=str(self.cid),game=GAME))
        for suffix in (f"&shop={self.cid}","&game=Roblox","&refresh=1","&provider=FoxReload",
                       "&status=invalid","&page=0","&page=301","&page=01","&search="+"x"*101):
            with self.subTest(suffix=suffix):
                await self.read(query=base+suffix,expected=400)
        await self.read(query=urlencode(dict(game=GAME)),expected=400)
        await self.read(query=urlencode(dict(shop=str(self.cid))),expected=400)
        response=await self.http.head(PATH+"?"+base,headers={"Authorization":"tma "+signed_init_data(A)})
        self.assertEqual(response.status,405)

    async def test_same_key_cache_change_mid_projection_denies_stale_response(self):
        def refresh(ctx,game):
            result=compare_cached_provider_catalogs(ctx,game)
            self.seed("1.10")
            return result
        with patch("modules.connected_catalogue.compare_cached_provider_catalogs",side_effect=refresh):
            await self.read(expected=400)
        self.assertEqual((await self.read())["rows"][0]["price"],"1.10")

    async def test_grant_revoked_mid_projection_denies_response(self):
        def revoke(ctx,game):
            result=compare_cached_provider_catalogs(ctx,game)
            self.repo.set_subscription_features(self.seller.user_id,[])
            return result
        with patch("modules.connected_catalogue.compare_cached_provider_catalogs",side_effect=revoke):
            await self.read(expected=403)

    async def test_signed_dynamic_brand_is_scope_bound_and_reference_only(self):
        from modules.yupay_catalog import game_cache_key
        sku="12345678-aaaa-4aaa-8aaa-000000000001"
        self.seller.save_plugin_connection("yupay_reseller","a"*32)
        self.seller.save_provider_catalog_cache(game_cache_key("catalogue"),dict(catalog_schema_version=2,priority_game="catalogue",brands=[
            dict(name="Warspear Online",slug="warspear",section="topups",category_slug="top-ups",loaded_at=self.now.isoformat(),
                products=[dict(category_slug="top-ups",fulfillment_type="direct_topup",skus=[dict(sku_id=sku,sku_code=sku,name="200 Miracle Coins",kind="fixed",currency="USD",price_usd="1.12")])])]),expected_ref="a"*32)
        result=await self.read(game="loaded",status="reference",search="Miracle Coins")
        choice,=result["game_choices"]
        self.assertEqual(choice["title"],"Warspear Online")
        row,=result["rows"]
        self.assertEqual(row["sku_id"],sku)
        self.assertIsNone(row["source_ref"]);self.assertFalse(row["can_submit"])
        self.assertEqual((await self.read(game=choice["id"],status="reference"))["rows"][0]["price"],"1.12")
        await self.read(actor=B,game=choice["id"],expected=403)
        other=await self.read(actor=B,shop=str(self.other),game="loaded",status="reference")
        self.assertEqual(other["game_choices"],[]);self.assertEqual(other["rows"],[])
