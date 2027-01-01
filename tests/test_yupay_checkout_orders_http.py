"""Normal Mini App signed checkout journey; all supplier I/O is MockTransport."""
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

import httpx

from modules.yupay_manual_purchase import ManualPurchase
from tests import test_yupay_checkout_preview_http as preview
from tests.base import A,B,OWNER
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import signed_init_data
from tests.test_yupay_live_contract import CREATE,READ,CODE


class CheckoutOrdersHTTP(ServiceBase,unittest.IsolatedAsyncioTestCase):
    config_overrides=preview.CheckoutPreviewHTTP.config_overrides
    client=preview.CheckoutPreviewHTTP.client
    save_cache=preview.CheckoutPreviewHTTP.save_cache
    post=preview.CheckoutPreviewHTTP.post
    async def asyncSetUp(self):
        self.order_id=None
        self.posts=0
        self.lose_ack=False
        await preview.CheckoutPreviewHTTP.asyncSetUp(self)
        p=patch("bot.miniapp.procurement_preview.ManualPurchase",
                side_effect=lambda perms,secrets:ManualPurchase(perms,secrets,transport_factory=self.factory))
        p.start();self.addCleanup(p.stop)

    def provider(self,request):
        if request.method=="POST":
            self.assertEqual(request.url.host,"api.yupay.uz")
            self.assertEqual(request.headers["Authorization"],"Bearer ypk_fixture_operator")
            self.posts+=1
            body=json.loads(request.content)
            self.order_id=body["order_id"]
            self.assertEqual(body["max_price"],"0.80")
            self.assertEqual(self.scope(A).procurement_balance()["reserved_minor"],8000)
            if self.lose_ack:
                raise httpx.ReadTimeout("synthetic lost acknowledgment")
            return httpx.Response(201,json=CREATE|dict(order_id=self.order_id,price_usd="0.80",
                balance_usd="5.20",created_at=self.now.isoformat()))
        if self.order_id and request.url.path.endswith("/"+self.order_id):
            self.assertEqual(request.headers["Authorization"],"Bearer ypk_fixture_operator")
            stamp=self.now.isoformat()
            delivered=(self.now+timedelta(seconds=1)).isoformat()
            return httpx.Response(200,json=READ|dict(order_id=self.order_id,price_usd="0.80",
                created_at=stamp,paid_at=stamp,delivered_at=delivered,
                delivery=READ["delivery"]|{"delivered_at":delivered}))
        return preview.CheckoutPreviewHTTP.provider(self,request)

    async def get(self,path,*,actor=A,status=200,client=None):
        http=client or self.http
        r=await http.get(path,headers={"Authorization":"tma "+signed_init_data(actor)})
        self.assertEqual(r.status,status,await r.text())
        self.assertIn("no-store",r.headers["Cache-Control"])
        return await r.json()

    async def prepare(self,client=None):
        quote=await self.post(client=client)
        payload=self.body|dict(preview_id=quote["preview_id"],expected_total_minor=quote["total_minor"],confirm=True)
        result=await self.post(payload,client=client,path="/api/procurement/yupay/orders/prepare")
        return payload,result

    async def test_full_signed_workflow_one_debit_and_exclusive_reveal(self):
        # The live flag is true only in this isolated fixture with MockTransport.
        client=await self.client(yupay_live_purchase=True)
        payload,intent=await self.prepare(client)
        self.assertEqual(await self.post(payload,client=client,path="/api/procurement/yupay/orders/prepare"),intent)
        oid=intent["order_id"]
        action=dict(order_id=oid,fingerprint=intent["fingerprint"],confirm=True)
        path="/api/procurement/yupay/orders/"
        current=await self.get(path+oid,client=client)
        self.assertEqual(current["status"],"AWAITING_REVIEW")
        self.assertFalse(current["can_submit"])
        self.assertEqual(self.scope(A).procurement_balance()["reserved_minor"],0)
        await self.post(action,client=client,path=path+"submit")
        self.assertEqual(self.posts,0)
        await self.get(path+oid,actor=B,status=400,client=client)
        adminpath="/api/admin/procurement/yupay/orders"
        await self.get(adminpath,actor=A,status=403,client=client)
        pending=await self.get(adminpath,actor=OWNER,client=client)
        self.assertTrue(pending["orders"][0]["can_review"])
        self.assertEqual(pending["orders"][0]["seller_telegram_id"],A)
        review=action|dict(provider_authority_ref="fixture-provider-permission",distribution_authority_ref="fixture-resale-permission")
        await self.post(review,path=adminpath+"/review",actor=A,status=403,client=client)
        reviewed=await self.post(review,path=adminpath+"/review",actor=OWNER,client=client)
        self.assertEqual(reviewed["status"],"READY")
        self.assertFalse(reviewed["can_submit"])
        self.assertTrue((await self.get(path+oid,client=client))["can_submit"])
        await self.post(action|{"confirm":False},path=path+"submit",status=400,client=client)
        await self.post(action,path=path+"submit",origin="https://other.invalid",status=403,client=client)
        await self.post(action,path=path+"submit",status=403,client=self.http)
        self.assertEqual(self.posts,0)
        first=await self.post(action,path=path+"submit",client=client)
        self.assertEqual(first["status"],"UNKNOWN")
        self.assertTrue(first["can_reconcile"])
        repeat=await self.post(action,path=path+"submit",client=client)
        self.assertEqual(repeat["status"],"UNKNOWN")
        self.assertEqual(self.posts,1)
        self.assertNotIn(CODE,str(await self.get(path+oid,client=client)))
        delivered=await self.post(action,path=path+"reconcile",client=client)
        self.assertEqual((delivered["status"],delivered["actual_minor"],delivered["can_reveal"]),("SUCCESS",8000,True))
        self.assertEqual(self.scope(A).procurement_balance()["spent_minor"],8000)
        self.assertNotIn(CODE,str(await self.get(path[:-1],client=client)))
        await self.post(action,path=path+"reveal",actor=B,status=400,client=client)
        shown=await self.post(action,path=path+"reveal",client=client)
        self.assertEqual(shown,{"order_id":oid,"code":CODE})
        self.assertEqual(await self.post(action,path=path+"reveal",client=client),shown)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_live_manual_intents").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_artifact_dispositions").fetchone()[0],1)
        self.assertEqual(self.posts,1)

    async def test_tampered_quote_and_cache_restart_never_prepare(self):
        quote=await self.post()
        body=self.body|dict(preview_id=quote["preview_id"],expected_total_minor=quote["total_minor"],confirm=True)
        path="/api/procurement/yupay/orders/prepare"
        for bad in (body|{"expected_total_minor":1},body|{"confirm":False},
                    body|{"preview_id":"0"*32},body|{"request_key":"another-random-key"}):
            await self.post(bad,path=path,status=400)
        await self.post(body,path=path,status=400,client=await self.client())
        await self.post(body,path=path,status=403,actor=B)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_live_manual_intents").fetchone()[0],0)
        self.assertEqual(self.posts,0)

    async def test_lost_post_ack_reopen_and_recover_without_second_purchase(self):
        client=await self.client(yupay_live_purchase=True)
        _,intent=await self.prepare(client)
        body=dict(order_id=intent["order_id"],fingerprint=intent["fingerprint"],confirm=True)
        path="/api/procurement/yupay/orders/"
        await self.post(body|dict(provider_authority_ref="fixture-provider",distribution_authority_ref="fixture-resale"),
            actor=OWNER,path="/api/admin/procurement/yupay/orders/review",client=client)
        self.lose_ack=True
        first=await self.post(body,path=path+"submit",client=client)
        self.assertEqual(first["status"],"UNKNOWN")
        restarted=await self.client(yupay_live_purchase=True)
        self.assertEqual((await self.get(path+body["order_id"],client=restarted))["status"],"UNKNOWN")
        self.assertEqual((await self.post(body,path=path+"submit",client=restarted))["status"],"UNKNOWN")
        self.scope(A).delete_plugin_connection("yupay_reseller")
        result=await self.post(body,path=path+"reconcile",client=restarted)
        self.assertEqual((result["status"],result["actual_minor"]),("SUCCESS",8000))
        self.assertEqual(self.posts,1)

    async def test_intent_creation_is_bounded_but_exact_replay_still_works(self):
        path="/api/procurement/yupay/orders/prepare"
        with patch("modules.yupay_manual_purchase.MAX_CONSENTED_INTENTS_PER_DAY",1):
            payload,intent=await self.prepare()
            self.assertEqual(await self.post(payload,path=path),intent)
            self.body["request_key"]="second-preview-synthetic"
            q=await self.post()
            await self.post(self.body|dict(preview_id=q["preview_id"],expected_total_minor=q["total_minor"],confirm=True),
                            path=path,status=429)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_live_manual_intents").fetchone()[0],1)
        self.assertEqual(self.posts,0)

    async def test_unsubmitted_intent_revoked_on_seller_supplier_disconnect_or_rotation(self):
        client=await self.client(yupay_live_purchase=True)
        path="/api/procurement/yupay/orders/"
        for mode in ("rotate","disconnect"):
            self.body["request_key"]="revocation-preview-"+mode
            _,intent=await self.prepare(client)
            body=dict(order_id=intent["order_id"],fingerprint=intent["fingerprint"],confirm=True)
            await self.post(body|dict(provider_authority_ref="fixture-provider",distribution_authority_ref="fixture-resale"),
                actor=OWNER,path="/api/admin/procurement/yupay/orders/review",client=client)
            self.assertTrue((await self.get(path+body["order_id"],client=client))["can_submit"])
            if mode=="rotate":
                self.scope(A).save_plugin_connection("yupay_reseller",self.secrets.put(self.scope(A).user_id,"ypk_rotated"))
            else:
                self.scope(A).delete_plugin_connection("yupay_reseller")
            state=await self.get(path+body["order_id"],client=client)
            self.assertEqual(state["status"],"EXPIRED")
            self.assertFalse(state["can_submit"])
            await self.post(body,path=path+"submit",status=400,client=client)
            self.assertEqual(self.posts,0)
            self.assertEqual(self.scope(A).procurement_balance()["reserved_minor"],0)
            self.scope(A).save_plugin_connection("yupay_reseller",self.seller_ref)
            self.save_cache(self.cache)
