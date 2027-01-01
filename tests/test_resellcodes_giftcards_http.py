"""Actual signed ReSellCodes browse endpoint with provider mock transport."""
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
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data

PATH="/api/plugins/catalogue/resellcodes/giftcards"
PID="steam_us"
VID="card_10"
KEY="rsc_live_"+"a"*48


class SignedReSellCodes(ServiceBase,unittest.IsolatedAsyncioTestCase):
    config_overrides=dict(mock_mode=False,telegram_bot_token=TOKEN,rate_limit_requests=100)

    async def asyncSetUp(self):
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"seller-a")
        self.other=self.connect_test_account(B,"seller-b")
        self.seller=self.scope(A)
        self.seller.save_plugin_connection("resellcodes_rest","a"*32)
        self.svc.plugin_manager=PluginManager(self.repo,self.secrets)
        self.calls=[]
        transport=httpx.AsyncClient(transport=httpx.MockTransport(lambda req:self.respond(req)))
        self.addAsyncCleanup(transport.aclose)
        self.enterContext(patch("modules.plugin_manager._shared_http_client",return_value=transport))
        self.enterContext(patch("modules.plugin_manager._resellcodes_wait_rate_slot",return_value=None))
        self.enterContext(patch.object(self.secrets,"get",return_value=KEY))
        self.http=TestClient(TestServer(create_app(self.config,self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    def respond(self,request):
        self.assertEqual(request.headers["Authorization"],"Bearer "+KEY)
        self.assertEqual(request.method,"GET")
        path=request.url.path.rsplit("/",1)[1]
        body=dict(request.url.params);self.calls.append((path,body))
        product=dict(category_id=PID,name="Steam card")
        if path=="categories":
            return httpx.Response(200,json=dict(object="list",data=[product],total=1))
        self.assertEqual(path,"cards")
        self.assertEqual(request.url.path,"/api/v1/gift-cards/categories/steam_us/cards")
        return httpx.Response(200,json=dict(object="gift_card_offers",category_id=PID,name="Steam card",
            offers=[dict(card_id=VID,name="Steam variant",price_usd="9.5000",stock=4,min_quantity=1,max_quantity=3)]))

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
            self.assertTrue((await response.json())["user"]["can_read_resellcodes_giftcards"])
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
        data=await self.read(page="1",search="Steam",product_id=PID)
        self.assertEqual(self.calls,[("categories",dict(limit="600",q="Steam")),("cards",{})])
        row,=data["detail"]["variants"]
        self.assertEqual(row["supplier_price_usd"],"9.5000")
        self.assertIsNone(row["face_amount"]);self.assertFalse(row["can_submit"])
        script="""
          import assert from 'node:assert/strict';
          import {readFileSync} from 'node:fs';
          globalThis.window={localStorage:{getItem:()=>null},Telegram:{WebApp:{initData:'signed'}}};
          globalThis.document={getElementById:()=>null};
          const {resellcodesGiftcardMarkup}=await import('./bot/miniapp/static/js/screens/resellcodes_giftcards.js?v=323');
          const data=JSON.parse(readFileSync(0,'utf8'));
          const html=resellcodesGiftcardMarkup(data,{shop:data.shop,page:'1',product_id:data.detail.product_id});
          assert.match(html,/Справочно: 9.5000 USD/);
          assert.match(html,/Steam variant/);assert.match(html,/Остаток: 4/);assert.match(html,/Количество: 1–3/);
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
                    self.assertFalse((await bootstrap.json())["user"]["can_read_resellcodes_giftcards"])
                    self.secrets.get.assert_not_called()
                    self.assertEqual(self.calls,[])

    async def test_selected_only_and_rotated_key(self):
        await self.read()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0][0],"categories")
        await self.read(product_id="missing",expected=502)
        self.assertEqual(len(self.calls),2)
        original=self.respond
        def rotate(request):
            response=original(request)
            self.seller.save_plugin_connection("resellcodes_rest","b"*32)
            return response
        self.respond=rotate
        await self.read(product_id=PID,expected=403)
        self.assertEqual(len(self.calls),3)

    async def test_category_rotation_during_rate_wait_sends_zero_old_key_reads(self):
        async def rotate(_fingerprint):
            await asyncio.sleep(0)
            self.seller.save_plugin_connection("resellcodes_rest","b"*32)
        with patch("modules.plugin_manager._resellcodes_wait_rate_slot",side_effect=rotate):
            await self.read(product_id=PID,expected=403)
        self.assertEqual(self.calls,[])

    async def test_detail_rotation_during_rate_wait_stops_before_old_key_detail(self):
        slots=0
        async def rotate_second(_fingerprint):
            nonlocal slots
            slots+=1
            await asyncio.sleep(0)
            if slots==2:self.seller.save_plugin_connection("resellcodes_rest","b"*32)
        with patch("modules.plugin_manager._resellcodes_wait_rate_slot",side_effect=rotate_second):
            await self.read(product_id=PID,expected=403)
        self.assertEqual(slots,2)
        self.assertEqual(self.calls,[("categories",dict(limit="600"))])
