"""Signed normal checkout quote with real scope/cache/ledger; provider mock GET only."""
from dataclasses import replace
from datetime import timedelta
import copy
import unittest
from unittest.mock import patch

import httpx
from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from database.models import Plan
from database.procurement_credit import record_manual_credit
from modules.yupay_checkout_preview import checkout_preview
from modules.yupay_manual_purchase import ManualPurchase
from modules.yupay_operator_funding import OperatorFunding, FundingAttestation
from modules.yupay_catalog import game_cache_key, CATALOGUE_GAME
from plugins.yupay_merchant_transport import YuPayMerchantTransport
from tests.base import A, B, OWNER
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data
from tests.test_yupay_live_contract import SKU


class CheckoutPreviewHTTP(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides=dict(telegram_bot_token=TOKEN, rate_limit_requests=100,manual_procurement_credit=True)
    async def client(self,**changes):
        config=replace(self.config,**changes)
        client=TestClient(TestServer(create_app(config,self.make(config))))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def asyncSetUp(self):
        self.give(A,Plan.ULTRA); self.give(B,Plan.ULTRA)
        cid=self.connect_test_account(A,"seller-shop")
        self.connect_test_account(B,"other-shop")
        self.seller_ref=self.secrets.put(self.scope(A).user_id,"ypk_fixture_seller")
        owner_ref=self.secrets.put(self.scope(OWNER).user_id,"ypk_fixture_operator")
        self.scope(A).save_plugin_connection("yupay_reseller",self.seller_ref)
        self.scope(OWNER).save_plugin_connection("yupay_reseller",owner_ref)
        self.calls=[]; self.replace_on_read=False
        observed=self.now.isoformat()
        self.cache={"catalog_schema_version":2,"priority_game":CATALOGUE_GAME,"brands":[
            {"name":"Roblox","slug":"roblox","region":"us","section":"vouchers","category_slug":"gift-cards","loaded_at":observed,
             "products":[{"name":"Roblox","category_slug":"gift-cards","fulfillment_type":"gift_card_code","skus":[
                 {"sku_id":SKU,"sku_code":SKU,"name":"50 Robux","kind":"fixed","currency":"USD",
                  "price_usd":"0.81","in_stock":True,"available":True,"stock":2,"required_fields":[]}]}]}]}
        self.save_cache(self.cache)
        self.factory=lambda key:YuPayMerchantTransport(key,transport=httpx.MockTransport(self.provider))
        OperatorFunding(self.perms,self.secrets,transport_factory=self.factory).attest(OWNER,
            FundingAttestation("TEST-FUNDING","6",60000,0,0,0,0,int(self.now.timestamp())+3600,
                               "external_funding_received_and_checked_full_deposit"))
        record_manual_credit(self.perms,OWNER,dict(seller_telegram_id=A,amount_minor=15000,currency="RUB",
            payment_id="TEST-CREDIT",attestation="external_payment_received_and_checked"))
        self.calls.clear()
        self.http=await self.client()
        self.body=dict(shop=str(cid),sku_id=SKU,section="vouchers",observed_at=observed,request_key="test-preview-idempotency")
        patcher=patch("bot.miniapp.procurement_preview.checkout_preview",side_effect=lambda perms,secrets,actor,body,cache:
            checkout_preview(perms,secrets,actor,body,cache=cache,purchase_factory=lambda p,s:ManualPurchase(p,s,transport_factory=self.factory)))
        patcher.start();self.addCleanup(patcher.stop)

    def save_cache(self,payload):
        self.scope(A).save_provider_catalog_cache(game_cache_key(CATALOGUE_GAME),payload,expected_ref=self.seller_ref)

    def provider(self,request):
        self.assertEqual(request.method,"GET")
        self.assertEqual(request.headers["Authorization"],"Bearer ypk_fixture_operator")
        self.calls.append(request.url.path)
        if request.url.path.endswith("/me"):
            return httpx.Response(200,json={"merchant_id":"operator-xyz","status":"active","balance_usd":"6"})
        self.assertEqual(request.url.path,"/merchant/v2/vouchers/roblox")
        if self.replace_on_read:
            updated=copy.deepcopy(self.cache)
            updated["brands"][0]["products"][0]["skus"][0]["price_usd"]="1.20"
            self.save_cache(updated)
        return httpx.Response(200,json={"brand":{"slug":"roblox","region":"us"},"skus":[
            {"sku_id":SKU,"name":"50 Robux","price_usd":"0.80","in_stock":True,"stock":2,"fields":[]}]})

    async def post(self,body=None,*,actor=A,status=200,origin=None,client=None,path="/api/procurement/yupay/preview"):
        http=client or self.http
        headers={"Origin":origin or str(http.make_url("/").origin())}
        if actor is not None:
            headers["Authorization"]="tma "+signed_init_data(actor)
        r=await http.post(path,json=body or self.body,headers=headers)
        self.assertEqual(r.status,status,await r.text())
        self.assertIn("no-store",r.headers["Cache-Control"])
        return await r.json()

    async def test_actual_operator_quote_and_replay_no_debit(self):
        result=await self.post()
        self.assertEqual(result["status"],"preview")
        self.assertEqual((result["sku_id"],result["sku_name"],result["region"],result["provider_price_usd"]),
                         (SKU,"50 Robux","us","0.80"))
        self.assertEqual((result["total_minor"],result["available_minor"],result["shortfall_minor"],result["can_submit"]),
                         (8000,15000,0,False))
        self.assertNotIn("fingerprint",result);self.assertNotIn("merchant_id",result)
        self.assertEqual(self.calls,["/merchant/v2/me","/merchant/v2/vouchers/roblox"])
        self.calls.clear()
        self.assertEqual(await self.post(),result)
        self.assertEqual(self.calls,[])
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM yupay_live_manual_intents").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT count(*) FROM yupay_live_manual_orders").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT count(*) FROM procurement_entries").fetchone()[0],1)

    async def test_no_untrusted_scope_or_native_submit(self):
        await self.post(actor=None,status=401)
        await self.post(actor=B,status=403)
        await self.post(origin="https://other.invalid",status=403)
        await self.post(dict(self.body,price_usd="0.01"),status=400)
        await self.post(dict(self.body,region="us"),status=400)
        self.scope(A).team_member_add(771010,"operator");self.accept_team_invite(771010)
        await self.post(actor=771010,status=403)
        await self.post(client=await self.client(mock_mode=True),status=404)
        await self.post(path="/api/procurement/yupay/submit",status=404)
        self.assertEqual(self.calls,[])

    async def test_same_key_refresh_after_operator_read_fails_closed(self):
        self.replace_on_read=True
        result=await self.post()
        self.assertEqual(result,{"status":"unavailable","reason":"snapshot_changed","can_submit":False})
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM yupay_live_manual_intents").fetchone()[0],0)
        self.assertEqual(self.calls,["/merchant/v2/me","/merchant/v2/vouchers/roblox"])
        self.calls.clear();self.replace_on_read=False
        self.now+=timedelta(minutes=11)
        result=await self.post()
        self.assertEqual(result["status"],"unavailable")
        self.assertEqual(self.calls,[])

    async def test_preview_cache_is_bounded_and_never_writes_intents(self):
        from modules.yupay_checkout_preview import PreviewCache
        cache=PreviewCache(limit=2)
        view={"expires_at":100,"preview_id":"first"}
        self.assertEqual(cache.put((1,"a"),"rev",view,"policy",1),view)
        self.assertEqual(cache.put((1,"a"),"rev",dict(view,preview_id="second"),"policy",2),view)
        cache.put((1,"b"),"rev",view,"policy",2)
        cache.put((2,"c"),"rev",view,"policy",2)
        self.assertIsNone(cache.get((1,"a"),"rev",3))
        self.assertIsNone(cache.get((2,"c"),"rev",100))
        with self.assertRaisesRegex(ValueError,"intent_request_conflict"):
            cache.get((1,"b"),"different",3)
