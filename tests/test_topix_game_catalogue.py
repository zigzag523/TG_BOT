"""Offline Topix selected denomination and shared rate admission regressions."""
import asyncio
import json
from unittest.mock import Mock,patch
import httpx

from core.permissions import AccessDenied,Feature
from database.models import Plan
from modules.partner_catalogs import PartnerCatalogError,_topix,scoped_key,manage_catalog
from modules.topix_game_catalogue import browse_topix_games
from modules.topix_rate import TopixRateLimited,admit_topix_read
from tests.base import A,B,Base

KEY="fixture-topix-key"
ORIGIN="https://shop.example.org"


class TopixGames(Base):
    def setUp(self):
        super().setUp()
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.other=self.connect_test_account(B,"seller-b")
        self.ctx=self.perms.authorize(A,Feature.PLUGINS)
        self.key=scoped_key(self.ctx.scope,"topix")
        self.ctx.scope.save_plugin_connection(self.key,"a"*32)
        self.secrets=Mock();self.secrets.get.return_value=json.dumps([KEY,ORIGIN])
        self.calls=[]
        self.enterContext(patch("modules.topix_rate._BUCKETS",{}))
        self.games={"mlbb":"Mobile Legends|https://image.example/img.png","pubgm":"PUBG Mobile|img"}
        self.prices={"86":1.11,"Weekly Elite Pack":0.71,"unknown":None,"invalid":False}

    def response(self,request):
        self.assertEqual(request.method,"POST")
        self.assertEqual(request.headers["Origin"],ORIGIN)
        body=json.loads(request.content)
        self.assertEqual(body["api_key"],KEY)
        path=request.url.path.rsplit("/",1)[1]
        self.calls.append((path,body))
        if path=="topix_games_data":return httpx.Response(200,json=dict(code="200",info=self.games))
        self.assertEqual(path,"topix_api_denominations")
        self.assertEqual(body,dict(api_key=KEY,game="mlbb",currency="USD"))
        return httpx.Response(200,json=self.prices)

    def factory(self,**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.response),**kwargs)

    def read(self,**kwargs):
        args=dict(shop=str(self.cid),reauthorize=lambda:self.perms.authorize(A,Feature.PLUGINS,audit=False),
                  client_factory=self.factory,clock=self.repo.clock)
        return asyncio.run(browse_topix_games(self.ctx,self.secrets,**(args|kwargs)))

    def test_exact_name_and_denomination_reference_only(self):
        data=self.read(search="Mobile Legends")
        self.assertEqual(len(self.calls),1)
        self.assertEqual(data["products"][0]["title"],"Mobile Legends")
        self.assertIsNone(data["detail"])
        data=self.read(search="Mobile Legends",product_id="mlbb")
        first,second=data["detail"]["variants"]
        self.assertEqual((first["variant_id"],first["supplier_price_usd"]),("86","1.11"))
        self.assertEqual((second["variant_id"],second["supplier_price_usd"]),("Weekly Elite Pack","0.71"))
        self.assertIsNone(first["face_amount"]);self.assertIsNone(first["reported_availability"])
        self.assertFalse(second["can_submit"]);self.assertTrue(data["detail"]["partial"])
        self.assertNotIn(KEY,str(data));self.assertNotIn(ORIGIN,str(data))

    def test_scope_rotation_after_admission_stops_before_transport(self):
        with self.assertRaises(AccessDenied):self.read(shop=str(self.other))
        self.secrets.get.assert_not_called()
        async def rotate(_key):
            await asyncio.sleep(0)
            self.ctx.scope.save_plugin_connection(self.key,"b"*32)
        with patch("modules.topix_game_catalogue.admit_topix_read",side_effect=rotate):
            with self.assertRaises(AccessDenied):self.read(product_id="mlbb")
        self.assertEqual(self.calls,[])

    def test_detail_rotation_and_not_selected(self):
        with self.assertRaises(PartnerCatalogError):self.read(search="PUBG",product_id="mlbb")
        self.assertEqual(len(self.calls),1)
        calls=0
        async def rotate_second(_key):
            nonlocal calls
            calls+=1
            await asyncio.sleep(0)
            if calls==2:self.ctx.scope.save_plugin_connection(self.key,"b"*32)
        with patch("modules.topix_game_catalogue.admit_topix_read",side_effect=rotate_second):
            with self.assertRaises(AccessDenied):self.read(product_id="mlbb")
        self.assertEqual([path for path,_ in self.calls],["topix_games_data","topix_games_data"])

    def test_combined_budget_old_and_new_then_429_without_transport(self):
        async def old():
            async with self.factory() as client:
                return await _topix(client,"Mobile Legends",KEY,ORIGIN)
        with patch("modules.topix_rate._clock",return_value=100):
            for _ in range(9):asyncio.run(old()) # 9 games and 9 prices
            self.read(product_id="mlbb") # two remaining slots
            self.assertEqual(len(self.calls),20)
            with self.assertRaises(PartnerCatalogError) as caught:self.read()
            self.assertEqual(caught.exception.status,429)
            self.assertEqual(len(self.calls),20)
            with self.assertRaises(TopixRateLimited):asyncio.run(old())
            self.assertEqual(len(self.calls),20)
        with patch("modules.topix_rate._clock",return_value=160.01):
            self.read()
            self.assertEqual(len(self.calls),21)

    def test_old_refresh_rotation_during_admission_stops_old_key_transport(self):
        factory=httpx.AsyncClient
        async def rotate(_key):
            await asyncio.sleep(0)
            self.ctx.scope.save_plugin_connection(self.key,"b"*32)
        with patch("modules.topix_rate.admit_topix_read",side_effect=rotate), patch(
                "modules.partner_catalogs.httpx.AsyncClient",side_effect=lambda **kwargs:factory(transport=httpx.MockTransport(self.response),**kwargs)):
            with self.assertRaises(ValueError):
                asyncio.run(manage_catalog(self.ctx,self.secrets,"topix","Mobile Legends","refresh",
                    reauthorize=lambda:self.perms.authorize(A,Feature.PLUGINS,audit=False)))
        self.assertEqual(self.calls,[])
        self.assertEqual(self.ctx.scope.get_plugin_connection(self.key)["secret_ref"],"b"*32)
