"""Actual signed BulkEpin browse endpoint with provider mock transport."""
import json
from dataclasses import replace
import subprocess
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import httpx
from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from database.models import Plan
from modules.plugin_manager import PluginManager
from modules.partner_catalogs import scoped_key
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data

PATH="/api/plugins/catalogue/bulkepin/giftcards"
PID="steam_us"
VID="card_10"
KEY="fixture-opaque-bulkepin-token"


class SignedBulkEpin(ServiceBase,unittest.IsolatedAsyncioTestCase):
    config_overrides=dict(mock_mode=False,telegram_bot_token=TOKEN,rate_limit_requests=100)

    async def asyncSetUp(self):
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.other=self.connect_test_account(B,"seller-b")
        self.seller=self.scope(A)
        self.seller.save_plugin_connection(scoped_key(self.seller,"bulkepin"),"a"*32)
        self.svc.plugin_manager=PluginManager(self.repo,self.secrets)
        self.calls=[]
        factory=httpx.AsyncClient
        self.enterContext(patch("bot.miniapp.bulkepin_catalogue.httpx.AsyncClient",side_effect=lambda **kw:factory(transport=httpx.MockTransport(self.respond),**kw)))
        self.enterContext(patch.object(self.secrets,"get",return_value=KEY))
        self.http=TestClient(TestServer(create_app(self.config,self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    def respond(self,request):
        self.assertEqual(request.headers["Authorization"],"Bearer "+KEY)
        self.assertEqual(request.method,"GET")
        path=request.url.path.rsplit("/",1)[1]
        body=dict(request.url.params);self.calls.append((path,body))
        product=dict(category_id=PID,name="Steam card",region="US")
        if path=="products":
            return httpx.Response(200,json=dict(ok=True,kind="giftcards",items=[product],offset=int(body["offset"]),limit=20,total=21))
        self.assertEqual(path,"offers")
        return httpx.Response(200,json=dict(ok=True,kind="giftcards",required_params=[],offers=[dict(card_id=VID,name="Steam variant",region="US",price_usd=9.5)]))

    async def read(self,actor=A,expected=200,query=None,**params):
        headers={"Authorization":"tma "+signed_init_data(actor)} if actor is not None else {}
        url=PATH+"?"+(urlencode(dict(shop=str(self.cid))|params) if query is None else query)
        response=await self.http.get(url,headers=headers)
        body=await response.text()
        self.assertEqual(response.status,expected,body)
        self.assertIn("no-store",response.headers["Cache-Control"])
        self.assertNotIn(KEY,body);self.assertNotIn("secret_ref",body)
        return await response.json()

    async def test_signed_scope_and_selected_variant(self):
        with patch.object(self.svc,"miniapp_dashboard",return_value={"can_manage_connections":True,"active_connection_status":"active","features":["plugins"],"connections":[]}), patch.object(self.svc,"miniapp_refresh_dashboard_balance",None):
            response=await self.http.get("/api/bootstrap",headers={"Authorization":"tma "+signed_init_data(A)})
            self.assertEqual(response.status,200)
            self.assertTrue((await response.json())["user"]["can_read_bulkepin_giftcards"])
        await self.read(actor=None,expected=401)
        await self.read(actor=B,expected=403)
        await self.read(shop=str(self.other),expected=403)
        await self.read(query=f"shop={self.cid}&shop={self.cid}",expected=400)
        await self.read(page="1001",expected=400)
        await self.read(product_id="bad/id",expected=400)
        for actor,role in ((981234,"operator"),(981235,"analyst")):
            self.seller.team_member_add(actor,role)
            self.accept_team_invite(actor)
            await self.read(actor=actor,expected=403)
        self.assertEqual(self.calls,[])
        data=await self.read(page="2",search="Steam",product_id=PID)
        self.assertEqual(self.calls,[("products",dict(kind="giftcards",limit="20",offset="20",search="Steam")),("offers",dict(kind="giftcards",id=PID))])
        row,=data["detail"]["variants"]
        self.assertEqual(row["supplier_price_usd"],"9.5")
        self.assertIsNone(row["face_amount"]);self.assertFalse(row["can_submit"])
        script="""
          import assert from 'node:assert/strict';
          import {readFileSync} from 'node:fs';
          globalThis.window={localStorage:{getItem:()=>null},Telegram:{WebApp:{initData:'signed'}}};
          globalThis.document={getElementById:()=>null};
          const {bulkepinGiftcardMarkup}=await import('./bot/miniapp/static/js/screens/bulkepin_giftcards.js?v=322');
          const data=JSON.parse(readFileSync(0,'utf8'));
          const html=bulkepinGiftcardMarkup(data,{shop:data.shop,page:'2',product_id:data.detail.product_id});
          assert.match(html,/Справочно: 9.5 USD/);
          assert.match(html,/Steam variant/);
          assert.doesNotMatch(html,/Купить|Самый выгодный/);
        """
        run=subprocess.run(["node","--input-type=module","-e",script],input=json.dumps(data),text=True,capture_output=True,timeout=15)
        self.assertEqual(run.returncode,0,run.stderr)

    async def test_mock_and_mismatched_config_never_resolve_key(self):
        mock_config=replace(self.config,mock_mode=True)
        mock_service=self.make(mock_config)
        mock_service.plugin_manager=PluginManager(self.repo,self.secrets)
        for route_config,svc in ((mock_config,mock_service),(self.config,mock_service)):
            with self.subTest(mode=route_config.mock_mode):
                svc.miniapp_dashboard=lambda actor:{"can_manage_connections":True,"active_connection_status":"active","features":["plugins"],"connections":[]}
                svc.miniapp_refresh_dashboard_balance=None
                async with TestClient(TestServer(create_app(route_config,svc))) as client:
                    self.secrets.get.reset_mock()
                    headers={"Authorization":"tma "+signed_init_data(A)}
                    response=await client.get(PATH+"?shop="+str(self.cid),headers=headers)
                    self.assertEqual(response.status,404)
                    bootstrap=await client.get("/api/bootstrap",headers=headers)
                    self.assertEqual(bootstrap.status,200,await bootstrap.text())
                    self.assertFalse((await bootstrap.json())["user"]["can_read_bulkepin_giftcards"])
                    self.secrets.get.assert_not_called()
                    self.assertEqual(self.calls,[])

    async def test_selected_only_and_rotated_key(self):
        await self.read()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0][0],"products")
        await self.read(product_id="missing",expected=502)
        self.assertEqual(len(self.calls),2)
        original=self.respond
        def rotate(request):
            response=original(request)
            self.seller.save_plugin_connection(scoped_key(self.seller,"bulkepin"),"b"*32)
            return response
        self.respond=rotate
        await self.read(product_id=PID,expected=403)
        self.assertEqual(len(self.calls),3)

    async def test_null_price_duplicate_and_wrong_category_are_not_eligible(self):
        original=self.respond
        def modified(request):
            response=original(request)
            if request.url.path.endswith("/offers"):
                return httpx.Response(200,json=dict(ok=True,kind="giftcards",offers=[
                    dict(card_id="unknown",name="Unknown",price_usd=None),
                    dict(card_id="duplicate",name="First",price_usd=1),
                    dict(card_id="duplicate",name="Second",price_usd=2),
                    dict(card_id="foreign",name="Foreign",category_id="wrong",price_usd=3),
                ]))
            return response
        self.respond=modified
        data=await self.read(product_id=PID)
        self.assertTrue(data["detail"]["partial"])
        row,=data["detail"]["variants"]
        self.assertEqual(row["variant_id"],"unknown")
        self.assertIsNone(row["supplier_price_usd"])
        self.assertIsNone(row["reported_availability"])
        self.assertFalse(row["can_submit"])
