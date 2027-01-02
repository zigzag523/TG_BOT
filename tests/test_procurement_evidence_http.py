"""Signed normal route returns only presence flags; no supplier calls or ledger writes."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase,TestCase,skipUnless
from pathlib import Path
import shutil
import subprocess
from dataclasses import replace
from aiohttp.test_utils import TestClient,TestServer

from bot.miniapp.server import create_app
from database.models import Plan
from core.connections import ClientTransientError, ClientForbidden, ClientRateLimited, ClientAuthError, ClientValidationError
from playerok.client import PlayerokClient
from tests.base import A,B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN,signed_init_data
from tests.test_procurement_listing_observation import ITEM,ACCOUNT

DEAL="00000000-0000-4000-8000-000000000002"
PATH="/api/procurement/evidence/payment"


class TestSignedEvidence(ServiceBase,IsolatedAsyncioTestCase):
    config_overrides=dict(mock_mode=False,telegram_bot_token=TOKEN,rate_limit_requests=100)

    async def asyncSetUp(self):
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,ACCOUNT)
        self.other=self.connect_test_account(B,"other")
        self.calls=0
        self.sales_calls=0
        self.rotate=False
        self.deal_error=None
        self.sale_error=None
        self.tx_error=None;self.tx_calls=0
        self.rotate_on_sale=False
        self.raw={"id":DEAL,"status":"PAID","direction":"OUT",
                  "item":{"__typename":"MyItem","id":ITEM},"user":{"id":"private-buyer"},
                  "chat":{"id":"private-chat"},"quantity":None,
                  "transaction":{"id":"private-tx","value":"80","operation":"SELL"}}
        async def execute(query,variables,operation_name=None,auth=False):
            self.assertTrue(auth);self.assertEqual(variables,{"id":DEAL})
            self.assertEqual(operation_name,"Deal")
            self.assertIn("item { __typename id }",query)
            for unnecessary in ("updatedAt","commentFromBuyer","testimonial","paidAt","currency"):
                self.assertNotIn(unnecessary,query)
            self.calls+=1
            if self.deal_error:
                raise self.deal_error
            if self.rotate:
                row=self.scope(A).get_connection(self.cid)
                self.scope(A).replace_connection_credentials_ref(self.cid,row.credentials_ref,"rotated",verified_id=ACCOUNT)
            return {"deal":self.raw}
        self.sale_page={"items":[],"nextCursor":None}
        async def sales(service,path,*,path_params,params,auth):
            from PlayerokAPI.common.endpoints import Service
            self.assertEqual((service,path,path_params,params,auth),(Service.BFF,"/item/{id}/deals",{"id":ITEM},
                {"status":self.raw["status"].lower(),"limit":20,"cursor":None},True))
            self.sales_calls+=1
            if self.rotate_on_sale:
                row=self.scope(A).get_connection(self.cid)
                self.scope(A).replace_connection_credentials_ref(self.cid,row.credentials_ref,"rotated",verified_id=ACCOUNT)
            if self.sale_error:
                raise self.sale_error
            return self.sale_page
        async def transaction(tx_id):
            self.tx_calls+=1
            self.assertEqual(tx_id,self.raw["transaction"]["id"])
            if self.tx_error:raise self.tx_error
            from PlayerokAPI.types import Transaction
            return Transaction.from_dict({"id":tx_id,"value":self.raw["transaction"]["value"],"fee":"20",
                                          "operation":"SELL","status":"CONFIRMED","user":{"id":ACCOUNT}})
        model=PlayerokClient(SimpleNamespace(graphql=SimpleNamespace(execute=execute),rest=SimpleNamespace(get=sales),
                                              transactions=SimpleNamespace(get=transaction)),None)
        self.cache_delivery_client(self.mgr,self.perms.authorize_basic(A),model)
        self.http=TestClient(TestServer(create_app(self.config,self.svc)))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    async def post(self,*,actor=A,body=None,status=200,origin=None):
        headers={"Authorization":"tma "+signed_init_data(actor)} if actor is not None else {}
        headers["Origin"]=origin or str(self.http.make_url("/")).rstrip("/")
        r=await self.http.post(PATH,json=body if body is not None else dict(shop=self.cid,deal_id=DEAL,item_id=ITEM),headers=headers)
        t=await r.text()
        self.assertEqual(r.status,status,t)
        self.assertIn("no-store",r.headers["Cache-Control"])
        for private in ("private-buyer","private-chat","private-tx",DEAL,ITEM):
            self.assertNotIn(private,t)
        return await r.json()

    async def test_presence_no_inferred_fields_and_scope(self):
        await self.post(actor=None,status=401)
        await self.post(actor=B,status=400)
        await self.post(origin="https://other.invalid",status=403)
        await self.post(body=dict(shop=self.cid,deal_id=DEAL,item_id=ITEM,confirm=True),status=400)
        self.assertEqual(self.calls,0)
        result=await self.post()
        self.assertTrue(result["exact_own_out_paid"])
        self.assertFalse(result["has_explicit_currency"])
        self.assertFalse(result["has_explicit_paid_at"])
        self.assertFalse(result["can_submit"])
        self.assertTrue(result["has_transaction_id"])
        self.assertEqual(self.calls,1)
        self.assertEqual(self.sales_calls,1)
        self.assertFalse(result["has_transaction_status"])
        self.raw["item"]["user"]={"id":"different-account"}
        await self.post(status=400)
        self.assertEqual(self.sales_calls,1)
        del self.raw["item"]["user"]
        self.raw["transaction"]["status"]="PENDING"
        report=await self.post()
        self.assertTrue(report["has_transaction_status"])
        self.assertFalse(report["transaction_status_confirmed"])
        self.assertIn("transaction_status_confirmed",report["missing"])
        self.raw["direction"]="IN"
        await self.post(status=400)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_procurement_identity_mappings").fetchone()[0],0)


    async def test_direct_deal_id_and_historical_confirmed_are_diagnostic_only(self):
        body=dict(shop=self.cid,deal_id=DEAL)
        result=await self.post(body=body)
        self.assertTrue(result["exact_own_out_paid"])
        self.assertTrue(result["exact_own_out"])
        self.assertEqual(result["deal_status"],"PAID")
        self.assertEqual(self.sales_calls,1)
        self.raw["status"]="CONFIRMED"
        result=await self.post(body=body)
        self.assertTrue(result["exact_own_out"])
        self.assertFalse(result["exact_own_out_paid"])
        self.assertEqual(result["deal_status"],"CONFIRMED")
        self.assertFalse(result["can_submit"])
        self.assertEqual(self.sales_calls,2)
        self.raw["item"]["user"]={"id":"other-seller"}
        await self.post(body=body,status=400)
        self.assertEqual(self.sales_calls,2)
        del self.raw["item"]["user"]
        self.raw["item"]["__typename"]="Item"
        await self.post(body=body,status=400)
        self.assertEqual(self.sales_calls,2)
        self.raw["item"]["__typename"]="MyItem"
        # The old item-scoped route still rejects a mismatched item.
        await self.post(body=body|{"item_id":"00000000-0000-4000-8000-000000000099"},status=400)
        self.assertEqual(self.sales_calls,2)
        # A seller with own sales statistics may diagnose without Automation/Profit.
        self.repo.set_subscription_features(self.scope(A).user_id,["sales_stats"])
        self.assertEqual((await self.post(body=body))["deal_status"],"CONFIRMED")
        self.repo.set_subscription_features(self.scope(A).user_id,[])
        await self.post(body=body,status=403)
    async def test_transient_primary_failure_has_safe_stage(self):
        self.deal_error=ClientTransientError("private-buyer")
        result=await self.post(body=dict(shop=self.cid,deal_id=DEAL),status=502)
        self.assertEqual(result["error"],"paid_evidence_deal_unavailable")
        self.assertEqual(self.sales_calls,0)

    async def test_optional_sales_failure_retains_authenticated_base_flags(self):
        for failure,probe in ((ClientTransientError("private-buyer"),"unavailable"),
                              (ClientForbidden(),"forbidden"),(ClientValidationError(),"rejected"),(ClientRateLimited(),"rate_limited")):
            with self.subTest(probe=probe):
                self.sale_error=failure
                self.raw["status"]="CONFIRMED"
                result=await self.post(body=dict(shop=self.cid,deal_id=DEAL))
                self.assertTrue(result["exact_own_out"])
                self.assertFalse(result["exact_own_out_paid"])
                self.assertTrue(result["has_transaction_id"])
                self.assertEqual(result["item_sale_probe"],probe)
                self.assertFalse(result["item_sale_exact_join"])
                self.assertFalse(result["item_sale_explicit_paid_at"])
                self.assertFalse(result["can_submit"])

    async def test_signed_bounded_historical_sales_page_and_invalid_response(self):
        self.raw["status"]="CONFIRMED"
        sale={"id":DEAL,"status":"CONFIRMED","buyer":{"id":"private-buyer"},"quantity":None,
              "paidAt":"2026-12-01T00:00:00Z"}
        first={"id":"unrelated-private-sale"}
        self.sale_page={"items":[first,sale],"nextCursor":"private-cursor"}
        result=await self.post()
        self.assertTrue(result["item_sale_exact_join"] and result["item_sale_explicit_paid_at"])
        self.assertTrue(result["item_sale_coverage_partial"])
        self.assertFalse(result["can_submit"] or result["exact_own_out_paid"])
        self.assertNotIn("private-cursor",str(result));self.assertNotIn("unrelated-private-sale",str(result))
        for rows,probe in (([first],"no_exact_match"),([sale,sale],"no_exact_match"),
                           ([sale|{"buyer":{"id":"wrong"}}],"no_exact_match"),
                           ([sale]*21,"invalid_response"),([sale,None],"invalid_response")):
            self.sale_page["items"]=rows
            result=await self.post()
            self.assertEqual(result["item_sale_probe"],probe)
            self.assertFalse(result["item_sale_exact_join"] or result["can_submit"])

    async def test_signed_exact_transaction_detail_preserves_primary_and_never_activates(self):
        tx="00000000-0000-4000-8000-000000000004"
        self.raw["transaction"]|={"id":tx,"status":"CONFIRMED"}
        result=await self.post(body=dict(shop=self.cid,deal_id=DEAL))
        self.assertTrue(result["transaction_detail_exact_join"])
        self.assertTrue(result["transaction_detail_owner_match"])
        self.assertTrue(result["transaction_detail_fee_present"])
        self.assertFalse(result["transaction_detail_explicit_currency"])
        self.assertFalse(result["can_submit"])
        self.assertNotIn(tx,str(result))
        self.assertEqual(self.tx_calls,1)
        self.tx_error=ClientTransientError("private-tx")
        result=await self.post(body=dict(shop=self.cid,deal_id=DEAL))
        self.assertEqual(result["transaction_detail_probe"],"unavailable")
        self.assertTrue(result["exact_own_out_paid"]);self.assertFalse(result["can_submit"])
        self.tx_error=ClientAuthError("private-tx")
        await self.post(body=dict(shop=self.cid,deal_id=DEAL),status=401)
        self.assertEqual(self.tx_calls,3)

    async def test_sales_auth_error_and_scope_change_do_not_return_partial_report(self):
        self.sale_error=ClientAuthError("private-buyer")
        await self.post(body=dict(shop=self.cid,deal_id=DEAL),status=401)
        self.sale_error=ClientTransientError("private-buyer")
        self.rotate_on_sale=True
        await self.post(body=dict(shop=self.cid,deal_id=DEAL),status=400)

    async def test_revoke_credential_during_read(self):
        self.rotate=True
        await self.post(status=400)
        self.assertEqual(self.calls,1)

    async def test_bootstrap_exposes_diagnostic_only_for_own_active_granted_scope(self):
        async def capability(http,actor):
            r=await http.get("/api/bootstrap",headers={"Authorization":"tma "+signed_init_data(actor)})
            self.assertEqual(r.status,200)
            user=(await r.json())["user"]
            return user["can_check_procurement_payment"],user["can_read_procurement_orders"]
        self.assertEqual(await capability(self.http,A),(True,True))
        self.repo.set_subscription_features(self.scope(B).user_id,[])
        self.assertEqual(await capability(self.http,B),(False,True))
        self.scope(A).team_member_add(771555,"operator")
        self.accept_team_invite(771555)
        self.assertEqual(await capability(self.http,771555),(False,False))
        mock=replace(self.config,mock_mode=True)
        http=TestClient(TestServer(create_app(mock,self.make(mock))))
        await http.start_server()
        self.addAsyncCleanup(http.close)
        self.assertEqual(await capability(http,A),(False,False))

class TestPaymentEvidenceUI(TestCase):
    @skipUnless(shutil.which("node"),"Node.js required")
    def test_explicit_one_scoped_read(self):
        path=Path(__file__).parent/"js"/"procurement-payment-evidence.test.mjs"
        result=subprocess.run(["node","--test",str(path)],capture_output=True,text=True,timeout=20)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
