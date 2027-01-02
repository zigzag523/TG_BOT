"""Reviewed identity from authenticated adapter shapes, no real provider calls."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import sqlite3
from types import SimpleNamespace

import httpx

from core.permissions import AccessDenied
from core.connections import ConnectionNotFound
from database.models import Plan
from modules.auto_procurement_identity import IdentityMappings, MappingAttestation
from modules.auto_procurement_plan import ProductIdentity
from modules.auto_procurement_rules import RuleTerms
from playerok.client import PlayerokClient
from plugins.yupay_merchant_transport import YuPayMerchantTransport
from tests.base import A,B,OWNER
from tests.test_bot_service import ServiceBase
from tests.test_yupay_live_contract import SKU
from tests.test_procurement_listing_observation import RAW,ITEM,ACCOUNT


class TestIdentityMapping(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,ACCOUNT)
        self.connect_test_account(B,"other-account")
        self.ctx=self.perms.authorize_basic(A)
        self.provider_calls=[]
        self.listing_calls=[]
        self.raw=RAW.copy()
        self.rotate_listing=False
        self.rotate_operator=False
        self.sku_name="Synthetic 50 credits"
        owner=self.scope(OWNER)
        self.ref=self.secrets.put(owner.user_id,"ypk_synthetic_mapping")
        owner.save_plugin_connection("yupay_reseller",self.ref)
        async def execute(query, variables, operation_name=None, auth=False):
            self.listing_calls.append((variables,auth))
            if self.rotate_listing:
                connection=self.scope(A).get_connection(self.cid)
                self.scope(A).replace_connection_credentials_ref(self.cid,connection.credentials_ref,"rotated",verified_id=ACCOUNT)
            return {"item":self.raw}
        self.client=PlayerokClient(SimpleNamespace(graphql=SimpleNamespace(execute=execute)),None)
        self.cache_delivery_client(self.mgr,self.ctx,self.client)
        self.mapping=IdentityMappings(self.perms,self.mgr,self.secrets,transport_factory=lambda key:
             YuPayMerchantTransport(key,transport=httpx.MockTransport(self.provider)))
        self.product=ProductIdentity("SyntheticGame","gift_card","50","credits","us","SyntheticPlatform","voucher_code","standard","fixture-terms")
        self.attestation=MappingAttestation(self.product,"fixture-listing-spec","fixture-provider-spec","fixture-permission","fixture-distribution",
             int(self.now.timestamp())+3600,"verified_exact_specifications_and_distribution")

    def provider(self,request):
        self.assertEqual(request.method,"GET")
        self.assertEqual(request.headers["Authorization"],"Bearer ypk_synthetic_mapping")
        self.provider_calls.append(request.url.path)
        if self.rotate_operator:
            owner=self.scope(OWNER)
            owner.save_plugin_connection("yupay_reseller",self.secrets.put(owner.user_id,"ypk_rotated_mapping"))
        if request.url.path.endswith("/me"):
            return httpx.Response(200,json={"merchant_id":"merchant-fixture","status":"active","balance_usd":"10"})
        return httpx.Response(200,json={"brand":{"slug":"fixture","region":"us"},"skus":[
            {"sku_id":SKU,"name":self.sku_name,"price_usd":"0.80","in_stock":True,"stock":1,"fields":[]}]})

    def reads(self):
        seller=asyncio.run(self.mapping.read_listing(A,self.cid,ITEM))
        operator=self.mapping.read_operator_voucher(OWNER,"fixture",SKU)
        return seller,operator

    def test_exact_mapping_to_rule_and_revocation(self):
        left,right=self.reads()
        mid=self.mapping.attest(OWNER,left,right,self.attestation)
        self.assertEqual(self.mapping.attest(OWNER,left,right,self.attestation),mid)
        proof,route=self.mapping.proofs(A,mid,left,right)
        self.assertEqual(proof.product,self.product)
        self.assertEqual(route.route.identity_reference,"mapping:"+mid)
        rules=self.mapping.rules
        d=rules.save_draft(A,proof,RuleTerms(10000,100,20000,3,3600,"STOP"),(route.route,),request_key="fixture-rule-map")
        rules.acknowledge(A,d["rule_id"],d["revision"],proof,confirm=True)
        rules.review(OWNER,d["rule_id"],d["revision"],proof,(route,),confirm=True,review_reference="fixture-owner-review")
        self.assertFalse(rules.reviewed(A,d["rule_id"],proof).enabled)
        self.mapping.revoke(OWNER,mid)
        with self.assertRaisesRegex(ValueError,"identity_mapping_unavailable"):
            self.mapping.proofs(A,mid,left,right)
        with self.assertRaisesRegex(ValueError,"identity_mapping_unavailable"):
            rules.reviewed(A,d["rule_id"],proof)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)
            data=c.execute("SELECT payload_json FROM auto_procurement_identity_mappings").fetchone()[0]
            self.assertNotIn(self.ref,data)
            self.assertNotIn(RAW["description"],data)
        for sql in ("DELETE FROM auto_procurement_identity_mappings","DELETE FROM auto_procurement_identity_revocations",
                    "UPDATE auto_procurement_identity_mappings SET payload_json='{}'"):
            with self.assertRaises(sqlite3.IntegrityError),self.db.tx() as c:
                c.execute(sql)

    def test_owner_and_seller_scope_stale_or_changed_proofs_fail(self):
        with self.assertRaises(AccessDenied):
            self.mapping.read_operator_voucher(A,"fixture",SKU)
        with self.assertRaises((ValueError,ConnectionNotFound)):
            asyncio.run(self.mapping.read_listing(B,self.cid,ITEM))
        self.assertFalse(self.provider_calls)
        left,right=self.reads()
        for t in (replace(self.attestation,attest="title_guess"),replace(self.attestation,listing_spec_ref=""),
                  replace(self.attestation,product=replace(self.product,region="eu"))):
            with self.assertRaises(ValueError):
                self.mapping.attest(OWNER,left,right,t)
        mid=self.mapping.attest(OWNER,left,right,self.attestation)
        with self.assertRaises(ValueError):
            self.mapping.proofs(B,mid,left,right)
        self.sku_name="Changed SKU description"
        new=self.mapping.read_operator_voucher(OWNER,"fixture",SKU)
        with self.assertRaisesRegex(ValueError,"identity_mapping_changed"):
            self.mapping.proofs(A,mid,left,new)
        self.now+=timedelta(seconds=61)
        with self.assertRaisesRegex(ValueError,"identity_evidence_stale"):
            self.mapping.proofs(A,mid,left,right)

    def test_key_rotation_during_read_is_rejected(self):
        self.rotate_listing=True
        with self.assertRaisesRegex(ValueError,"listing_connection_changed"):
            asyncio.run(self.mapping.read_listing(A,self.cid,ITEM))
        self.rotate_operator=True
        with self.assertRaisesRegex(ValueError,"operator_connection_changed"):
            self.mapping.read_operator_voucher(OWNER,"fixture",SKU)

    def test_batch_exact_routes_stop_before_brand_after_operator_key_rotation(self):
        alt="01a042ce-7bf4-7880-83bc-d9688237c93d"
        for specs in ((("fixture",SKU),("fixture",SKU)),(("bad/brand",SKU),),()):
            with self.assertRaises(ValueError):
                self.mapping.read_operator_vouchers(OWNER,specs)
        self.assertEqual(self.provider_calls,[])
        self.rotate_operator=True
        with self.assertRaisesRegex(ValueError,"operator_connection_changed"):
            self.mapping.read_operator_vouchers(OWNER,(("fixture",SKU),("other",alt)))
        # Existing profile request started while scope was current, but no
        # brand/SKU request can leave on the revoked credential.
        self.assertEqual(self.provider_calls,["/merchant/v2/me"])


    def test_paid_diagnosis_is_bound_and_never_activates(self):
        deal="00000000-0000-4000-8000-000000000002"
        previous=self.client._account.graphql.execute
        async def evidence(query, variables, operation_name=None, auth=False):
            if self.rotate_listing:
                connection=self.scope(A).get_connection(self.cid)
                self.scope(A).replace_connection_credentials_ref(self.cid,connection.credentials_ref,"rotated",verified_id=ACCOUNT)
            return {"deal":{"id":deal,"status":"PAID","direction":"OUT",
                "item":{"__typename":"MyItem","id":ITEM},"user":{"id":"buyer"},"chat":{"id":"chat"},
                "quantity":None,"transaction":{"id":"tx","value":"80","operation":"SELL"}}}
        self.client._account.graphql.execute=evidence
        report=asyncio.run(self.mapping.read_paid_evidence(A,self.cid,deal,ITEM))
        self.assertTrue(report.exact_own_out_paid)
        self.assertFalse(report.can_submit)
        self.assertFalse(report.has_explicit_currency)
        self.rotate_listing=True
        with self.assertRaisesRegex(ValueError,"paid_evidence_scope_changed"):
            asyncio.run(self.mapping.read_paid_evidence(A,self.cid,deal,ITEM))
        self.client._account.graphql.execute=previous
