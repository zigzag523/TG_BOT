"""Signed normal route returns only presence flags; no supplier calls or ledger writes."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from aiohttp.test_utils import TestClient,TestServer

from bot.miniapp.server import create_app
from database.models import Plan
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
        self.rotate=False
        self.raw={"id":DEAL,"status":"PAID","direction":"OUT",
                  "item":{"__typename":"MyItem","id":ITEM},"user":{"id":"private-buyer"},
                  "chat":{"id":"private-chat"},"quantity":None,
                  "transaction":{"id":"private-tx","value":"80","operation":"SELL"}}
        async def execute(query,variables,operation_name=None,auth=False):
            self.assertTrue(auth);self.assertEqual(variables,{"id":DEAL})
            self.calls+=1
            if self.rotate:
                row=self.scope(A).get_connection(self.cid)
                self.scope(A).replace_connection_credentials_ref(self.cid,row.credentials_ref,"rotated",verified_id=ACCOUNT)
            return {"deal":self.raw}
        model=PlayerokClient(SimpleNamespace(graphql=SimpleNamespace(execute=execute)),None)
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
        self.raw["direction"]="IN"
        await self.post(status=400)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_procurement_identity_mappings").fetchone()[0],0)

    async def test_revoke_credential_during_read(self):
        self.rotate=True
        await self.post(status=400)
        self.assertEqual(self.calls,1)
