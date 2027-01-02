"""Standalone signed registration exercised through real middleware, mock provider only."""
from dataclasses import replace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import httpx
from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from database.models import Plan
from modules.plugin_manager import PluginManager
from tests.base import A,B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN,signed_init_data

KEY='fox-fixture-private-key'
PATH='/api/plugins/catalogue/foxreload/products'


class SignedFoxProducts(ServiceBase,unittest.IsolatedAsyncioTestCase):
    config_overrides=dict(mock_mode=False,telegram_bot_token=TOKEN,rate_limit_requests=100)

    async def asyncSetUp(self):
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,'seller-a');self.other=self.connect_test_account(B,'seller-b')
        self.scope(A).save_plugin_connection('foxreload_rest','a'*32)
        self.svc.plugin_manager=PluginManager(self.repo,self.secrets)
        self.calls=[]
        transport=httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        self.addAsyncCleanup(transport.aclose)
        self.enterContext(patch('modules.plugin_manager._shared_http_client',return_value=transport))
        self.enterContext(patch('modules.plugin_manager._foxreload_wait_global_rate_slot',return_value=None))
        self.enterContext(patch.object(self.secrets,'get',return_value=KEY))
        self.http=TestClient(TestServer(create_app(self.config,self.svc)));await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    def respond(self,req):
        self.assertEqual(req.headers['X-API-Key'],KEY);self.assertEqual(req.method,'GET')
        self.calls.append((req.url.path,dict(req.url.params)))
        if req.url.path=='/api/categories/':
            return httpx.Response(200,json={'items':[{'id':'software','name':'Software'}],'nextCursor':'cat-next'})
        self.assertEqual(req.url.params['category_id_or_slug'],'software')
        return httpx.Response(200,json={'items':[{'id':'sku','name':'License','price':'12.50','currency':'RUB','quantity':3}], 'nextCursor':'prod-next'})

    async def read(self,actor=A,expected=200,**params):
        headers={'Authorization':'tma '+signed_init_data(actor)} if actor else {}
        r=await self.http.get(PATH+'?'+urlencode({'shop':self.cid}|params),headers=headers)
        raw=await r.text();self.assertEqual(r.status,expected,raw);self.assertNotIn(KEY,raw)
        return await r.json()

    async def test_signed_scope_and_selected_page(self):
        await self.read(actor=None,expected=401);await self.read(actor=B,expected=403)
        await self.read(shop=self.other,expected=403)
        await self.read(category_id='bad/id',expected=400)
        self.assertEqual(self.calls,[])
        value=await self.read(category_id='software')
        self.assertEqual(value['detail']['products'][0]['supplier_price_rub'],'12.50')
        self.assertFalse(value['can_submit']);self.assertEqual(value['detail']['next_cursor'],'prod-next')
        self.assertEqual(len(self.calls),2)
        await self.read(category_id='software',product_cursor='prod-next',expected=502)

    async def test_rotation_during_detail_admission(self):
        slots=0
        async def slot():
            nonlocal slots
            slots+=1
            if slots==2:self.scope(A).save_plugin_connection('foxreload_rest','b'*32)
        with patch('modules.plugin_manager._foxreload_wait_global_rate_slot',side_effect=slot):
            await self.read(category_id='software',expected=403)
        self.assertEqual(len(self.calls),1)

    async def test_mock_and_mismatch_zero_key_reads(self):
        config=replace(self.config,mock_mode=True);svc=self.make(config)
        svc.plugin_manager=PluginManager(self.repo,self.secrets)
        for route_config in (config,self.config):
            async with TestClient(TestServer(create_app(route_config,svc))) as client:
                self.secrets.get.reset_mock()
                r=await client.get(PATH+'?shop='+str(self.cid),headers={'Authorization':'tma '+signed_init_data(A)})
                self.assertEqual(r.status,404);self.secrets.get.assert_not_called()
        self.assertFalse(self.calls)
