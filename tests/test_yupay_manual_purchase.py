"""Normal database/permission/secret store and documented HTTP shapes, mock transport only."""
from dataclasses import replace
import httpx
import json
from tests.test_bot_service import ServiceBase
from tests.base import A, B, OWNER
from database.models import Plan
from database.procurement_credit import record_manual_credit
from modules.yupay_manual_purchase import Checkout, ManualPurchase
from plugins.yupay_merchant_transport import YuPayMerchantTransport
from tests.test_yupay_live_contract import ORDER, CREATE, READ, CODE
from tests.test_yupay_merchant_transport import PROFILE

class TestManual(ServiceBase):
    config_overrides={"manual_procurement_credit":True,"yupay_live_purchase":True}
    def setUp(self):
        super().setUp()
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        cid=self.connect_test_account(A,'seller-shop')
        ref=self.secrets.put(self.scope(OWNER).user_id,'ypk_fixture_owner_key')
        self.scope(OWNER).save_plugin_connection('yupay_reseller',ref)
        record_manual_credit(self.perms,OWNER,dict(seller_telegram_id=A,amount_minor=15000,currency='RUB',payment_id='TEST-A',attestation='external_payment_received_and_checked'))
        self.i=Checkout(ORDER,self.scope(A).user_id,'seller-shop',cid,'operator-1','roblox','us','50 Robux',8000,int(self.now.timestamp())+300)
        self.calls=[];self.failure=False;self.decline=False;self.refund=False
        self.transport=lambda key:YuPayMerchantTransport(key,transport=httpx.MockTransport(self.handle))
        self.service=ManualPurchase(self.perms,self.secrets,transport_factory=self.transport)
    def handle(self,r):
        self.assertEqual(r.url.host,'api.yupay.uz')
        self.assertEqual(r.headers['Authorization'],'Bearer ypk_fixture_owner_key')
        self.calls.append((r.method,r.url.path))
        if r.url.path.endswith('/me'):return httpx.Response(200,json=PROFILE)
        if r.url.path.endswith('/vouchers/roblox'):return httpx.Response(200,json={'brand':{'slug':'roblox','region':'us'},'skus':[{'sku_id':ORDER.sku,'name':'50 Robux','price_usd':'0.80','in_stock':True,'fields':None}]})
        if r.method=='POST':
            balance=self.scope(A).procurement_balance()
            self.assertEqual(balance['reserved_minor'],8000)
            self.assertEqual(json.loads(r.content),ORDER.body())
            if self.failure:raise httpx.ReadTimeout('simulated timeout')
            if self.decline:return httpx.Response(422,json={"type":"problem","title":"changed","status":422,"code":"price_changed","current_price":"0.81"})
            return httpx.Response(201,json=CREATE)
        if self.refund:return httpx.Response(200,json=READ|dict(status="failed",failure_reason="fulfillment_failed_refunded",refunded_usd="0.77",delivery=None,delivered_at=None))
        return httpx.Response(200,json=READ)
    def review(self):return self.service.review(OWNER,self.i,provider_authorized=True,distribution_authorized=True)
    def test_actual_shape_manual_order_single_charge_replay_and_secure_code(self):
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.i,consent_digest=consent),'UNKNOWN')
        self.assertEqual(self.service.submit(A,self.i,consent_digest=consent),'UNKNOWN')
        self.assertEqual(sum(m=='POST' for m,p in self.calls),1)
        self.service=ManualPurchase(self.perms,self.secrets,transport_factory=self.transport)
        self.assertEqual(self.service.reconcile(A,self.i),'SUCCESS')
        self.assertEqual(self.service.retrieve_code(A,self.i),CODE)
        balance=self.scope(A).procurement_balance();self.assertEqual((balance['available_minor'],balance['spent_minor'],balance['reserved_minor']),(7000,8000,0))
        with self.assertRaises(ValueError):self.service.retrieve_code(B,self.i)
        with self.db.tx(write=False) as c:
            row=c.execute('SELECT * FROM yupay_live_manual_orders').fetchone();self.assertNotIn(CODE,str(tuple(row)))
    def test_lost_response_does_not_send_again_or_release_hold(self):
        consent=self.review();self.failure=True
        self.assertEqual(self.service.submit(A,self.i,consent_digest=consent),'UNKNOWN')
        self.assertEqual(self.service.reconcile(A,self.i),'UNKNOWN')
        self.assertEqual(self.service.submit(A,self.i,consent_digest=consent),'UNKNOWN')
        self.assertEqual(sum(m=='POST' for m,p in self.calls),1)
        self.assertEqual(self.scope(A).procurement_balance()['reserved_minor'],8000)
    def test_default_off_and_no_review_no_post(self):
        with self.assertRaises(ValueError):self.service.submit(A,self.i,consent_digest='bad')
        self.assertEqual(self.service.submit(A,self.i,consent_digest=self.i.purchase().fingerprint),'NOT_STARTED')
        self.assertFalse(any(m=='POST' for m,p in self.calls))
        consent=self.review();self.service.perms.config=replace(self.config,yupay_live_purchase=False)
        with self.assertRaises(ValueError):self.service.submit(A,self.i,consent_digest=consent)
        self.assertFalse(any(m=='POST' for m,p in self.calls))

    def test_definite_refusal_returns_reserved_money(self):
        self.decline=True
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.i,consent_digest=consent),'DECLINED')
        view=self.scope(A).procurement_balance()
        self.assertEqual((view['available_minor'],view['reserved_minor'],view['spent_minor']),(15000,0,0))
        self.assertEqual(self.service.submit(A,self.i,consent_digest=consent),'DECLINED')
        self.assertEqual(sum(m=='POST' for m,p in self.calls),1)

    def test_full_refund_after_pending_releases_once(self):
        consent=self.review();self.refund=True
        self.assertEqual(self.service.submit(A,self.i,consent_digest=consent),'UNKNOWN')
        self.assertEqual(self.service.reconcile(A,self.i),'REFUNDED')
        self.assertEqual(self.service.reconcile(A,self.i),'REFUNDED')
        view=self.scope(A).procurement_balance()
        self.assertEqual((view['available_minor'],view['reserved_minor'],view['spent_minor']),(15000,0,0))
