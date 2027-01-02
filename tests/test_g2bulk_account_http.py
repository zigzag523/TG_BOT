"""Ordinary route tested through actual Mini App HMAC/origin/JSON callbacks."""
import json
import subprocess
import unittest
from dataclasses import replace
from unittest.mock import patch

import httpx
from aiohttp.test_utils import TestClient,TestServer
from bot.miniapp.server import create_app
from database.models import Plan
from modules.g2bulk_account import G2BulkAccount
from modules.plugin_manager import PluginManager
from tests.base import A,B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN,signed_init_data

ROOT="/api/plugins/g2bulk/account"
KEY="synthetic-g2bulk-only"
UID="USR2604117F2N9QK4WD8M"


class SignedG2BulkAccount(ServiceBase,unittest.IsolatedAsyncioTestCase):
    config_overrides=dict(mock_mode=False,telegram_bot_token=TOKEN,rate_limit_requests=100)

    async def asyncSetUp(self):
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.other=self.connect_test_account(B,"seller-b")
        self.svc.plugin_manager=PluginManager(self.repo,self.secrets)
        self.calls=[]
        def account(config,perms,secrets,**kw):
            return G2BulkAccount(config,perms,secrets,client_factory=self.factory,**kw)
        self.enterContext(patch("bot.miniapp.g2bulk_account.G2BulkAccount",side_effect=account))
        self.http=TestClient(TestServer(create_app(self.config,self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    def factory(self,**kw):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.respond),**kw)

    def respond(self,request):
        self.assertEqual(request.method,"GET")
        path=request.url.path
        self.calls.append((path,request.headers.get("X-API-Key")))
        if path=="/v1/getMe":
            self.assertEqual(request.headers.get("X-API-Key"),KEY)
            return httpx.Response(200,json=dict(success=True,user_uid=UID,user_id=1,balance=10))
        self.assertNotIn("X-API-Key",request.headers)
        if path=="/v1/products/7":
            return httpx.Response(200,json=dict(success=True,product=dict(id=7,type="variable",value_currency="EUR",min_value=5,max_value=20,value_step=5,max_cards=1,stock=-1)))
        self.assertEqual(path,"/v1/products/7/quote")
        self.assertEqual(dict(request.url.params),{"card_value":"10","quantity":"1"})
        return httpx.Response(200,json=dict(success=True,quote=dict(type="variable",product_id=7,quantity=1,card_value=10,currency="USD",value_currency="EUR",price=8.5,unit_price=8.5)))

    def headers(self,actor=A):
        return {"Authorization":"tma "+signed_init_data(actor),"Origin":str(self.http.make_url("/").origin())} if actor is not None else {}

    async def request(self,path,*,method="GET",body=None,actor=A,status=200,headers=None):
        response=await self.http.request(method,ROOT+path,headers=self.headers(actor) if headers is None else headers,
                                         **({"json":body} if body is not None else {}))
        raw=await response.text()
        self.assertEqual(response.status,status,raw)
        self.assertNotIn(KEY,raw);self.assertNotIn("secret_ref",raw)
        return await response.json()

    async def test_signed_connection_scope_and_preview_renderer(self):
        body=dict(shop=str(self.cid),token=KEY)
        await self.request("/connect",method="POST",body=body,actor=None,status=401)
        await self.request("/connect",method="POST",body=body,actor=B,status=403)
        await self.request("/connect",method="POST",body=body,headers={"Authorization":"tma "+signed_init_data(A),"Origin":"https://foreign.invalid"},status=403)
        self.scope(A).team_member_add(771234,"operator");self.accept_team_invite(771234)
        await self.request("/connect",method="POST",body=body,actor=771234,status=403)
        await self.request("/status?shop="+str(self.other),status=403)
        data=await self.request("/status?shop="+str(self.cid))
        self.assertFalse(data["connected"]);self.assertEqual(self.calls,[])
        data=await self.request("/connect",method="POST",body=body)
        self.assertTrue(data["connected"]);self.assertEqual(data["user_uid"],UID)
        data=await self.request("/status?shop="+str(self.cid))
        self.assertEqual(len(self.calls),1);self.assertNotIn("balance_usd",data)
        await self.request("/profile?shop="+str(self.cid))
        data=await self.request(f"/variable-preview?shop={self.cid}&product_id=7&card_value=10&value_currency=EUR")
        self.assertFalse(data["can_submit"]);self.assertEqual(data["total_usd"],"8.5")
        self.assertEqual(self.calls,[("/v1/getMe",KEY),("/v1/getMe",KEY),("/v1/getMe",KEY),("/v1/products/7",None),("/v1/products/7/quote",None)])
        script="""
          import assert from 'node:assert/strict';
          import {readFileSync} from 'node:fs';
          globalThis.window={localStorage:{getItem:()=>null},Telegram:{WebApp:{initData:'signed'}}};
          globalThis.document={getElementById:()=>null};
          const {g2bulkVariableMarkup}=await import('./bot/miniapp/static/js/screens/g2bulk_account.js');
          const d=JSON.parse(readFileSync(0,'utf8'));
          const html=g2bulkVariableMarkup(d,{shop:d.shop,product_id:'7',card_value:'10',value_currency:'EUR'},d.user_uid);
          assert.match(html,/Справочная цена: 8.5 USD/);assert.doesNotMatch(html,/Купить/);
        """
        run=subprocess.run(["node","--input-type=module","-e",script],input=json.dumps(data),text=True,capture_output=True,timeout=15)
        self.assertEqual(run.returncode,0,run.stderr)

    async def test_mock_and_mismatched_context_no_route(self):
        mock=replace(self.config,mock_mode=True)
        svc=self.make(mock);svc.plugin_manager=PluginManager(self.repo,self.secrets)
        for config in (mock,self.config):
            async with TestClient(TestServer(create_app(config,svc))) as client:
                response=await client.get(ROOT+"/status?shop="+str(self.cid),headers={"Authorization":"tma "+signed_init_data(A)})
                self.assertEqual(response.status,404)
        self.assertEqual(self.calls,[])

    async def test_public_catalog_never_claims_authenticated_connection(self):
        async def roster(actor):
            response=await self.http.get("/api/plugins",headers=self.headers(actor))
            self.assertEqual(response.status,200,await response.text())
            data=await response.json()
            public=next(row for row in data["plugins"] if row["key"]=="g2bulk_public")
            self.assertIs(public["connected"],False)
            self.assertEqual(public["status"],"public_read_only")
            self.assertNotIn(KEY,str(data))
        await roster(A)
        data=await self.request("/status?shop="+str(self.cid))
        self.assertFalse(data["connected"])
        self.assertEqual(self.calls,[])
        await self.request("/connect",method="POST",body=dict(shop=str(self.cid),token=KEY))
        await roster(A);await roster(B)
        data=await self.request("/status?shop="+str(self.cid))
        self.assertTrue(data["connected"])
        other=await self.request("/status?shop="+str(self.other),actor=B)
        self.assertFalse(other["connected"])
        self.assertEqual(self.calls,[("/v1/getMe",KEY)])

    async def test_public_offer_never_eligible_pair_or_link(self):
        self.scope(A).save_provider_catalog_cache("g2bulk_public",dict(games=[
            dict(code="pubg-a",name="PUBG Mobile",currency="USD",topup_info=dict(fields=["userid"],notes=""),
                 catalogues=[dict(id=7,name="60 UC",amount="0.85",variant="Auto",platform="mobile",stock=5,region="GLOBAL")])]))
        from tests.resellcodes_fixture import save_rsc
        save_rsc(self.scope(A),{"categories_by_game":{"topups:PUBG Mobile":{"categories":[dict(category_id="pubg",game="PUBG Mobile",name="PUBG Mobile Global Auto",region="GLOBAL",variant="Auto",fulfillment_type="direct_topup")]}},"offers_by_category":{"topups:pubg":{"data":{"offers":[dict(offer_id="60_uc",name="60 UC",price_usd="0.9",stock=4,platform="mobile")]}}}})
        async def check():
            response=await self.http.get("/api/plugins/comparison?game=PUBG+Mobile",headers=self.headers(A))
            self.assertEqual(response.status,200,await response.text())
            data=await response.json()
            self.assertFalse(data["stats"]["G2Bulk"]["connected"])
            self.assertFalse(any(row["provider"]=="G2Bulk" for row in data["standalone_offers"]+ [offer for group in data["groups"] for offer in group["offers"]]))
            row,=data["unmatched"]["G2Bulk"]
            self.assertIn("Публичный каталог",row["reason"]);self.assertNotIn("link_ref",row)
            self.assertTrue(row["preview"])
        await check();self.assertEqual(self.calls,[])
        await self.request("/connect",method="POST",body=dict(shop=str(self.cid),token=KEY))
        await check();self.assertEqual(self.calls,[("/v1/getMe",KEY)])
