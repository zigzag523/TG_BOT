"""Normal signed seller request/owner identity review; no order or balance mutation."""
from dataclasses import asdict
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase,TestCase,skipUnless
from pathlib import Path
import shutil
import subprocess
from unittest.mock import patch
import httpx
from aiohttp.test_utils import TestClient,TestServer

from bot.miniapp.server import create_app
from database.models import Plan
from modules.auto_procurement_plan import ProductIdentity
from modules.auto_procurement_requests import MappingRequests
from modules.auto_procurement_rule_setup import RuleSetup
from modules.yupay_catalog import CATALOGUE_GAME,game_cache_key
from playerok.client import PlayerokClient
from plugins.yupay_merchant_transport import YuPayMerchantTransport
from tests.base import A,B,OWNER
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN,signed_init_data
from tests.test_procurement_listing_observation import RAW,ITEM,ACCOUNT
from tests.test_yupay_live_contract import SKU

ROOT="/api/procurement/mapping-requests"
ADMIN="/api/admin/procurement/mapping-requests"
SKU_ALT="01a042ce-7bf4-7880-83bc-d9688237c93d"
SKU_DIFFERENT="01a042ce-7bf4-7880-83bc-d9688237c93e"

class TestMappingRequestsHTTP(ServiceBase,IsolatedAsyncioTestCase):
    config_overrides=dict(mock_mode=False,telegram_bot_token=TOKEN,rate_limit_requests=100,manual_procurement_credit=True)

    async def asyncSetUp(self):
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,ACCOUNT)
        self.connect_test_account(B,"other")
        self.raw=RAW|{"attributes":{"options":[{"id":"select-1","field":"region","type":"SELECTOR","value":"us"}]}}
        self.listing_reads=0;self.provider_reads=0
        self.offer_name="50 Robux"
        self.on_profile=None
        self.offer_price="0.80";self.offer_stock=1;self.deposit="6"
        self.seller_ref=self.secrets.put(self.scope(A).user_id,"ypk_mapping_seller")
        owner_ref=self.secrets.put(self.scope(OWNER).user_id,"ypk_mapping_owner")
        self.scope(A).save_plugin_connection("yupay_reseller",self.seller_ref)
        self.scope(OWNER).save_plugin_connection("yupay_reseller",owner_ref)
        observed=self.now.isoformat()
        cache={"catalog_schema_version":2,"priority_game":CATALOGUE_GAME,"brands":[
              {"name":"Roblox","slug":"roblox","region":"us","section":"vouchers","category_slug":"gift-cards","loaded_at":observed,
               "products":[{"name":"Roblox","category_slug":"gift-cards","fulfillment_type":"gift_card_code","skus":[
                   {"sku_id":SKU,"sku_code":SKU,"name":"50 Robux","kind":"fixed","currency":"USD","price_usd":"0.80",
                    "in_stock":True,"available":True,"stock":1,"required_fields":[]}]}]}]}
        skus=cache["brands"][0]["products"][0]["skus"]
        skus.extend([skus[0]|{"sku_id":SKU_ALT,"sku_code":SKU_ALT,"price_usd":"0.65"},
                     skus[0]|{"sku_id":SKU_DIFFERENT,"sku_code":SKU_DIFFERENT,"name":"100 Robux","price_usd":"1.25"}])
        self.scope(A).save_provider_catalog_cache(game_cache_key(CATALOGUE_GAME),cache,expected_ref=self.seller_ref)
        async def execute(query,variables,operation_name=None,auth=False):
            self.listing_reads+=1
            self.assertEqual(variables,{"id":ITEM});self.assertTrue(auth)
            return {"item":self.raw}
        client=PlayerokClient(SimpleNamespace(graphql=SimpleNamespace(execute=execute)),None)
        self.cache_delivery_client(self.mgr,self.perms.authorize_basic(A),client)
        def provider(request):
            self.assertEqual(request.method,"GET")
            self.assertEqual(request.headers["Authorization"],"Bearer ypk_mapping_owner")
            self.provider_reads+=1
            if request.url.path.endswith("/me"):
                if self.on_profile:
                    self.on_profile()
                return httpx.Response(200,json={"merchant_id":"operator-mapping","status":"active","balance_usd":self.deposit})
            return httpx.Response(200,json={"brand":{"slug":"roblox","region":"us"},"skus":[
                {"sku_id":SKU,"name":self.offer_name,"price_usd":self.offer_price,"in_stock":self.offer_stock>0,"stock":self.offer_stock,"fields":[]},
                {"sku_id":SKU_ALT,"name":"50 Robux","price_usd":"0.65","in_stock":True,"stock":1,"fields":[]},
                {"sku_id":SKU_DIFFERENT,"name":"100 Robux","price_usd":"1.25","in_stock":True,"stock":1,"fields":[]}]})
        factory=lambda key:YuPayMerchantTransport(key,transport=httpx.MockTransport(provider))
        self.factory=factory
        patcher=patch("bot.miniapp.procurement_mapping.MappingRequests",
                      side_effect=lambda p,c,s:MappingRequests(p,c,s,transport_factory=factory))
        patcher.start();self.addCleanup(patcher.stop)
        rule_patcher=patch("bot.miniapp.procurement_rule_setup.RuleSetup",
                      side_effect=lambda p,c,s:RuleSetup(p,c,s,transport_factory=factory))
        rule_patcher.start();self.addCleanup(rule_patcher.stop)
        self.body=dict(shop=self.cid,item_id=ITEM,sku_id=SKU,observed_at=observed,listing_spec_ref="seller-spec",
                       request_key="synthetic-map-request-1",confirm=True,
                       product=asdict(ProductIdentity("Roblox","gift_card","50","Robux","us","Roblox","voucher_code","standard","fixture-terms")))
        self.http=TestClient(TestServer(create_app(self.config,self.svc)))
        await self.http.start_server();self.addAsyncCleanup(self.http.close)

    async def call(self,path,body=None,*,actor=A,status=200,origin=None):
        headers={"Authorization":"tma "+signed_init_data(actor)} if actor is not None else {}
        if body is not None:
            headers["Origin"]=origin or str(self.http.make_url("/")).rstrip("/")
            response=await self.http.post(path,json=body,headers=headers)
        else:
            response=await self.http.get(path,headers=headers)
        text=await response.text()
        self.assertEqual(response.status,status,text)
        self.assertIn("no-store",response.headers["Cache-Control"])
        for private in ("ypk_mapping_","seller_binding","credential_revision","private-listing-title","seller description"):
            self.assertNotIn(private,text)
        return await response.json()

    def approval(self,request):
        return dict(request_id=request["request_id"],revision=request["revision"],confirm=True,
                    supplier_spec_ref="supplier-spec",provider_authority_ref="provider-right",
                    distribution_authority_ref="distribution-right",ttl_days=3)

    async def test_request_and_owner_approval_are_explicit_atomic_and_idempotent(self):
        await self.call(ROOT,self.body,actor=None,status=401)
        await self.call(ROOT,self.body,actor=B,status=400)
        await self.call(ROOT,self.body|{"confirm":False},status=400)
        await self.call(ROOT,self.body,origin="https://other.invalid",status=403)
        self.assertEqual((self.listing_reads,self.provider_reads),(0,0))
        pending=await self.call(ROOT,self.body)
        self.assertEqual((pending["status"],pending["can_submit"],pending["can_withdraw"]),("pending",False,True))
        self.assertEqual(await self.call(ROOT,self.body),pending)
        self.assertEqual((self.listing_reads,self.provider_reads),(1,0))
        await self.call(ROOT,self.body|{"listing_spec_ref":"different"},status=400)
        self.assertEqual((await self.call(ROOT,actor=B))["requests"],[])
        await self.call(ADMIN,actor=A,status=403)
        waiting=(await self.call(ADMIN,actor=OWNER))["requests"][0]
        self.assertTrue(waiting["can_review"])
        await self.call(ADMIN+"/approve",self.approval(pending),status=403)
        approved=await self.call(ADMIN+"/approve",self.approval(pending),actor=OWNER)
        self.assertEqual(approved["status"],"approved")
        self.assertTrue(approved["mapping_id"])
        self.assertFalse(approved["can_submit"])
        self.assertEqual(await self.call(ADMIN+"/approve",self.approval(pending),actor=OWNER),approved)
        self.assertEqual((self.listing_reads,self.provider_reads),(2,2))
        self.assertEqual((await self.call(ROOT))["requests"][0]["mapping_id"],approved["mapping_id"])
        self.assertTrue(approved["can_revoke"])
        self.scope(A).delete_plugin_connection("yupay_reseller")
        self.assertEqual((await self.call(ROOT))["requests"][0]["status"],"mapping_unavailable")
        revoke={k:pending[k] for k in ("request_id","revision")}|{"confirm":True}
        await self.call(ROOT+"/revoke",revoke,actor=B,status=400)
        revoked=await self.call(ROOT+"/revoke",revoke)
        self.assertEqual(revoked["status"],"mapping_unavailable")
        self.assertFalse(revoked["can_revoke"])
        self.assertEqual(await self.call(ROOT+"/revoke",revoke),revoked)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_procurement_identity_mappings").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_procurement_mapping_decisions").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)

    async def test_changed_listing_or_removed_supplier_reject_before_mapping(self):
        request=await self.call(ROOT,self.body)
        self.raw=self.raw|{"description":"changed"}
        await self.call(ADMIN+"/approve",self.approval(request),actor=OWNER,status=400)
        self.assertEqual(self.provider_reads,0)
        self.scope(A).delete_plugin_connection("yupay_reseller")
        prior=self.listing_reads
        await self.call(ADMIN+"/approve",self.approval(request),actor=OWNER,status=400)
        self.assertEqual((prior,self.provider_reads),(self.listing_reads,0))
        cancel={k:request[k] for k in ("request_id","revision")}|{"confirm":True}
        await self.call(ROOT+"/withdraw",cancel,actor=B,status=400)
        withdrawn=await self.call(ROOT+"/withdraw",cancel)
        self.assertEqual(withdrawn["status"],"withdrawn")
        await self.call(ADMIN+"/approve",self.approval(request),actor=OWNER,status=400)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_procurement_identity_mappings").fetchone()[0],0)

    async def test_owner_exact_voucher_change_never_persists_and_decline_is_final(self):
        request=await self.call(ROOT,self.body)
        self.offer_name="Different voucher"
        await self.call(ADMIN+"/approve",self.approval(request),actor=OWNER,status=400)
        self.assertEqual(self.provider_reads,2)
        self.assertEqual((await self.call(ROOT))["requests"][0]["status"],"pending")
        decline={k:request[k] for k in ("request_id","revision")}|{"confirm":True}
        denied=await self.call(ADMIN+"/decline",decline,actor=OWNER)
        self.assertEqual(denied["status"],"declined")
        self.assertEqual(await self.call(ADMIN+"/decline",decline,actor=OWNER),denied)
        await self.call(ADMIN+"/approve",self.approval(request),actor=OWNER,status=400)
        self.assertEqual(self.provider_reads,2)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_procurement_identity_mappings").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)

    async def test_seller_configurable_rule_and_owner_review_stay_disabled(self):
        request=await self.call(ROOT,self.body)
        mapping=await self.call(ADMIN+"/approve",self.approval(request),actor=OWNER)
        path="/api/procurement/rules";admin="/api/admin/procurement/rules"
        body=dict(mapping_request_id=request["request_id"],mapping_revision=request["revision"],
                  mapping_id=mapping["mapping_id"],request_key="synthetic-rule-setup",confirm=True,
                  terms=dict(max_minor=50000,min_profit_minor=2000,daily_minor=100000,daily_count=5,
                             max_paid_age_seconds=86400,fallback="STOP"))
        await self.call(path,body,actor=B,status=400)
        await self.call(path,body|{"confirm":False},status=400)
        await self.call(path,body|{"terms":body["terms"]|{"daily_count":0}},status=400)
        draft=await self.call(path,body)
        self.assertEqual(draft["state"],"disabled")
        self.assertFalse(draft["can_submit"])
        reads=self.listing_reads
        self.assertEqual(await self.call(path,body),draft)
        self.assertEqual(self.listing_reads,reads)
        await self.call(path,body|{"terms":body["terms"]|{"daily_count":6}},status=400)
        owner_view=(await self.call(admin,actor=OWNER))["rules"][0]
        self.assertEqual(owner_view["status"],"awaiting_owner")
        self.assertEqual(owner_view["terms"],body["terms"])
        self.assertTrue(owner_view["can_review"])
        self.assertEqual((await self.call(path,actor=B))["rules"],[])
        review=dict(rule_id=draft["rule_id"],revision=draft["revision"],confirm=True,review_reference="owner-rule-check")
        await self.call(admin+"/review",review,status=403)
        reviewed=await self.call(admin+"/review",review,actor=OWNER)
        self.assertFalse(reviewed["can_submit"])
        before=self.provider_reads
        self.assertEqual(await self.call(admin+"/review",review,actor=OWNER),reviewed)
        self.assertEqual(self.provider_reads,before)
        self.assertEqual((await self.call(path))["rules"][0]["status"],"reviewed_disabled")
        revoke={k:request[k] for k in ("request_id","revision")}|{"confirm":True}
        await self.call(ROOT+"/revoke",revoke)
        self.assertEqual((await self.call(path))["rules"][0]["status"],"unavailable")
        await self.call(path,body|{"request_key":"different-rule-key-1"},status=400)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_procurement_rule_versions").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_procurement_rule_approvals").fetchone()[0],2)
            self.assertEqual(c.execute("SELECT stopped FROM auto_procurement_rule_slots").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)

    async def test_paid_offer_read_uses_current_exact_mapping_and_real_merchant_price(self):
        from modules.auto_procurement_identity import IdentityMappings
        from modules.auto_procurement_rules import ListingProof
        from modules.yupay_operator_funding import OperatorFunding,FundingAttestation
        from modules.yupay_paid_offers import PaidVoucherOfferReader
        from plugins.order_journal import digest
        from modules.procurement_quote import assess_quote
        request=await self.call(ROOT,self.body)
        mapping=await self.call(ADMIN+"/approve",self.approval(request),actor=OWNER)
        body=dict(mapping_request_id=request["request_id"],mapping_revision=request["revision"],
                  mapping_id=mapping["mapping_id"],request_key="synthetic-offer-rule",confirm=True,
                  terms=dict(max_minor=50000,min_profit_minor=2000,daily_minor=100000,daily_count=5,
                             max_paid_age_seconds=86400,fallback="STOP"))
        draft=await self.call("/api/procurement/rules",body)
        await self.call("/api/admin/procurement/rules/review",dict(rule_id=draft["rule_id"],revision=draft["revision"],
                        confirm=True,review_reference="owner-check"),actor=OWNER)
        identity=IdentityMappings(self.perms,self.mgr,self.secrets,transport_factory=self.factory)
        left=await identity.read_listing(A,self.cid,ITEM)
        product=ProductIdentity(**self.body["product"])
        proof=ListingProof(left.user_id,left.connection_id,left.observation.account_id,left.observation.item_id,
                           digest([left.observation.revision,asdict(product)]),left.credential_revision,product,
                           left.observed_at,"authenticated_listing_detail",False)
        funding=OperatorFunding(self.perms,self.secrets,transport_factory=self.factory)
        policy=funding.attest(OWNER,FundingAttestation("fixture-receipt","6",60000,0,0,0,0,
                            int(self.now.timestamp())+300,"external_funding_received_and_checked_full_deposit"))
        reader=PaidVoucherOfferReader(self.perms,self.secrets,transport_factory=self.factory)
        self.offer_price="0.75"
        prior=self.provider_reads
        result=reader.read(A,draft["rule_id"],proof)
        self.assertFalse(result.rule.enabled)
        self.assertEqual(result.policy_id,policy["policy_id"])
        self.assertEqual(self.provider_reads-prior,2)
        offer,=result.offers
        self.assertEqual(offer.price.amount,"0.75")
        self.assertTrue(offer.provider_funds_sufficient)
        ready_path=f"/api/procurement/rules/{draft['rule_id']}/readiness?revision={draft['revision']}"
        before=self.provider_reads
        await self.call(ready_path,actor=B,status=400)
        await self.call(ready_path,actor=None,status=401)
        self.assertEqual(self.provider_reads,before)
        result=await self.call(ready_path)
        self.assertEqual(result["status"],"offers_checked")
        self.assertEqual((result["payment_verified"],result["profit_minor"],result["can_submit"]),(False,None,False))
        self.assertEqual(result["offers"][0]["total_minor"],7500)
        self.assertFalse(result["offers"][0]["budget_ok"])
        self.assertIsNone(result["offers"][0]["forecast"])
        from database.procurement_credit import record_manual_credit
        record_manual_credit(self.perms,OWNER,dict(seller_telegram_id=A,amount_minor=12000,currency="RUB",
            payment_id="TEST-READINESS",attestation="external_payment_received_and_checked"))
        ready=await self.call(ready_path)
        self.assertTrue(ready["offers"][0]["budget_ok"])
        self.assertEqual(ready["budget"]["available_minor"],12000)
        self.assertFalse(ready["can_submit"])
        self.raw=self.raw|{"price":"150.00"}
        self.scope(A).update_settings({"commission_default":20,"withdraw_fee_percent":8})
        estimate=await self.call(ready_path)
        forecast=estimate["offers"][0]["forecast"]
        self.assertEqual((forecast["planned_sale_minor"],forecast["commission_minor"],forecast["withdrawal_minor"],
                          forecast["net_minor"],forecast["profit_minor"]),(15000,3000,960,11040,3540))
        self.assertTrue(forecast["min_profit_ok"]);self.assertTrue(forecast["estimate_only"])
        self.assertFalse(estimate["payment_verified"]);self.assertIsNone(estimate["profit_minor"]);self.assertFalse(estimate["can_submit"])
        self.raw=self.raw|{"price":"90.00"}
        lower=await self.call(ready_path)
        self.assertEqual(lower["offers"][0]["forecast"]["profit_minor"],-876)
        self.assertFalse(lower["offers"][0]["forecast"]["min_profit_ok"])
        self.assertEqual(assess_quote(offer.price,offer.fx,offer.charges,expected_provider="yupay_reseller",
                         expected_sku=SKU,now=int(self.now.timestamp())).total_minor,7500)
        self.offer_stock=0
        self.assertEqual(reader.read(A,draft["rule_id"],proof).offers,())
        self.offer_stock=1
        self.offer_name="Different denomination"
        with self.assertRaisesRegex(ValueError,"voucher_identity_changed"):
            reader.read(A,draft["rule_id"],proof)
        self.offer_name="50 Robux"
        self.deposit="5"
        with self.assertRaisesRegex(ValueError,"deposit_provenance"):
            reader.read(A,draft["rule_id"],proof)
        self.deposit="6"
        owner=self.scope(OWNER)
        original=owner.get_plugin_connection("yupay_reseller")
        # A key can be rotated while SecretStore resolves the previous key.
        old_get=self.secrets.get
        def rotate_on_get(ref, user_id):
            key=old_get(ref,user_id)
            if user_id==owner.user_id:
                rotated=self.secrets.put(owner.user_id,"ypk_mapping_rotated")
                owner.save_plugin_connection("yupay_reseller",rotated)
            return key
        prior=self.provider_reads
        with patch.object(self.secrets,"get",side_effect=rotate_on_get):
            await self.call(ready_path,status=400)
        self.assertEqual(self.provider_reads,prior)
        owner.save_plugin_connection("yupay_reseller",original["secret_ref"])
        # A seller disconnecting during /me must prevent the next brand GET.
        self.on_profile=lambda:self.scope(A).delete_plugin_connection("yupay_reseller")
        prior=self.provider_reads
        await self.call(ready_path,status=400)
        self.assertEqual(self.provider_reads,prior+1)
        self.on_profile=None
        self.scope(A).delete_plugin_connection("yupay_reseller")
        prior=self.provider_reads
        with self.assertRaisesRegex(ValueError,"seller_supplier_changed"):
            reader.read(A,draft["rule_id"],proof)
        self.assertEqual(self.provider_reads,prior)
        await self.call(ready_path,status=400)
        self.assertEqual(self.provider_reads,prior)
        with self.db.tx(write=False) as c:
            self.assertEqual([tuple(r) for r in c.execute("SELECT kind,amount_minor FROM procurement_entries")],[("credit",12000)])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM yupay_paid_voucher_orders").fetchone()[0],0)

    async def test_exact_multi_route_rule_revalidates_all_equivalent_skus_and_shows_cheapest(self):
        from modules.yupay_operator_funding import OperatorFunding,FundingAttestation
        requests=[await self.call(ROOT,self.body),
                  await self.call(ROOT,self.body|{"sku_id":SKU_ALT,"request_key":"synthetic-map-alternative"}),
                  await self.call(ROOT,self.body|{"sku_id":SKU_DIFFERENT,"request_key":"synthetic-map-other-product",
                                                "product":self.body["product"]|{"amount":"100"}})]
        approved=[await self.call(ADMIN+"/approve",self.approval(r),actor=OWNER) for r in requests]
        def ref(index):
            return dict(mapping_request_id=requests[index]["request_id"],mapping_revision=requests[index]["revision"],
                        mapping_id=approved[index]["mapping_id"])
        path="/api/procurement/rules"
        review_path="/api/admin/procurement/rules/review"
        body=ref(0)|dict(alternatives=[ref(1)],request_key="synthetic-multi-route-rule",confirm=True,
                  terms=dict(max_minor=50000,min_profit_minor=2000,daily_minor=100000,daily_count=5,
                             max_paid_age_seconds=86400,fallback="STOP"))
        before=(self.listing_reads,self.provider_reads)
        await self.call(path,body|{"alternatives":[ref(2)]},status=400)
        await self.call(path,body|{"alternatives":[ref(0)]},status=400)
        await self.call(path,body|{"alternatives":[ref(1)]*6},status=400)
        await self.call(path,body,actor=B,status=400)
        self.assertEqual((self.listing_reads,self.provider_reads),before)
        draft=await self.call(path,body)
        self.assertEqual((self.listing_reads,self.provider_reads),(before[0]+1,before[1]))
        self.assertFalse(draft["can_submit"])
        # Identical set irrespective of ordering is an exact replay, no extra I/O.
        switched=body|ref(1)|{"alternatives":[ref(0)]}
        self.assertEqual(await self.call(path,switched),draft)
        self.assertEqual((self.listing_reads,self.provider_reads),(before[0]+1,before[1]))
        await self.call(path,body|{"alternatives":[]},status=400)
        owner_view=(await self.call("/api/admin/procurement/rules",actor=OWNER))["rules"][0]
        self.assertEqual(set(owner_view["sku_ids"]),{SKU,SKU_ALT})
        review=dict(rule_id=draft["rule_id"],revision=draft["revision"],confirm=True,review_reference="owner-multi-check")
        reviewed=await self.call(review_path,review,actor=OWNER)
        self.assertFalse(reviewed["can_submit"])
        # One own listing read + one merchant profile and one grouped brand read,
        # not two profile and two brand calls.
        self.assertEqual((self.listing_reads,self.provider_reads),(before[0]+2,before[1]+2))
        self.assertEqual(await self.call(review_path,review,actor=OWNER),reviewed)
        self.assertEqual((self.listing_reads,self.provider_reads),(before[0]+2,before[1]+2))
        funding=OperatorFunding(self.perms,self.secrets,transport_factory=self.factory)
        funding.attest(OWNER,FundingAttestation("multi-fixture","6",60000,0,0,0,0,
                        int(self.now.timestamp())+300,"external_funding_received_and_checked_full_deposit"))
        ready_path=f"{path}/{draft['rule_id']}/readiness?revision={draft['revision']}"
        reads=self.provider_reads
        result=await self.call(ready_path)
        self.assertEqual([(o["sku_id"],o["total_minor"]) for o in result["offers"]],[(SKU_ALT,6500),(SKU,8000)])
        self.assertEqual(self.provider_reads-reads,2)
        self.assertFalse(result["can_submit"])
        # Revoking either selected route invalidates the exact reviewed rule.
        await self.call(ROOT+"/revoke",dict(request_id=requests[1]["request_id"],revision=requests[1]["revision"],confirm=True))
        reads=self.provider_reads
        await self.call(ready_path,status=400)
        self.assertEqual(self.provider_reads,reads)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT stopped FROM auto_procurement_rule_slots").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)


class TestMappingRequestsUI(TestCase):
    @skipUnless(shutil.which("node"),"Node.js required")
    def test_exact_product_attestation_and_owner_decision_views(self):
        path=Path(__file__).parent/"js"/"procurement-mapping-request.test.mjs"
        result=subprocess.run(["node","--test",str(path),str(path.with_name("procurement-rule-setup.test.mjs"))],capture_output=True,text=True,timeout=20)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
