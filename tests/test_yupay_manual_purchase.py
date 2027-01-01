"""Normal database/permission/secret store and documented HTTP shapes, mock transport only."""
from dataclasses import replace
from datetime import timedelta
import httpx
import json
from tests.test_bot_service import ServiceBase
from tests.base import A, B, OWNER
from database.models import Plan
from database.procurement_credit import record_manual_credit
from modules.yupay_manual_purchase import Checkout, ManualPurchase, VoucherSelection
from modules.yupay_operator_funding import OperatorFunding, FundingAttestation
from modules.procurement_quote import PriceEvidence, FXEvidence, Charges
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
        self.stock=None; self.charge="0.80"; self.offer_price="0.80"; self.deposit=PROFILE["balance_usd"]; self.accepted_before_timeout=False; self.revoke_on_profile=False; self.rotate_on_profile=False
        self.transport=lambda key:YuPayMerchantTransport(key,transport=httpx.MockTransport(self.handle))
        self.service=ManualPurchase(self.perms,self.secrets,transport_factory=self.transport)
        now=int(self.now.timestamp())
        self.price=PriceEvidence("yupay_reseller",ORDER.sku,"0.80","USD","provider_quote",now-1,now+300,True,True,"fixture-price")
        self.funding=OperatorFunding(self.perms,self.secrets,transport_factory=self.transport)
        policy=self.funding.attest(OWNER,FundingAttestation("SYNTHETIC-FUNDING","10.00",100000,0,0,0,0,
                                  now+300,"external_funding_received_and_checked_full_deposit"))
        self.fx,self.charges=self.funding.quote_inputs(self.funding.current())
        self.i=replace(self.i,funding_policy_id=policy["policy_id"])
        self.calls.clear()
        self.prepared=self.service.prepare(A,self.i,request_key="synthetic-request-1",price=self.price,fx=self.fx,charges=self.charges)
        self.oid=self.prepared["order_id"]
        self.assertNotEqual(self.oid,ORDER.operation)
        self.assertEqual(self.calls,[])
    def handle(self,r):
        self.assertEqual(r.url.host,'api.yupay.uz')
        self.assertEqual(r.headers['Authorization'],'Bearer ypk_fixture_owner_key')
        self.calls.append((r.method,r.url.path))
        if r.url.path.endswith('/me'):
            if self.rotate_on_profile:
                self.scope(OWNER).save_plugin_connection("yupay_reseller",
                    self.secrets.put(self.scope(OWNER).user_id,"ypk_fixture_owner_key"))
            if self.revoke_on_profile:
                self.service.perms.config=replace(self.config,disabled_features=frozenset({'plugins'}))
            return httpx.Response(200,json=PROFILE|{"balance_usd":self.deposit})
        if r.url.path.endswith('/vouchers/roblox'):return httpx.Response(200,json={'brand':{'slug':'roblox','region':'us'},'skus':[{'sku_id':ORDER.sku,'name':'50 Robux','price_usd':self.offer_price,'in_stock':True,'stock':self.stock,'fields':None}]})
        stamp=self.now.isoformat(); delivered=(self.now+timedelta(seconds=1)).isoformat()
        if r.method=='POST':
            balance=self.scope(A).procurement_balance()
            self.assertEqual(balance['reserved_minor'],8000)
            self.assertEqual(json.loads(r.content),replace(ORDER, operation=self.oid).body())
            if self.failure:raise httpx.ReadTimeout('simulated timeout')
            if self.decline:return httpx.Response(422,json={"type":"problem","title":"changed","status":422,"code":"price_changed","current_price":"0.81"})
            return httpx.Response(201,json=CREATE|dict(order_id=self.oid,price_usd=self.charge,created_at=stamp))
        if self.failure and not self.accepted_before_timeout:return httpx.Response(404,json={})
        if self.refund:return httpx.Response(200,json=READ|dict(order_id=self.oid,price_usd=self.charge,created_at=stamp,paid_at=stamp,status="failed",failure_reason="fulfillment_failed_refunded",refunded_usd=self.charge,delivery=None,delivered_at=None))
        return httpx.Response(200,json=READ|dict(order_id=self.oid,price_usd=self.charge,created_at=stamp,paid_at=stamp,delivered_at=delivered,delivery=READ["delivery"]|{"delivered_at":delivered}))
    def review(self):return self.service.review(OWNER,self.oid,provider_authorized=True,distribution_authorized=True,provider_authority_ref="fixture-merchant-permission",distribution_authority_ref="fixture-distribution-permission")
    def test_actual_shape_manual_order_single_charge_replay_and_secure_code(self):
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),'UNKNOWN')
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),'UNKNOWN')
        self.assertEqual(sum(m=='POST' for m,p in self.calls),1)
        self.service=ManualPurchase(self.perms,self.secrets,transport_factory=self.transport)
        self.assertEqual(self.service.reconcile(A,self.oid),'SUCCESS')
        self.assertEqual(self.service.retrieve_code(A,self.oid),CODE)
        balance=self.scope(A).procurement_balance();self.assertEqual((balance['available_minor'],balance['spent_minor'],balance['reserved_minor']),(7000,8000,0))
        with self.assertRaises(ValueError):self.service.retrieve_code(B,self.oid)
        with self.db.tx(write=False) as c:
            row=c.execute('SELECT * FROM yupay_live_manual_orders').fetchone();self.assertNotIn(CODE,str(tuple(row)))
    def test_lost_response_does_not_send_again_or_release_hold(self):
        consent=self.review();self.failure=True
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),'UNKNOWN')
        self.assertEqual(self.service.reconcile(A,self.oid),'UNKNOWN')
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),'UNKNOWN')
        self.assertEqual(sum(m=='POST' for m,p in self.calls),1)
        self.assertEqual(self.scope(A).procurement_balance()['reserved_minor'],8000)
    def test_default_off_and_no_review_no_post(self):
        with self.assertRaises(ValueError):self.service.submit(A,self.oid,consent_digest='bad')
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=self.prepared["fingerprint"]),'NOT_STARTED')
        self.assertEqual(self.calls,[])
        consent=self.review();self.service.perms.config=replace(self.config,yupay_live_purchase=False)
        with self.assertRaises(ValueError):self.service.submit(A,self.oid,consent_digest=consent)
        self.assertFalse(any(m=='POST' for m,p in self.calls))

    def test_definite_refusal_returns_reserved_money(self):
        self.decline=True
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),'DECLINED')
        view=self.scope(A).procurement_balance()
        self.assertEqual((view['available_minor'],view['reserved_minor'],view['spent_minor']),(15000,0,0))
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),'DECLINED')
        self.assertEqual(sum(m=='POST' for m,p in self.calls),1)

    def test_full_refund_after_pending_releases_once(self):
        consent=self.review();self.refund=True
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),'UNKNOWN')
        self.assertEqual(self.service.reconcile(A,self.oid),'REFUNDED')
        self.assertEqual(self.service.reconcile(A,self.oid),'REFUNDED')
        view=self.scope(A).procurement_balance()
        self.assertEqual((view['available_minor'],view['reserved_minor'],view['spent_minor']),(15000,0,0))


    def test_persisted_intent_is_exact_and_cross_tenant_denied_before_io(self):
        with self.assertRaises(ValueError):
            self.service.submit(B,self.oid,consent_digest=self.prepared["fingerprint"])
        with self.assertRaises(ValueError):
            self.service.review(OWNER,ORDER.operation,provider_authorized=True,distribution_authorized=True,provider_authority_ref="fixture-merchant-permission",distribution_authority_ref="fixture-distribution-permission")
        self.assertEqual(self.calls,[])
        with self.db.tx(write=False) as c:
            row=c.execute("SELECT * FROM yupay_live_manual_intents WHERE order_id=?",(self.oid,)).fetchone()
            self.assertNotIn("50 Robux",str(tuple(row)))
            self.assertNotIn("ypk_fixture_owner_key",str(tuple(row)))
            self.assertIn("50 Robux",self.secrets.get(row["payload_ref"],self.scope(A).user_id))
        # New service needs only the generated ID, not the caller's original terms.
        self.service=ManualPurchase(self.perms,self.secrets,transport_factory=self.transport)
        consent=self.review()
        self.assertEqual(consent,self.prepared["fingerprint"])
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"UNKNOWN")
        self.assertEqual(self.service.reconcile(A,self.oid),"SUCCESS")

    def test_zero_stock_and_key_revision_block_before_charge(self):
        self.stock=0
        with self.assertRaises(ValueError):
            self.review()
        self.assertFalse(any(m=="POST" for m,p in self.calls))
        self.stock=1
        consent=self.review()
        self.calls.clear()
        new_ref=self.secrets.put(self.scope(OWNER).user_id,"ypk_new_synthetic")
        self.scope(OWNER).save_plugin_connection("yupay_reseller",new_ref)
        with self.assertRaises(ValueError):
            self.service.submit(A,self.oid,consent_digest=consent)
        self.assertEqual(self.calls,[])
        self.assertEqual(self.scope(A).procurement_balance()["reserved_minor"],0)

    def test_lower_actual_charge_captures_exact_and_returns_unused_reserve(self):
        self.charge="0.77"
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"UNKNOWN")
        self.assertEqual(self.service.reconcile(A,self.oid),"SUCCESS")
        balance=self.scope(A).procurement_balance()
        self.assertEqual((balance["available_minor"],balance["reserved_minor"],balance["spent_minor"]),(7300,0,7700))
        self.assertEqual(self.service.retrieve_code(A,self.oid),CODE)

    def test_lost_post_ack_reconciles_exact_order_by_get_after_restart(self):
        self.failure=True;self.accepted_before_timeout=True
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"UNKNOWN")
        self.service=ManualPurchase(self.perms,self.secrets,transport_factory=self.transport)
        self.assertEqual(self.service.reconcile(A,self.oid),"SUCCESS")
        self.assertEqual(self.service.retrieve_code(A,self.oid),CODE)
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"SUCCESS")
        self.assertEqual(sum(m=="POST" for m,p in self.calls),1)
        self.assertEqual(self.scope(A).procurement_balance()["spent_minor"],8000)

    def test_permission_revoked_during_provider_preflight_never_claims_or_posts(self):
        from core.permissions import AccessDenied
        consent=self.review()
        self.revoke_on_profile=True
        with self.assertRaises(AccessDenied):
            self.service.submit(A,self.oid,consent_digest=consent)
        self.assertFalse(any(m=="POST" for m,p in self.calls))
        self.assertEqual(self.scope(A).procurement_balance()["reserved_minor"],0)

    def test_manual_quote_permission_revoked_after_profile_prevents_brand_read(self):
        from core.permissions import AccessDenied
        selection=VoucherSelection(self.i.connection_id,self.i.account_id,self.i.brand,self.i.region,self.i.denomination,ORDER.sku)
        self.revoke_on_profile=True
        with self.assertRaises(AccessDenied):
            self.service.quote_from_operator(A,selection)
        self.assertEqual(self.calls,[("GET","/merchant/v2/me")])
        self.assertEqual(self.scope(A).procurement_balance()["reserved_minor"],0)

    def test_manual_review_key_rotated_during_profile_prevents_brand_read(self):
        self.rotate_on_profile=True
        with self.assertRaisesRegex(ValueError,"operator_changed"):
            self.review()
        self.assertEqual(self.calls,[("GET","/merchant/v2/me")])
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_live_manual_reviews").fetchone()[0],0)

    def test_manual_scope_revoked_after_durable_hold_is_definite_no_post(self):
        from unittest.mock import patch
        from database.procurement_settlement import PurchaseLedger
        consent=self.review()
        original=PurchaseLedger.reserve
        def reserve_then_disable(ledger,*args,**kwargs):
            result=original(ledger,*args,**kwargs)
            if result[1]:
                self.service.perms.config=replace(self.config,yupay_live_purchase=False)
            return result
        with patch.object(PurchaseLedger,"reserve",reserve_then_disable):
            self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"DECLINED")
        self.assertFalse(any(m=="POST" for m,p in self.calls))
        balance=self.scope(A).procurement_balance()
        self.assertEqual((balance["available_minor"],balance["reserved_minor"],balance["spent_minor"]),(15000,0,0))
        self.service.perms.config=self.config
        before=list(self.calls)
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"DECLINED")
        self.assertEqual(self.calls,before)

    def test_configured_owner_changed_after_durable_hold_is_definite_no_post(self):
        from unittest.mock import patch
        from database.procurement_settlement import PurchaseLedger
        consent=self.review()
        original=PurchaseLedger.reserve
        def reserve_then_replace_owner(ledger,*args,**kwargs):
            result=original(ledger,*args,**kwargs)
            if result[1]:
                self.service.perms.config=replace(self.config,owner_telegram_id=B)
            return result
        with patch.object(PurchaseLedger,"reserve",reserve_then_replace_owner):
            self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"DECLINED")
        self.assertFalse(any(m=="POST" for m,p in self.calls))
        balance=self.scope(A).procurement_balance()
        self.assertEqual((balance["available_minor"],balance["reserved_minor"],balance["spent_minor"]),(15000,0,0))
        self.service.perms.config=self.config
        before=list(self.calls)
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"DECLINED")
        self.assertEqual(self.calls,before)

    def test_configured_owner_changed_in_final_hold_read_is_definite_no_post(self):
        from unittest.mock import patch
        consent=self.review()
        original=self.db._connect
        replaced=False
        def connect():
            conn=original()
            def trace(sql):
                nonlocal replaced
                if "SELECT 1 FROM yupay_live_manual_orders" in sql and "state='unknown'" in sql:
                    replaced=True
                    self.service.perms.config=replace(self.config,owner_telegram_id=B)
            conn.set_trace_callback(trace)
            return conn
        with patch.object(self.db,"_connect",connect):
            self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"DECLINED")
        self.assertTrue(replaced)
        self.assertFalse(any(m=="POST" for m,p in self.calls))
        self.service.perms.config=self.config
        balance=self.scope(A).procurement_balance()
        self.assertEqual((balance["available_minor"],balance["reserved_minor"],balance["spent_minor"]),(15000,0,0))
        before=list(self.calls)
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"DECLINED")
        self.assertEqual(self.calls,before)

    def test_configured_owner_changed_during_intent_encryption_cannot_commit(self):
        from unittest.mock import patch
        original=self.secrets.put
        def put_then_replace_owner(*args,**kwargs):
            ref=original(*args,**kwargs)
            self.service.perms.config=replace(self.config,owner_telegram_id=B)
            return ref
        with patch.object(self.secrets,"put",put_then_replace_owner):
            with self.assertRaisesRegex(ValueError,"owner_changed"):
                self.service.prepare(A,self.i,request_key="new-configured-owner-1",price=self.price,fx=self.fx,charges=self.charges)
        self.assertEqual(self.calls,[])
        self.service.perms.config=self.config
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_live_manual_intents").fetchone()[0],1)

    def test_manual_reconciliation_does_not_read_order_after_key_rotation_during_profile(self):
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"UNKNOWN")
        self.calls.clear()
        self.rotate_on_profile=True
        self.assertEqual(self.service.reconcile(A,self.oid),"UNKNOWN")
        self.assertEqual(self.calls,[("GET","/merchant/v2/me")])
        self.assertEqual(self.scope(A).procurement_balance()["reserved_minor"],8000)
        self.rotate_on_profile=False
        self.assertEqual(self.service.reconcile(A,self.oid),"SUCCESS")
        self.assertEqual(self.scope(A).procurement_balance()["spent_minor"],8000)

    def test_unverified_quote_or_mismatched_rub_total_rejected_before_io(self):
        for proposal,price,fx,charges in (
            (replace(self.i,total_minor=1),self.price,self.fx,self.charges),
            (self.i,replace(self.price,source="reference"),self.fx,self.charges),
            (self.i,self.price,replace(self.fx,source="manual_estimate"),self.charges),
            (self.i,self.price,self.fx,replace(self.charges,funding_minor=100)),
        ):
            with self.assertRaises(ValueError):
                self.service.prepare(A,proposal,request_key="synthetic-invalid",price=price,fx=fx,charges=charges)
        self.assertEqual(self.calls,[])

    def test_same_request_key_is_immutable_and_atomic_across_restart(self):
        from concurrent.futures import ThreadPoolExecutor
        key="synthetic-race-request"
        def prepare(_):
            service=ManualPurchase(self.perms,self.secrets,transport_factory=self.transport)
            return service.prepare(A,self.i,request_key=key,price=self.price,fx=self.fx,charges=self.charges)
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies=list(pool.map(prepare,range(4)))
        self.assertEqual(len({r["order_id"] for r in replies}),1)
        self.assertEqual(replies[0],replies[-1])
        self.assertNotEqual(replies[0]["order_id"],self.oid)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_live_manual_intents WHERE request_key=?",(key,)).fetchone()[0],1)
        with self.assertRaisesRegex(ValueError,"intent_request_conflict"):
            self.service.prepare(A,replace(self.i,total_minor=9000),request_key=key,price=self.price,fx=self.fx,charges=self.charges)
        with self.assertRaises(ValueError):
            self.service.prepare(B,self.i,request_key=key,price=self.price,fx=self.fx,charges=self.charges)
        self.now+=timedelta(minutes=6)
        self.scope(A).set_connection_status(self.i.connection_id,"auth_failed")
        self.assertEqual(prepare(0),replies[0])
        self.assertEqual(self.calls,[])

    def test_prepare_from_exact_operator_offer_uses_pinned_policy_and_replays_without_io(self):
        selection=VoucherSelection(self.i.connection_id,self.i.account_id,self.i.brand,self.i.region,self.i.denomination,ORDER.sku)
        response=self.service.prepare_from_operator(A,selection,request_key="operator-selection-1")
        self.assertEqual(response["total_minor"],8000)
        self.assertNotEqual(response["order_id"],self.oid)
        self.assertTrue(self.calls and all(m=="GET" for m,p in self.calls))
        self.calls.clear()
        self.assertEqual(self.service.prepare_from_operator(A,selection,request_key="operator-selection-1"),response)
        self.assertEqual(self.calls,[])
        with self.assertRaises(ValueError):
            self.service.prepare_from_operator(A,replace(selection,denomination="different"),request_key="operator-selection-1")
        self.assertEqual(self.calls,[])

    def test_rights_attestation_is_exact_and_replay_cannot_change_evidence(self):
        with self.assertRaises(ValueError):
            self.service.review(OWNER,self.oid,provider_authorized=True,distribution_authorized=True,
                                provider_authority_ref="",distribution_authority_ref="fixture-distribution")
        self.assertEqual(self.calls,[])
        consent=self.review()
        self.calls.clear()
        self.assertEqual(self.review(),consent)
        with self.assertRaisesRegex(ValueError,"review_evidence_changed"):
            self.service.review(OWNER,self.oid,provider_authorized=True,distribution_authorized=True,
                                provider_authority_ref="different-reference",distribution_authority_ref="fixture-distribution-permission")
        self.assertEqual(self.calls,[])

    def test_unexplained_deposit_and_unresolved_order_block_new_checkout(self):
        selection=VoucherSelection(self.i.connection_id,self.i.account_id,self.i.brand,self.i.region,self.i.denomination,ORDER.sku)
        self.deposit="9.00"
        with self.assertRaisesRegex(ValueError,"deposit_provenance"):
            self.service.prepare_from_operator(A,selection,request_key="unexplained-deposit")
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"NOT_STARTED")
        self.assertFalse(any(m=="POST" for m,p in self.calls))
        self.deposit=PROFILE["balance_usd"]
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"UNKNOWN")
        with self.assertRaisesRegex(ValueError,"merchant_order_unresolved"):
            self.service.prepare_from_operator(A,selection,request_key="unresolved-deposit")
        with self.assertRaisesRegex(ValueError,"merchant_order_unresolved"):
            self.funding.attest(OWNER,FundingAttestation("OTHER-RECEIPT","10.00",100000,0,0,0,0,
                int(self.now.timestamp())+300,"external_funding_received_and_checked_full_deposit"))
        self.assertEqual(self.service.reconcile(A,self.oid),"SUCCESS")
        from decimal import Decimal
        self.deposit=format(Decimal(PROFILE["balance_usd"])-Decimal("0.80"),"f")
        result=self.service.prepare_from_operator(A,selection,request_key="reconciled-deposit")
        self.assertEqual(result["total_minor"],8000)
        self.deposit=PROFILE["balance_usd"]
        with self.assertRaisesRegex(ValueError,"deposit_provenance"):
            self.service.prepare_from_operator(A,selection,request_key="replenished-deposit")

    def test_exact_catalogue_guard_before_and_after_io_and_under_intent_write(self):
        selection=VoucherSelection(self.i.connection_id,self.i.account_id,self.i.brand,self.i.region,self.i.denomination,
                                   ORDER.sku,"a"*64)
        with self.assertRaisesRegex(ValueError,"catalogue_guard"):
            self.service.prepare_from_operator(A,selection,request_key="no-cache-guard-1")
        def after_read():
            if any(path.endswith("/vouchers/roblox") for _,path in self.calls):
                raise ValueError("snapshot_changed")
        with self.assertRaisesRegex(ValueError,"snapshot_changed"):
            self.service.prepare_from_operator(A,selection,request_key="changed-cache-guard",selection_guard=after_read)
        # Assert the consent guard inside the write, not a fixed number
        # of preflight checks: additional scope checks must not weaken it.
        from unittest.mock import patch
        payload_written=False
        original_put=self.secrets.put
        def record_payload(*args,**kwargs):
            nonlocal payload_written
            result=original_put(*args,**kwargs)
            payload_written=True
            return result
        def inside_tx():
            if payload_written:
                raise ValueError("snapshot_changed")
        with patch.object(self.secrets,"put",side_effect=record_payload),self.assertRaisesRegex(ValueError,"snapshot_changed"):
            self.service.prepare_from_operator(A,selection,request_key="changed-cache-guard",selection_guard=inside_tx)
        self.assertTrue(payload_written)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_live_manual_intents").fetchone()[0],1)
        self.assertFalse(any(m=="POST" for m,_ in self.calls))
        result=self.service.prepare_from_operator(A,selection,request_key="changed-cache-guard",selection_guard=lambda:None)
        self.calls.clear()
        self.assertEqual(self.service.prepare_from_operator(A,selection,request_key="changed-cache-guard",selection_guard=lambda:None),result)
        self.assertEqual(self.calls,[])
        with self.assertRaisesRegex(ValueError,"intent_request_conflict"):
            self.service.prepare_from_operator(A,replace(selection,catalogue_revision="b"*64),
                request_key="changed-cache-guard",selection_guard=lambda:None)

    def test_acknowledged_exact_preview_cannot_silently_change_terms(self):
        from modules.yupay_checkout_preview import PreviewCache
        now=int(self.now.timestamp())
        selection=VoucherSelection(self.i.connection_id,self.i.account_id,self.i.brand,self.i.region,self.i.denomination,
                                   ORDER.sku,"a"*64,now+300)
        guard=lambda:None
        quote,_,_,_,cost=self.service.quote_from_operator(A,selection,selection_guard=guard)
        cache=PreviewCache()
        view=dict(preview_id="b"*32,sku_id=ORDER.sku,provider_price_usd=quote.request.cap,
                  base_minor=cost.base_minor,fee_minor=cost.fee_minor,markup_minor=cost.markup_minor,
                  total_minor=cost.total_minor,expires_at=quote.expires_at,currency="RUB",can_submit=False)
        cache.put((quote.user_id,"preview-request-key"),selection.catalogue_revision,view,quote.funding_policy_id,now)
        args=dict(user_id=quote.user_id,preview_request_key="preview-request-key",revision=selection.catalogue_revision,
                  preview_id=view["preview_id"],expected_total_minor=view["total_minor"],confirm=True,now=now)
        for change in ({"confirm":False},{"expected_total_minor":1},{"expected_total_minor":True},
                       {"user_id":self.scope(B).user_id},{"preview_id":"c"*32},{"now":quote.expires_at}):
            with self.assertRaises(ValueError):
                cache.acknowledge(**(args|change))
        consent=cache.acknowledge(**args)
        self.offer_price="0.81"
        with self.assertRaisesRegex(ValueError,"preview_quote_changed"):
            self.service.prepare_from_consented_preview(A,selection,request_key="consented-request-key",
                                                         consent=consent,selection_guard=guard)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_live_manual_intents").fetchone()[0],1)
        self.offer_price="0.80"
        result=self.service.prepare_from_consented_preview(A,selection,request_key="consented-request-key",
                                                           consent=consent,selection_guard=guard)
        checkout,_=self.service._load(A,result["order_id"])
        self.assertEqual((checkout.preview_id,checkout.preview_consent_digest,checkout.total_minor),
                         (consent.preview_id,consent.fingerprint(),8000))
        self.assertFalse(any(m=="POST" for m,_ in self.calls))
        self.assertEqual(self.scope(A).procurement_balance()["reserved_minor"],0)
        self.calls.clear()
        self.assertEqual(self.service.prepare_from_consented_preview(A,selection,request_key="consented-request-key",
            consent=consent,selection_guard=guard),result)
        self.assertEqual(self.calls,[])
        with self.assertRaisesRegex(ValueError,"intent_request_conflict"):
            self.service.prepare_from_consented_preview(A,selection,request_key="consented-request-key",
                consent=replace(consent,preview_id="c"*32),selection_guard=guard)
        with self.assertRaises(ValueError):
            self.service.prepare_from_consented_preview(B,selection,request_key="consented-request-key",
                consent=consent,selection_guard=guard)

    def test_voucher_reveal_is_durable_exclusive_and_idempotent(self):
        import sqlite3
        from concurrent.futures import ThreadPoolExecutor
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"UNKNOWN")
        with self.assertRaisesRegex(ValueError,"not_delivered"):
            self.service.retrieve_code(A,self.oid)
        self.assertEqual(self.service.reconcile(A,self.oid),"SUCCESS")
        def read(_):
            return ManualPurchase(self.perms,self.secrets,transport_factory=self.transport).retrieve_code(A,self.oid)
        with ThreadPoolExecutor(max_workers=4) as workers:
            self.assertEqual(list(workers.map(read,range(4))),[CODE]*4)
        with self.db.tx(write=False) as c:
            row=c.execute("SELECT * FROM yupay_artifact_dispositions").fetchone()
            self.assertEqual((row["order_id"],row["user_id"],row["kind"]),(self.oid,self.scope(A).user_id,"manual_reveal"))
            self.assertNotIn(CODE,str(tuple(row)))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_artifact_dispositions").fetchone()[0],1)
        for sql in (
            "UPDATE yupay_artifact_dispositions SET kind='delivery_claim'",
            "DELETE FROM yupay_artifact_dispositions",
            "INSERT OR REPLACE INTO yupay_artifact_dispositions(order_id,user_id,fingerprint,artifact_digest,kind,target_digest) "
            "SELECT order_id,user_id,fingerprint,artifact_digest,'delivery_claim',target_digest FROM yupay_artifact_dispositions"):
            with self.assertRaises(sqlite3.IntegrityError),self.db.tx() as c:
                c.execute(sql)
        with self.assertRaises(ValueError):
            self.service.retrieve_code(B,self.oid)

    def test_other_disposition_and_invalid_artifact_never_reveal(self):
        from unittest.mock import patch
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"UNKNOWN")
        self.assertEqual(self.service.reconcile(A,self.oid),"SUCCESS")
        with self.db.tx(write=False) as c:
            row=c.execute("SELECT artifact_ref,artifact_digest,fingerprint,user_id FROM yupay_live_manual_orders "
                          "WHERE order_id=?",(self.oid,)).fetchone()
        original=self.secrets.get
        with patch.object(self.secrets,"get",side_effect=lambda ref,uid:
                          "SYNTHETIC-INVALID" if ref==row["artifact_ref"] else original(ref,uid)):
            with self.assertRaisesRegex(ValueError,"artifact_mismatch"):
                self.service.retrieve_code(A,self.oid)
        with self.db.tx(durable=True) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_artifact_dispositions").fetchone()[0],0)
            # Synthetic future disposition claim only: no provider/chat call.
            c.execute("INSERT INTO yupay_artifact_dispositions(order_id,user_id,fingerprint,artifact_digest,kind,target_digest) "
                      "VALUES(?,?,?,?,?,?)",(self.oid,row["user_id"],row["fingerprint"],row["artifact_digest"],"delivery_claim","a"*64))
        with self.assertRaisesRegex(ValueError,"artifact_already_assigned"):
            self.service.retrieve_code(A,self.oid)

    def test_refund_and_unverified_capture_cannot_claim_artifact(self):
        import sqlite3
        from database.procurement_settlement import PurchaseLedger, VerifiedProof, Outcome
        consent=self.review()
        self.assertEqual(self.service.submit(A,self.oid,consent_digest=consent),"UNKNOWN")
        with self.assertRaises(sqlite3.IntegrityError),self.db.tx(durable=True) as c:
            c.execute("INSERT INTO yupay_artifact_dispositions(order_id,user_id,fingerprint,artifact_digest,kind,target_digest) "
                      "VALUES(?,?,?,?,?,?)",(self.oid,self.scope(A).user_id,consent,"a"*64,"delivery_claim","b"*64))
        self.assertEqual(self.service.reconcile(A,self.oid),"SUCCESS")
        i,_=self.service._load(A,self.oid)
        p=i.purchase()
        ledger=PurchaseLedger(self.db,lambda c,ref:VerifiedProof(p,ref,Outcome.REFUNDED,8000))
        self.assertEqual(ledger.reconcile(p,"synthetic-refund").status,"REFUNDED")
        with self.assertRaisesRegex(ValueError,"not_delivered"):
            self.service.retrieve_code(A,self.oid)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_artifact_dispositions").fetchone()[0],0)
