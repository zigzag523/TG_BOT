"""Actual signed GTD browse endpoint with provider mock transport."""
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

PATH="/api/plugins/catalogue/gtd/giftcards"
PID="a"*24
VID="b"*24
KEY="fixture-opaque-gtd-token"


class SignedGTD(ServiceBase,unittest.IsolatedAsyncioTestCase):
    config_overrides=dict(mock_mode=False,telegram_bot_token=TOKEN,rate_limit_requests=100)

    async def asyncSetUp(self):
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.other=self.connect_test_account(B,"seller-b")
        self.seller=self.scope(A)
        self.seller.save_plugin_connection(scoped_key(self.seller,"gtd"),"a"*32)
        self.svc.plugin_manager=PluginManager(self.repo,self.secrets)
        self.calls=[]
        factory=httpx.AsyncClient
        self.enterContext(patch("bot.miniapp.gtd_catalogue.httpx.AsyncClient",side_effect=lambda **kw:factory(transport=httpx.MockTransport(self.respond),**kw)))
        self.enterContext(patch.object(self.secrets,"get",return_value=KEY))
        self.http=TestClient(TestServer(create_app(self.config,self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    def respond(self,request):
        self.assertEqual(request.headers["Authorization"],"Bearer "+KEY)
        self.assertEqual(request.method,"POST")
        path=request.url.path.rsplit("/",1)[1]
        body=json.loads(request.content);self.calls.append((path,body))
        product=dict(id=PID,type="giftcards",title="Steam card",region="US",currency="USDT",
                     from_price="9.50",available=True,option_count=1)
        if path=="catalogue":
            return httpx.Response(200,json=dict(success=True,data=dict(products=[product],page=body["page"],per_page=20,total=21,total_pages=2)))
        self.assertEqual(path,"product")
        return httpx.Response(200,json=dict(success=True,data=product|{"variants":[dict(id=VID,title="Steam variant",region="US",currency="USDT",price="9.50",available=True,fields=[])]}))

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
            self.assertTrue((await response.json())["user"]["can_read_gtd_giftcards"])
        await self.read(actor=None,expected=401)
        await self.read(actor=B,expected=403)
        await self.read(shop=str(self.other),expected=403)
        await self.read(query=f"shop={self.cid}&shop={self.cid}",expected=400)
        await self.read(page="1001",expected=400)
        await self.read(product_id="bad",expected=400)
        for actor,role in ((981234,"operator"),(981235,"analyst")):
            self.seller.team_member_add(actor,role)
            self.accept_team_invite(actor)
            await self.read(actor=actor,expected=403)
        self.assertEqual(self.calls,[])
        data=await self.read(page="2",search="Steam",product_id=PID)
        self.assertEqual(self.calls,[("catalogue",dict(type="giftcards",page=2,per_page=20,q="Steam")),("product",dict(product=PID))])
        row,=data["detail"]["variants"]
        self.assertEqual(row["supplier_price_usdt"],"9.50")
        self.assertIsNone(row["face_amount"]);self.assertFalse(row["can_submit"])
        script="""
          import assert from 'node:assert/strict';
          import {readFileSync} from 'node:fs';
          globalThis.window={localStorage:{getItem:()=>null},Telegram:{WebApp:{initData:'signed'}}};
          globalThis.document={getElementById:()=>null};
          const {gtdGiftcardMarkup}=await import('./bot/miniapp/static/js/screens/gtd_giftcards.js?v=321');
          const data=JSON.parse(readFileSync(0,'utf8'));
          const html=gtdGiftcardMarkup(data,{shop:data.shop,page:'2',product_id:data.detail.product_id});
          assert.match(html,/Справочно: 9.50 USDT/);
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
                    self.assertFalse((await bootstrap.json())["user"]["can_read_gtd_giftcards"])
                    self.secrets.get.assert_not_called()
                    self.assertEqual(self.calls,[])
