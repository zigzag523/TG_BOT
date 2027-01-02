"""Actual signed Topix browse endpoint with provider mock transport."""
import asyncio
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

PATH="/api/plugins/catalogue/topix/games"
PID="mlbb"
VID="Weekly Elite Pack"
KEY="fixture-opaque-topix-token"
ORIGIN="https://shop.example.org"


class SignedTopix(ServiceBase,unittest.IsolatedAsyncioTestCase):
    config_overrides=dict(mock_mode=False,telegram_bot_token=TOKEN,rate_limit_requests=100)

    async def asyncSetUp(self):
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.other=self.connect_test_account(B,"seller-b")
        self.seller=self.scope(A)
        self.seller.save_plugin_connection(scoped_key(self.seller,"topix"),"a"*32)
        self.svc.plugin_manager=PluginManager(self.repo,self.secrets)
        self.calls=[]
        self.enterContext(patch("modules.topix_rate._BUCKETS",{}))
        factory=httpx.AsyncClient
        self.enterContext(patch("bot.miniapp.topix_catalogue.httpx.AsyncClient",side_effect=lambda **kw:factory(transport=httpx.MockTransport(self.respond),**kw)))
        self.enterContext(patch.object(self.secrets,"get",return_value=json.dumps([KEY,ORIGIN])))
        self.http=TestClient(TestServer(create_app(self.config,self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    def respond(self,request):
        self.assertEqual(request.headers["Origin"],ORIGIN)
        self.assertNotIn("Authorization",request.headers)
        self.assertEqual(request.method,"POST")
        path=request.url.path.rsplit("/",1)[1]
        body=json.loads(request.content);self.calls.append((path,body))
        self.assertEqual(body["api_key"],KEY)
        if path=="topix_games_data":
            return httpx.Response(200,json=dict(code="200",info={PID:"Mobile Legends|artwork", "pubgm":"PUBG Mobile|image"}))
        self.assertEqual(path,"topix_api_denominations")
        self.assertEqual(body,dict(api_key=KEY,game=PID,currency="USD"))
        return httpx.Response(200,json={VID:0.71,"86":1.11})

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
            self.assertTrue((await response.json())["user"]["can_read_topix_games"])
        await self.read(actor=None,expected=401)
        await self.read(actor=B,expected=403)
        await self.read(shop=str(self.other),expected=403)
        await self.read(query=f"shop={self.cid}&shop={self.cid}",expected=400)
        await self.read(page="31",expected=400)
        await self.read(product_id="bad/id",expected=400)
        for actor,role in ((981234,"operator"),(981235,"analyst")):
            self.seller.team_member_add(actor,role)
            self.accept_team_invite(actor)
            await self.read(actor=actor,expected=403)
        self.assertEqual(self.calls,[])
        data=await self.read(page="1",search="Mobile Legends",product_id=PID)
        self.assertEqual(self.calls,[("topix_games_data",dict(api_key=KEY)),("topix_api_denominations",dict(api_key=KEY,game=PID,currency="USD"))])
        row,second=data["detail"]["variants"]
        self.assertEqual(row["supplier_price_usd"],"0.71")
        self.assertIsNone(row["face_amount"]);self.assertFalse(row["can_submit"])
        script="""
          import assert from 'node:assert/strict';
          import {readFileSync} from 'node:fs';
          globalThis.window={localStorage:{getItem:()=>null},Telegram:{WebApp:{initData:'signed'}}};
          globalThis.document={getElementById:()=>null};
          const {topixGameMarkup}=await import('./bot/miniapp/static/js/screens/topix_games.js?v=325');
          const data=JSON.parse(readFileSync(0,'utf8'));
          const html=topixGameMarkup(data,{shop:data.shop,page:'1',product_id:data.detail.product_id});
          assert.match(html,/Справочно: 0.71 USD/);
          assert.match(html,/Weekly Elite Pack/);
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
                    self.assertFalse((await bootstrap.json())["user"]["can_read_topix_games"])
                    self.secrets.get.assert_not_called()
                    self.assertEqual(self.calls,[])

    async def test_selected_only_and_rotated_key(self):
        await self.read()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0][0],"topix_games_data")
        await self.read(product_id="missing",expected=502)
        self.assertEqual(len(self.calls),2)
        original=self.respond
        def rotate(request):
            response=original(request)
            self.seller.save_plugin_connection(scoped_key(self.seller,"topix"),"b"*32)
            return response
        self.respond=rotate
        await self.read(product_id=PID,expected=403)
        self.assertEqual(len(self.calls),3)

    async def test_rotation_during_admission_stops_old_key_reads(self):
        async def rotate(_key):
            await asyncio.sleep(0)
            self.seller.save_plugin_connection(scoped_key(self.seller,"topix"),"b"*32)
        with patch("modules.topix_game_catalogue.admit_topix_read",side_effect=rotate):
            await self.read(product_id=PID,expected=403)
        self.assertEqual(self.calls,[])

    async def test_rate_limit_service_body_never_becomes_denomination(self):
        original=self.respond
        def error(request):
            result=original(request)
            return (httpx.Response(200,json={"status":429,"retry_after":60})
                    if request.url.path.endswith("topix_api_denominations") else result)
        self.respond=error
        data=await self.read(product_id=PID,expected=502)
        self.assertNotIn("detail",data)
        self.assertNotIn("variants",data)
        self.assertNotIn("supplier_price_usd",str(data))
        self.assertEqual(len(self.calls),2)

    async def test_error_code_and_mixed_service_body_reject_entire_map(self):
        original=self.respond
        for body in ({"success":0,"error_code":403}, {VID:0.71,"Error-Code":403},
                     {VID:0.71,"metadata":{"status":429}}):
            with self.subTest(body=body):
                def error(request):
                    result=original(request)
                    return httpx.Response(200,json=body) if request.url.path.endswith("topix_api_denominations") else result
                self.respond=error
                data=await self.read(product_id=PID,expected=502)
                self.assertNotIn("detail",data)
                self.assertNotIn("variants",data)
                self.assertNotIn("supplier_price_usd",str(data))
