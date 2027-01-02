"""Normal ledger and actual Merchant v2 HTTP adapter, synthetic responses only."""
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import httpx
import sqlite3

from tests.test_bot_service import ServiceBase
from tests.base import A,B,OWNER
from tests.test_miniapp_server import TOKEN,signed_init_data
from tests.test_yupay_live_contract import ORDER,READ,CODE
from tests.test_yupay_merchant_transport import PROFILE
from database.models import Plan
from database.procurement_budget import PaidRuleClaim
from database.procurement_credit import record_manual_credit
from modules.auto_procurement_plan import ProductIdentity, ApprovedRoute
from modules.auto_procurement_rules import AutoRuleStore, ListingProof, RouteProof, RuleTerms, seller_revision, operator_revision
from modules.procurement_quote import PriceEvidence
from modules.yupay_operator_funding import OperatorFunding,FundingAttestation
from modules.yupay_paid_voucher import PaidVoucherReceipts,PaidVoucherTerms
from modules.yupay_manual_purchase import ManualPurchase
from plugins.yupay_merchant_transport import YuPayMerchantTransport


class TestPaidVoucher(ServiceBase):
    config_overrides={"manual_procurement_credit":True,"yupay_live_purchase":False,"telegram_bot_token":TOKEN,"rate_limit_requests":100}

    def setUp(self):
        super().setUp()
        self.now=datetime.now(timezone.utc).replace(microsecond=0)
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        cid=self.connect_test_account(A,"seller-shop")
        uid=self.scope(A).user_id
        owner=self.scope(OWNER).user_id
        self.key_ref=self.secrets.put(owner,"ypk_fixture_owner_key")
        self.scope(OWNER).save_plugin_connection("yupay_reseller",self.key_ref)
        record_manual_credit(self.perms,OWNER,dict(seller_telegram_id=A,amount_minor=30000,currency="RUB",
                             payment_id="TEST-PAID",attestation="external_payment_received_and_checked"))
        self.calls=[];self.deposit="10.00";self.response={};self.http_status=200;self.operator="operator-1";self.rotate_on_profile=False
        self.transport=lambda key:YuPayMerchantTransport(key,transport=httpx.MockTransport(self.handle))
        self.service=PaidVoucherReceipts(self.perms,self.secrets,transport_factory=self.transport)
        self.funding=OperatorFunding(self.perms,self.secrets,transport_factory=self.transport)
        now=int(self.now.timestamp())
        policy=self.funding.attest(OWNER,FundingAttestation("TEST-FUNDING","10.00",100000,0,0,0,0,
                    now+300,"external_funding_received_and_checked_full_deposit"))
        product=ProductIdentity("Roblox","gift_card","50","Robux","US","Roblox","voucher_code","standard","US")
        conn=self.scope(A).get_connection(cid)
        proof=ListingProof(uid,cid,"seller-shop","card","a"*64,seller_revision(uid,cid,"seller-shop",conn.credentials_ref),
                           product,now,"authenticated_listing_detail",False)
        route=ApprovedRoute("yupay_reseller","operator-1",ORDER.sku,operator_revision(owner,"yupay_reseller","operator-1",self.key_ref),
                            "identity-evidence","provider-authority","distribution-authority")
        route_proof=RouteProof(route,product,owner,now,"verified_supplier_contract_and_distribution")
        rules=AutoRuleStore(self.perms)
        draft=rules.save_draft(A,proof,RuleTerms(10000,100,20000,3,3600,"STOP"),(route,),request_key="paid-rule-request-1")
        rules.acknowledge(A,draft["rule_id"],draft["revision"],proof,confirm=True)
        rules.review(OWNER,draft["rule_id"],draft["revision"],proof,(route_proof,),confirm=True,review_reference="test-review")
        self.proof=proof
        self.rule=rules.reviewed(A,draft["rule_id"],proof)
        self.claim=PaidRuleClaim(draft["rule_id"],draft["revision"],"b"*64)
        self.terms=PaidVoucherTerms("paid-fixture-1",uid,"seller-shop","paid-deal-1",8000,self.claim,"operator-1",policy["policy_id"],
                  PriceEvidence("yupay_reseller",ORDER.sku,"0.80","USD","provider_quote",now-1,now+300,True,True,"test-price"))
        self.calls.clear()

    def handle(self,request):
        self.assertEqual(request.url.host,"api.yupay.uz")
        self.calls.append((request.method,request.url.path))
        self.assertEqual(request.method,"GET")
        if request.url.path.endswith("/me"):
            if self.rotate_on_profile:
                self.scope(OWNER).save_plugin_connection("yupay_reseller",
                    self.secrets.put(self.scope(OWNER).user_id,"ypk_fixture_owner_key"))
            return httpx.Response(200,json=PROFILE|{"merchant_id":self.operator,"balance_usd":self.deposit})
        stamp=self.now.isoformat()
        delivered=(self.now+timedelta(seconds=1)).isoformat()
        result=READ|dict(order_id=self.terms.order_id,created_at=stamp,paid_at=stamp,delivered_at=delivered,
                         delivery=READ["delivery"]|{"delivered_at":delivered})
        return httpx.Response(self.http_status,json=result|self.response)

    def claim_hold(self,terms=None):
        terms=terms or self.terms
        p=terms.purchase()
        ledger=self.service._ledger(p)
        def register(c):
            self.assertEqual(c.execute("PRAGMA synchronous").fetchone()[0],2)
            self.service.register(c,terms,self.deposit)
        result=ledger.reserve(p,paid_rule=terms.claim,after_paid_hold=register)
        with self.db.tx(write=False) as c:
            claimed=c.execute("SELECT claimed_at FROM procurement_paid_claims WHERE purchase_id=?",(p.purchase_id,)).fetchone()[0]
        self.now=datetime.fromtimestamp(claimed,timezone.utc)
        return result

    def balance(self):
        v=self.scope(A).procurement_balance()
        return v["available_minor"],v["reserved_minor"],v["spent_minor"]

    def test_same_ledger_exact_paid_receipt_and_no_manual_reveal(self):
        self.assertTrue(self.claim_hold()[1])
        self.assertEqual(self.balance(),(22000,8000,0))
        self.assertFalse(self.claim_hold()[1])
        self.assertEqual(self.calls,[])
        with self.assertRaises(ValueError):
            self.service.reconcile(B,self.terms.order_id)
        self.assertEqual(self.calls,[])
        # Unknown paid order blocks the same merchant's ordinary manual path.
        with self.db.tx(write=False) as c:
            with self.assertRaisesRegex(ValueError,"merchant_order_unresolved"):
                OperatorFunding.verify_deposit(c,self.funding.current(),self.deposit)
        self.service=PaidVoucherReceipts(self.perms,self.secrets,transport_factory=self.transport)
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"SUCCESS")
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"SUCCESS")
        self.assertEqual(self.balance(),(22300,0,7700))
        self.assertEqual(len(self.calls),2)
        with self.assertRaises(ValueError):
            ManualPurchase(self.perms,self.secrets,transport_factory=self.transport).retrieve_code(A,self.terms.order_id)
        with self.db.tx(write=False) as c:
            row=c.execute("SELECT * FROM yupay_paid_voucher_orders").fetchone()
            self.assertNotIn(CODE,str(tuple(row)))
            self.assertEqual(self.secrets.get(row["artifact_ref"],self.terms.user_id),CODE)
            self.assertEqual(c.execute("SELECT count(*) FROM procurement_proofs").fetchone()[0],1)
            # Exact charge is accounted in merchant funding, not the reserved cap.
            OperatorFunding.verify_deposit(c,self.funding.current(),"9.23")
            with self.assertRaisesRegex(ValueError,"deposit_provenance"):
                OperatorFunding.verify_deposit(c,self.funding.current(),"10.00")

    def test_wrong_route_or_funding_rolls_back_whole_hold(self):
        for bad in (replace(self.terms,merchant_id="wrong"),
                    replace(self.terms,price=replace(self.terms.price,sku="01a042ce-7bf4-7880-83bc-d9688237c93c")),
                    replace(self.terms,amount_minor=9000)):
            with self.assertRaises(ValueError):
                self.claim_hold(bad)
        self.assertEqual(self.balance(),(30000,0,0))
        with self.db.tx(write=False) as c:
            for table in ("procurement_paid_claims","procurement_purchases","yupay_paid_voucher_orders","processed_events"):
                self.assertEqual(c.execute("SELECT count(*) FROM "+table).fetchone()[0],0)
        self.assertEqual(self.calls,[])

    def test_ambiguous_receipt_remains_held_and_refund_once(self):
        self.claim_hold()
        self.http_status=404
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"UNKNOWN")
        self.assertEqual(self.balance(),(22000,8000,0))
        self.http_status=200
        self.response={"order_id":"not-my-order"}
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"UNKNOWN")
        self.response={"status":"failed","delivery":None,"delivered_at":None,"failure_reason":"fulfillment_failed_refunded",
                       "refunded_usd":"0.10"}
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"UNKNOWN")
        self.response["refunded_usd"]="0.77"
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"REFUNDED")
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"REFUNDED")
        self.assertEqual(self.balance(),(30000,0,0))
        self.assertTrue(all(method=="GET" for method,_ in self.calls))

    def test_wrong_merchant_or_tampered_journal_does_not_debit(self):
        self.claim_hold()
        self.operator="another"
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"UNKNOWN")
        self.assertEqual(self.balance(),(22000,8000,0))
        with self.assertRaises(sqlite3.IntegrityError),self.db.tx() as c:
            c.execute("UPDATE yupay_paid_voucher_orders SET sku='forged'")
        self.assertEqual(len(self.calls),1)

    def test_paid_recovery_rotation_during_key_read_or_profile_keeps_hold(self):
        from unittest.mock import patch
        self.claim_hold()
        owner=self.scope(OWNER)
        original=self.secrets.get
        def rotate(ref,uid):
            value=original(ref,uid)
            if uid==owner.user_id:
                owner.save_plugin_connection("yupay_reseller",self.secrets.put(uid,"ypk_fixture_owner_key"))
            return value
        with patch.object(self.secrets,"get",side_effect=rotate):
            self.assertEqual(self.service.reconcile(A,self.terms.order_id),"UNKNOWN")
        self.assertEqual(self.calls,[])
        self.assertEqual(self.balance(),(22000,8000,0))
        self.rotate_on_profile=True
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"UNKNOWN")
        self.assertEqual(self.calls,[("GET","/merchant/v2/me")])
        self.assertEqual(self.balance(),(22000,8000,0))
        self.rotate_on_profile=False
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"SUCCESS")
        self.assertEqual(self.balance(),(22300,0,7700))

    def _delivery_fixture(self,*,settle=True):
        from unittest.mock import AsyncMock,Mock
        from modules.auto_procurement_plan import PaidObservation,_paid_sale
        from modules.yupay_paid_delivery import PaidVoucherDelivery
        from core.permissions import Feature
        rule=self.rule
        paid_at=self.now.isoformat()
        raw=dict(id=self.terms.deal_id,item_id=rule.item_id,buyer_id="buyer-a",chat_id="chat-a",seller_id=rule.account_id,
                 direction="OUT",status="PAID",quantity=None,paid_at=paid_at,item_price="150.00",transaction_fee="30.00",
                 currency="RUB",payment_transaction_id="transaction-a",transaction_operation="SELL",payment_verified=True)
        stored=dict(playerok_deal_id=raw["id"],user_id=rule.user_id,connection_id=rule.connection_id,
                    item_id=rule.item_id,buyer_id=raw["buyer_id"],status="PAID",price="150.00",transaction_fee="30.00",
                    paid_at=paid_at,paid_at_verified=1,paid_at_source="explicit_paid_at",currency="RUB",
                    payment_transaction_id="transaction-a",payment_evidence_source="authenticated_verified_payment_record")
        paid=PaidObservation(rule.user_id,A,rule.connection_id,rule.account_id,rule.seller_credential_revision,
                             rule.listing_revision,rule.rule_revision,int(self.now.timestamp()),True,"RUB",raw,stored)
        result=_paid_sale(rule,paid,int(self.now.timestamp()))
        self.assertIsNotNone(result)
        self.terms=replace(self.terms,claim=replace(self.claim,target_digest=result[2]))
        self.scope(A).record_deal(raw["id"],"PAID",price=150,item_id=rule.item_id,paid_at=paid_at,
                                 buyer_id=raw["buyer_id"],transaction_fee=30,amount_basis="gross")
        if settle:
            self.claim_hold()
            self.assertEqual(self.service.reconcile(A,self.terms.order_id),"SUCCESS")
        client=AsyncMock()
        client.verified_account_id=Mock(return_value=rule.account_id)
        client.get_deal.return_value=raw
        self.cache_delivery_client(self.mgr,self.perms.authorize(A,Feature.AUTO_DELIVERY).for_connection(rule.connection_id),client)
        reader=AsyncMock(return_value=paid)
        service=PaidVoucherDelivery(self.perms,self.mgr,self.secrets)
        return service,client,reader

    def test_voucher_delivery_claim_before_send_and_no_replay(self):
        import asyncio
        service,client,reader=self._delivery_fixture()
        async def send(chat,code,*,before_send):
            before_send()
            self.assertEqual((chat,code),("chat-a",CODE))
            with self.db.tx(write=False) as c:
                self.assertEqual(c.execute("SELECT state FROM yupay_paid_voucher_deliveries").fetchone()[0],"sending")
        client.send_message.side_effect=send
        async def run():
            self.assertEqual(await service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader),"SENT")
            self.assertEqual(await service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader),"SENT")
        asyncio.run(run())
        client.send_message.assert_awaited_once()
        with self.db.tx(write=False) as c:
            self.assertNotIn(CODE,str(tuple(c.execute("SELECT * FROM yupay_paid_voucher_deliveries").fetchone())))
        self.assertEqual(self.balance(),(22300,0,7700))

    def test_voucher_delivery_wrong_target_and_lost_send_never_retries(self):
        import asyncio
        service,client,reader=self._delivery_fixture()
        client.get_deal.return_value=reader.return_value.current_deal|{"chat_id":"foreign"}
        with self.assertRaises(ValueError):
            asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader))
        client.send_message.assert_not_awaited()
        client.get_deal.return_value=reader.return_value.current_deal
        client.send_message.side_effect=TimeoutError("synthetic unknown")
        self.assertEqual(asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader)),"UNKNOWN")
        self.assertEqual(asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader)),"UNKNOWN")
        client.send_message.assert_awaited_once()
        with self.assertRaises(sqlite3.IntegrityError),self.db.tx() as c:
            c.execute("DELETE FROM yupay_paid_voucher_deliveries")

    def test_parallel_delivery_and_reversal_fence(self):
        import asyncio
        from database.procurement_settlement import PurchaseLedger,VerifiedProof,Outcome
        service,client,reader=self._delivery_fixture()
        p=self.terms.purchase()
        ledger=PurchaseLedger(self.db,lambda c,ref:VerifiedProof(p,ref,Outcome.BUYER_REVERSED))
        self.assertTrue(ledger.reconcile(p,"buyer-reversed").buyer_reversed)
        with self.assertRaises(sqlite3.IntegrityError):
            asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader))
        client.send_message.assert_not_awaited()
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM yupay_paid_voucher_deliveries").fetchone()[0],0)

    def test_two_delivery_workers_send_one_message(self):
        import asyncio
        service,client,reader=self._delivery_fixture()
        async def run():
            gate=asyncio.Event()
            started=asyncio.Event()
            async def send(*args,before_send):
                before_send()
                started.set()
                await gate.wait()
            client.send_message.side_effect=send
            first=asyncio.create_task(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader))
            await asyncio.wait_for(started.wait(),5)
            self.assertEqual(await service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader),"SENDING")
            gate.set()
            self.assertEqual(await first,"SENT")
        asyncio.run(run())
        client.send_message.assert_awaited_once()

    def test_same_second_explicit_stop_blocks_claim_and_send(self):
        import asyncio
        service,client,reader=self._delivery_fixture()
        claimed=int(self.now.timestamp())
        AutoRuleStore(self.perms).stop(A,self.rule.rule_id)
        with self.db.tx(write=False) as c:
            row=c.execute("SELECT stopped_at,stop_generation FROM auto_procurement_rule_slots").fetchone()
            prior=c.execute("SELECT rule_stop_generation FROM procurement_paid_claims").fetchone()[0]
            self.assertEqual(row["stopped_at"],claimed)
            self.assertEqual(row["stop_generation"],prior+1)
        with self.assertRaisesRegex(ValueError,"paid_delivery_rule_changed"):
            asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader))
        client.send_message.assert_not_awaited()
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM yupay_paid_voucher_deliveries").fetchone()[0],0)
        with self.assertRaises(sqlite3.IntegrityError),self.db.tx() as c:
            c.execute("UPDATE auto_procurement_rule_slots SET stop_generation=0")
        with self.assertRaises(sqlite3.IntegrityError),self.db.tx() as c:
            c.execute("INSERT INTO yupay_paid_voucher_deliveries(order_id,target_digest,artifact_digest,claimed_at) "
                      "SELECT o.order_id,a.target_digest,o.artifact_digest,o.claimed_at FROM yupay_paid_voucher_orders o "
                      "JOIN procurement_paid_claims a ON a.purchase_id=o.order_id")

    def test_stop_generation_survives_clock_regression(self):
        import asyncio
        service,client,reader=self._delivery_fixture()
        claimed=self.now
        self.now-=timedelta(seconds=2)
        AutoRuleStore(self.perms).stop(A,self.rule.rule_id)
        self.now=claimed
        with self.assertRaisesRegex(ValueError,"paid_delivery_rule_changed"):
            asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader))
        client.send_message.assert_not_awaited()

    def test_same_second_stop_during_paid_read_blocks_claim(self):
        import asyncio
        service,client,reader=self._delivery_fixture()
        paid=reader.return_value
        async def stopped(*args):
            AutoRuleStore(self.perms).stop(A,self.rule.rule_id)
            return paid
        reader.side_effect=stopped
        with self.assertRaisesRegex(ValueError,"paid_delivery_rule_changed"):
            asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader))
        client.send_message.assert_not_awaited()

    def test_same_second_stop_during_actual_playerok_rate_admission_blocks_sdk_send(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock,Mock
        from core.permissions import Feature
        from playerok.client import PlayerokClient
        service,_,reader=self._delivery_fixture()
        sdk_send=AsyncMock()
        client=PlayerokClient(SimpleNamespace(chats=SimpleNamespace(send=sdk_send)),None)
        client.verified_account_id=Mock(return_value=self.rule.account_id)
        client.get_deal=AsyncMock(return_value=reader.return_value.current_deal)
        self.cache_delivery_client(self.mgr,self.perms.authorize(A,Feature.AUTO_DELIVERY).for_connection(self.rule.connection_id),client)
        async def stop_after_wait():
            AutoRuleStore(self.perms).stop(A,self.rule.rule_id)
        client._reserve_api_slot=AsyncMock(side_effect=stop_after_wait)
        self.assertEqual(asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader)),"UNKNOWN")
        client._reserve_api_slot.assert_awaited_once()
        sdk_send.assert_not_awaited()
        self.assertEqual(asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader)),"UNKNOWN")
        sdk_send.assert_not_awaited()
        self.assertEqual(self.balance(),(22300,0,7700))
    def test_rehearsal_exact_paid_plan_create_lost_reply_recover_and_deliver(self):
        """Only synthetic payment/approval; actual production transport/journal on MockTransport."""
        import asyncio
        import json
        from modules.auto_procurement_plan import BudgetObservation,FundedOffer,plan_auto_purchase
        from database.procurement_budget import rule_budget_snapshot
        service,client,reader=self._delivery_fixture(settle=False)
        paid=reader.return_value
        now=int(self.now.timestamp())
        with self.db.tx(write=False) as c:
            view=rule_budget_snapshot(c,self.rule.rule_id,self.rule.rule_revision,self.rule.user_id,self.rule.account_id)
        budget=BudgetObservation(**{k:view[k] for k in BudgetObservation.__dataclass_fields__})
        now=max(now,budget.observed_at)
        policy=self.funding.current()
        fx,charges=self.funding.quote_inputs(policy)
        offer=FundedOffer(self.rule.routes[0],self.rule.product,self.terms.price,fx,charges,"fixture-funded",
                          now,True,True)
        disabled=plan_auto_purchase(self.rule,paid,budget,(offer,),now=now,other_sale_cost_minor=0)
        self.assertEqual(disabled.reason,"rule_unapproved_or_disabled")
        # This is a synthetic approved rule only in the test. The persisted
        # production slot remains stopped and no production executor is called.
        synthetic=replace(self.rule,enabled=True)
        plan=plan_auto_purchase(synthetic,paid,budget,(offer,),now=now,other_sale_cost_minor=0)
        self.assertEqual((plan.state,plan.total_minor,plan.target_digest,plan.can_submit),
                         ("candidate",self.terms.amount_minor,self.terms.claim.target_digest,False))
        self.assertEqual(plan.route,self.rule.routes[0])
        self.assertGreaterEqual(plan.profit_minor,synthetic.min_profit_minor)
        request=self.terms.request()
        p=self.terms.purchase()
        from core.permissions import PermissionService
        from modules.yupay_paid_submit import PaidVoucherSubmitter
        fixture_perms=PermissionService(self.repo,replace(self.config,yupay_live_purchase=True))
        submitter=PaidVoucherSubmitter(fixture_perms,self.mgr,self.secrets,transport_factory=self.transport)
        provider_calls=[]
        def handle(req):
            provider_calls.append(req.method)
            if req.method=="GET":
                return self.handle(req)
            self.assertEqual(req.url.path,"/merchant/v2/vouchers/orders")
            self.assertEqual(json.loads(req.content),request.body())
            # The FULL winning hold and immutable receipt journal are already
            # committed before a provider call can consume the user's balance.
            self.assertEqual(self.balance(),(22000,8000,0))
            with self.db.tx(write=False) as c:
                row=c.execute("SELECT state,fingerprint FROM yupay_paid_voucher_orders WHERE order_id=?",(p.purchase_id,)).fetchone()
                self.assertEqual(tuple(row),("unknown",p.fingerprint))
                self.assertEqual(c.execute("SELECT stopped FROM auto_procurement_rule_slots").fetchone()[0],1)
            raise httpx.ReadTimeout("synthetic server committed, response lost",request=req)
        def guard(c):
            self.assertEqual(c.execute("PRAGMA synchronous").fetchone()[0],2)
            self.assertTrue(service._local_paid(c,self.rule,paid))
        def pre_dispatch(c):
            self.assertTrue(service._local_paid(c,self.rule,paid))
        with YuPayMerchantTransport("ypk_fixture_owner_key",transport=httpx.MockTransport(handle)) as t:
            self.assertEqual(submitter._attempt(self.terms,t,before_read=lambda c:None,guard=guard,before_submit=pre_dispatch),"UNKNOWN")
            self.assertEqual(submitter._attempt(self.terms,t,before_read=lambda c:None,guard=guard,before_submit=pre_dispatch),"UNKNOWN")
        self.assertEqual(provider_calls,["GET","POST"])
        with self.db.tx(write=False) as c:
            claimed=c.execute("SELECT claimed_at FROM procurement_paid_claims WHERE purchase_id=?",(p.purchase_id,)).fetchone()[0]
        self.now=datetime.fromtimestamp(claimed,timezone.utc)
        self.service=PaidVoucherReceipts(self.perms,self.secrets,transport_factory=self.transport)
        # New process-style instance, same exact provider operation; never a second POST.
        self.assertEqual(self.service.reconcile(A,self.terms.order_id),"SUCCESS")
        self.assertEqual(self.balance(),(22300,0,7700))
        async def send(chat,code,*,before_send):
            before_send()
            self.assertEqual((chat,code),("chat-a",CODE))
        client.send_message.side_effect=send
        self.assertEqual(asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader)),"SENT")
        self.assertEqual(asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader)),"SENT")
        client.send_message.assert_awaited_once()
        self.assertEqual(client.send_message.call_args.args,("chat-a",CODE))
        self.assertTrue(callable(client.send_message.call_args.kwargs["before_send"]))
        self.assertEqual(provider_calls.count("POST"),1)

    def test_signed_paid_history_is_own_scoped_readonly_and_never_reveals_code(self):
        import asyncio
        from aiohttp.test_utils import TestClient,TestServer
        from bot.miniapp.server import create_app
        service,playerok,reader=self._delivery_fixture(settle=False)
        self.claim_hold()
        root="/api/procurement/yupay/paid-orders"
        admin="/api/admin/procurement/yupay/paid-orders"
        async def run():
            async with TestClient(TestServer(create_app(self.config,self.svc))) as http:
                async def get(path,actor=A,status=200):
                    headers={"Authorization":"tma "+signed_init_data(actor)} if actor is not None else {}
                    response=await http.get(path,headers=headers)
                    text=await response.text()
                    self.assertEqual(response.status,status,text)
                    for private in (CODE,"ypk_fixture_owner_key","chat-a","buyer-a","artifact_ref","target_digest"):
                        self.assertNotIn(private,text)
                    return await response.json()
                await get(root,actor=None,status=401)
                await get(admin,actor=B,status=403)
                self.assertEqual((await get(root,actor=B))["orders"],[])
                await get(root+"?cursor="+self.terms.order_id,actor=B,status=400)
                held=(await get(root))["orders"][0]
                self.assertEqual((held["financial_status"],held["held_minor"],held["captured_minor"],held["delivery_status"]),
                                 ("UNKNOWN",8000,None,"not_started"))
                self.assertEqual(held["deal_id"],self.terms.deal_id)
                self.assertFalse(held["can_submit"]);self.assertFalse(held["can_reveal"])
                owner=(await get(admin,actor=OWNER))["orders"][0]
                self.assertEqual(owner["seller_telegram_id"],A)
                self.assertIsNone(owner["deal_id"])
                self.assertEqual(self.calls,[])
                self.assertEqual(self.service.reconcile(A,self.terms.order_id),"SUCCESS")
                before=len(self.calls)
                captured=(await get(root))["orders"][0]
                self.assertEqual((captured["financial_status"],captured["held_minor"],captured["captured_minor"],captured["provider_status"]),
                                 ("SUCCESS",0,7700,"delivered"))
                self.assertEqual(len(self.calls),before)
                async def send(chat,code,*,before_send):
                    before_send()
                    self.assertEqual((chat,code),("chat-a",CODE))
                playerok.send_message.side_effect=send
                self.assertEqual(await service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader),"SENT")
                self.assertEqual((await get(root))["orders"][0]["delivery_status"],"sent")
                self.assertEqual((await get(root+"?cursor="+self.terms.order_id))["orders"],[])
                self.assertEqual(len(self.calls),before)
                self.assertEqual(self.balance(),(22300,0,7700))
        asyncio.run(run())

    def test_signed_explicit_paid_receipt_recovery_only_own_existing_hold(self):
        import asyncio
        from unittest.mock import patch
        from aiohttp.test_utils import TestClient,TestServer
        from bot.miniapp.server import create_app
        self.claim_hold()
        root="/api/procurement/yupay/paid-orders"
        body=dict(order_id=self.terms.order_id,confirm=True)
        self.calls.clear()
        async def run():
            with patch("bot.miniapp.procurement_preview.PaidVoucherReceipts",
                       side_effect=lambda *args:PaidVoucherReceipts(*args,transport_factory=self.transport)):
                async with TestClient(TestServer(create_app(self.config,self.svc))) as http:
                    async def post(actor,expected,payload=body,origin=None):
                        headers={"Origin":origin or str(http.make_url("/").origin())}
                        if actor is not None:
                            headers["Authorization"]="tma "+signed_init_data(actor)
                        response=await http.post(root+"/reconcile",headers=headers,json=payload)
                        text=await response.text()
                        self.assertEqual(response.status,expected,text)
                        self.assertIn("no-store",response.headers["Cache-Control"])
                        for private in (CODE,"ypk_fixture_owner_key","remote-1","artifact_ref","target_digest"):
                            self.assertNotIn(private,text)
                        return await response.json()
                    await post(None,401)
                    await post(B,400)
                    await post(OWNER,400)
                    await post(A,403,origin="https://other.invalid")
                    await post(A,400,payload=body|{"confirm":False})
                    await post(A,400,payload=body|{"action":"purchase"})
                    await post(A,400,payload=body|{"order_id":"missing"})
                    read=await http.get(root,headers={"Authorization":"tma "+signed_init_data(A)})
                    held=(await read.json())["orders"][0]
                    self.assertTrue(held["can_reconcile"])
                    self.assertEqual(self.calls,[])
                    self.assertEqual(self.balance(),(22000,8000,0))
                    # Missing receipt cannot settle or release the hold.
                    self.http_status=404
                    self.assertEqual((await post(A,200))["financial_status"],"UNKNOWN")
                    self.assertEqual(self.balance(),(22000,8000,0))
                    self.http_status=200
                    result=await post(A,200)
                    self.assertEqual(result,dict(order_id=self.terms.order_id,financial_status="SUCCESS",can_submit=False,can_reveal=False))
                    self.assertEqual(self.balance(),(22300,0,7700))
                    before=list(self.calls)
                    self.assertEqual(await post(A,200),result)
                    self.assertEqual(self.calls,before)
                    self.assertTrue(all(method=="GET" for method,_ in self.calls))
                    read=await http.get(root,headers={"Authorization":"tma "+signed_init_data(A)})
                    settled=(await read.json())["orders"][0]
                    self.assertFalse(settled["can_reconcile"])
                    admin=await http.get("/api/admin/procurement/yupay/paid-orders",
                                         headers={"Authorization":"tma "+signed_init_data(OWNER)})
                    self.assertFalse((await admin.json())["orders"][0]["can_reconcile"])
                    with self.db.tx(write=False) as c:
                        self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_proofs").fetchone()[0],1)
                        self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_paid_voucher_deliveries").fetchone()[0],0)
        asyncio.run(run())

    def test_same_transaction_changed_verified_credit_cannot_release_original_voucher(self):
        import asyncio
        service,client,reader=self._delivery_fixture()
        paid=reader.return_value
        raw=paid.current_deal|{"item_price":"151.00"}
        stored=paid.stored_sale|{"price":"151.00"}
        reader.return_value=replace(paid,current_deal=raw,stored_sale=stored)
        client.get_deal.return_value=raw
        self.scope(A).record_deal(raw["id"],"PAID",price=151,item_id=self.rule.item_id,paid_at=raw["paid_at"],
                                 buyer_id=raw["buyer_id"],transaction_fee=30,amount_basis="gross")
        with self.assertRaisesRegex(ValueError,"paid_delivery_target_changed"):
            asyncio.run(service.dispatch(A,self.terms.order_id,self.proof,read_paid=reader))
        client.send_message.assert_not_awaited()
        self.assertEqual(self.balance(),(22300,0,7700))

    def test_actual_internal_submit_entrypoint_is_disabled_even_with_manual_purchase_enabled(self):
        import asyncio
        from unittest.mock import AsyncMock,Mock
        from core.permissions import PermissionService
        from modules.yupay_paid_submit import PaidVoucherSubmitter
        # A manual purchase switch cannot activate an automatic rule.
        perms=PermissionService(self.repo,replace(self.config,yupay_live_purchase=True))
        provider=Mock(side_effect=AssertionError("disabled automatic rule must not read provider"))
        submitter=PaidVoucherSubmitter(perms,self.mgr,self.secrets,transport_factory=provider)
        paid_reader=AsyncMock(side_effect=AssertionError("disabled automatic rule must not read paid event"))
        expenses=Mock(side_effect=AssertionError("disabled automatic rule must not read expense"))
        self.assertEqual(asyncio.run(submitter.submit(A,self.rule.rule_id,self.proof,self.terms.deal_id,
                        read_paid=paid_reader,read_other_cost=expenses)),"DISABLED")
        provider.assert_not_called();paid_reader.assert_not_awaited();expenses.assert_not_called()
        self.assertEqual(self.balance(),(30000,0,0))

    def test_actual_submission_bridge_revoked_read_scope_never_reaches_provider_or_hold(self):
        from core.permissions import PermissionService
        from modules.yupay_paid_submit import PaidVoucherSubmitter
        self._delivery_fixture(settle=False)
        perms=PermissionService(self.repo,replace(self.config,yupay_live_purchase=True))
        submitter=PaidVoucherSubmitter(perms,self.mgr,self.secrets,transport_factory=self.transport)
        def stopped(c):
            raise ValueError("scope revoked before profile")
        with self.transport("ypk_fixture_owner_key") as t:
            self.assertEqual(submitter._attempt(self.terms,t,before_read=stopped,
                          guard=lambda c:None,before_submit=lambda c:None),"NOT_STARTED")
        self.assertEqual(self.calls,[])
        self.assertEqual(self.balance(),(30000,0,0))
        # Revocation during profile I/O also blocks the write claim and POST.
        def stopped_after_profile(c):
            if self.calls:
                raise ValueError("scope revoked during profile")
        with self.transport("ypk_fixture_owner_key") as t:
            self.assertEqual(submitter._attempt(self.terms,t,before_read=stopped_after_profile,
                          guard=lambda c:None,before_submit=lambda c:None),"NOT_STARTED")
        self.assertEqual([method for method,_ in self.calls],["GET"])
        self.assertEqual(self.balance(),(30000,0,0))

    def test_actual_submission_bridge_definitive_local_stop_releases_without_post(self):
        from core.permissions import PermissionService
        from modules.yupay_paid_submit import PaidVoucherSubmitter
        self._delivery_fixture(settle=False)
        perms=PermissionService(self.repo,replace(self.config,yupay_live_purchase=True))
        submitter=PaidVoucherSubmitter(perms,self.mgr,self.secrets,transport_factory=self.transport)
        def guard(c):
            self.assertEqual(c.execute("PRAGMA synchronous").fetchone()[0],2)
        def stop(c):
            raise ValueError("synthetic stop at before dispatch")
        with self.transport("ypk_fixture_owner_key") as t:
            self.assertEqual(submitter._attempt(self.terms,t,before_read=lambda c:None,guard=guard,before_submit=stop),"DECLINED")
            self.assertEqual(submitter._attempt(self.terms,t,before_read=lambda c:None,guard=guard,before_submit=stop),"DECLINED")
        self.assertEqual([method for method,_ in self.calls],["GET"])
        self.assertEqual(self.balance(),(30000,0,0))

    def test_actual_submission_bridge_immediate_pin_paid_only_after_exact_get(self):
        from core.permissions import PermissionService
        from modules.yupay_paid_submit import PaidVoucherSubmitter
        from tests.test_yupay_live_contract import CREATE
        self._delivery_fixture(settle=False)
        perms=PermissionService(self.repo,replace(self.config,yupay_live_purchase=True))
        submitter=PaidVoucherSubmitter(perms,self.mgr,self.secrets,transport_factory=self.transport)
        def handle(req):
            if req.method=="GET":return self.handle(req)
            with self.db.tx(write=False) as c:
                claimed=c.execute("SELECT claimed_at FROM procurement_paid_claims").fetchone()[0]
            self.now=datetime.fromtimestamp(claimed,timezone.utc)
            return httpx.Response(201,json=CREATE|{"order_id":self.terms.order_id,"created_at":self.now.isoformat()})
        with YuPayMerchantTransport("ypk_fixture_owner_key",transport=httpx.MockTransport(handle)) as t:
            self.assertEqual(submitter._attempt(self.terms,t,before_read=lambda c:None,guard=lambda c:None,before_submit=lambda c:None),"UNKNOWN")
        with self.db.tx(write=False) as c:
            row=c.execute("SELECT state,remote_ref,artifact_ref FROM yupay_paid_voucher_orders").fetchone()
            self.assertEqual(tuple(row),("pending","remote-1",None))
        self.assertEqual(self.balance(),(22000,8000,0))
        self.assertEqual(submitter.receipts.reconcile(A,self.terms.order_id),"SUCCESS")
        self.assertEqual(self.balance(),(22300,0,7700))

    def test_actual_submission_bridge_provider_price_refusal_releases_once(self):
        from core.permissions import PermissionService
        from modules.yupay_paid_submit import PaidVoucherSubmitter
        self._delivery_fixture(settle=False)
        perms=PermissionService(self.repo,replace(self.config,yupay_live_purchase=True))
        submitter=PaidVoucherSubmitter(perms,self.mgr,self.secrets,transport_factory=self.transport)
        writes=[]
        def handle(req):
            if req.method=="GET":return self.handle(req)
            writes.append(req.method)
            return httpx.Response(422,json=dict(type="https://app.yupay.uz/errors/invalid",title="Changed",
                status=422,code="price_changed",detail="price changed",current_price="0.81"))
        with YuPayMerchantTransport("ypk_fixture_owner_key",transport=httpx.MockTransport(handle)) as t:
            self.assertEqual(submitter._attempt(self.terms,t,before_read=lambda c:None,guard=lambda c:None,before_submit=lambda c:None),"DECLINED")
            self.assertEqual(submitter._attempt(self.terms,t,before_read=lambda c:None,guard=lambda c:None,before_submit=lambda c:None),"DECLINED")
        self.assertEqual(writes,["POST"])
        self.assertEqual(self.balance(),(30000,0,0))
