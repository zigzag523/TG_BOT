"""Bounded exact scoped SKU review journal; never a market operation or inference."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from core.permissions import Feature, AccessDenied
from database.models import Plan
from tests.base import A,B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN,signed_init_data


class SkuReviewJournalTests(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"shop-one")
        self.other=self.connect_test_account(A,"shop-two")
        self.foreign=self.connect_test_account(B,"shop-foreign")
        self.scope_a=self.scope(A).bind(self.cid);self.scope_a.set_active_connection(self.cid)
        self.entry={"item_id":"same-id","kind":"cost","due_on":"2026-12-15"}
        self.svc._api=AsyncMock(side_effect=AssertionError("no external calls"))
        self.cache(self.scope_a,raw=True)

    def cache(self,scope,price=100,status="APPROVED",*,raw=False,item_id="same-id"):
        self.now+=timedelta(seconds=2)
        row={"id":item_id,"name":"private item name","price":price,"status":status}
        scope.items_cache_upsert([row])
        if raw:scope.save_item_metric_snapshots([row])

    def read(self,actor=A,cid=None):
        return asyncio.run(self.svc.miniapp_sku_journal(actor,self.cid if cid is None else cid))

    def change(self,operation="create",entry=None,slot=1,revision=0,actor=A,cid=None,stamp=None):
        if stamp is None:stamp=self.read(actor,cid)["snapshot_stamp"]
        return asyncio.run(self.svc.miniapp_sku_journal_set(actor,self.cid if cid is None else cid,
            {"slot":slot,"revision":revision,"operation":operation,"entry":entry,"snapshot_stamp":stamp}))

    def count(self):
        with self.db.tx(write=False) as c:return c.execute("SELECT COUNT(*) FROM sku_review_journal").fetchone()[0]

    def test_baseline_followup_review_and_clear_not_execution(self):
        self.assertEqual(len(self.read()["slots"]),20)
        first=self.change(entry=self.entry)["slots"][0]
        self.assertEqual(first["revision"],1)
        self.assertEqual(first["entry"]["state"],"planned")
        self.assertEqual(first["entry"]["baseline"]["price"],100)
        self.assertIsNone(first["entry"]["followup"])
        baseline=first["entry"]["baseline"]
        reviewed=self.change("review",revision=1)["slots"][0]
        self.assertEqual(reviewed["entry"]["state"],"reviewed")
        self.assertIsNone(reviewed["entry"]["followup"])
        self.assertEqual(reviewed["revision"],2)
        self.cache(self.scope_a,90,"EXPIRED",raw=True)
        newer=self.change("review",revision=2)["slots"][0]
        self.assertEqual(newer["entry"]["baseline"],baseline)
        self.assertEqual(newer["entry"]["followup"]["price"],90)
        self.assertGreater(newer["entry"]["followup"]["at"],baseline["at"])
        self.assertEqual(newer["revision"],3)
        self.assertEqual(self.change("review",revision=3)["slots"][0],newer)
        self.assertEqual(self.change("clear",revision=3)["slots"][0],{"slot":1,"revision":4,"entry":None})
        self.assertEqual(self.count(),1)
        self.svc._api.assert_not_awaited()

    def test_legacy_or_conflicting_raw_unknown_no_live_owner_claim(self):
        # Last verified connection time is earlier than new cache, but newer
        # than legacy raw snapshot. The exact cache is eligible, baseline unknown.
        with self.db.tx() as c:
            c.execute("UPDATE item_metric_snapshots SET collected_at='2026-11-01T00:00:00Z' "
                      "WHERE user_id=? AND connection_id=?",(self.scope_a.user_id,self.cid))
        value=self.change(entry=self.entry)["slots"][0]
        self.assertIsNone(value["entry"]["baseline"])
        self.cache(self.scope_a,80,"APPROVED",raw=True)
        self.assertIsNone(self.change("review",revision=1)["slots"][0]["entry"]["followup"])
        self.cache(self.scope_a,90,"APPROVED",raw=True,item_id="conflict")
        self.scope_a.save_item_metric_snapshots([{"id":"conflict","price":70,"status":"APPROVED"}])
        compared=self.change(entry={**self.entry,"item_id":"conflict"},slot=2)["slots"][1]["entry"]["baseline"]
        self.assertEqual(compared["status"],"APPROVED")
        self.assertIsNone(compared["price"])
        self.svc._api.assert_not_awaited()

    def test_invalid_unknown_and_duplicate_item_task(self):
        for change in ({"item_id":"bad id"},{"item_id":"same-id "},{"item_id":"missing"},
                       {"kind":"buy"},{"due_on":"2026-02-30"},{"due_on":"2026-11-30"}):
            with self.subTest(change=change),self.assertRaises(ValueError):
                self.change(entry={**self.entry,**change})
        self.assertEqual(self.count(),0)
        self.change(entry=self.entry)
        with self.assertRaisesRegex(ValueError,"duplicate_sku_review"):
            self.change(entry=self.entry,slot=2)
        with self.assertRaisesRegex(ValueError,"stale_sku_review"):
            self.change("clear",revision=0)
        self.assertEqual(self.count(),1)

    def test_cross_store_same_id_and_stale_account_ref(self):
        self.change(entry=self.entry)
        self.cache(self.scope_a.bind(self.other),200,raw=True)
        with self.assertRaises(PermissionError): self.read(cid=self.other)
        with self.assertRaises(PermissionError): self.read(B,self.cid)
        self.scope_a.set_active_connection(self.other)
        self.assertIsNone(self.read(cid=self.other)["slots"][0]["entry"])
        second=self.change(entry=self.entry,cid=self.other)["slots"][0]
        self.assertEqual(second["entry"]["baseline"]["price"],200)
        self.scope_a.set_active_connection(self.cid)
        self.assertEqual(self.read()["slots"][0]["entry"]["baseline"]["price"],100)
        old_stamp=self.read()["snapshot_stamp"]
        self.now+=timedelta(seconds=1)
        self.scope_a.set_connection_status(self.cid,"active","replacement")
        with self.assertRaises(PermissionError):self.change(entry=self.entry,slot=2,stamp=old_stamp)
        self.assertIsNone(self.read()["slots"][0]["entry"])
        with self.assertRaisesRegex(ValueError,"sku_cache_unverified"):
            self.change(entry=self.entry,slot=2)
        self.cache(self.scope_a,300,raw=True)
        self.assertEqual(self.change(entry=self.entry)["slots"][0]["entry"]["baseline"]["price"],300)
        self.svc._api.assert_not_awaited()

    def test_transaction_ref_grant_rechecked(self):
        stamp=self.read()["snapshot_stamp"]
        original=type(self.scope_a).sku_journal_set
        def rotate(scope,*args):
            old=scope.get_connection(self.cid).credentials_ref
            self.assertTrue(scope.replace_connection_credentials_ref(self.cid,old,"synthetic-new-ref",verified_id="shop-one"))
            return original(scope,*args)
        with patch.object(type(self.scope_a),"sku_journal_set",rotate),self.assertRaises(PermissionError):
            self.change(entry=self.entry,stamp=stamp)
        self.assertEqual(self.count(),0)
        self.cache(self.scope_a,raw=True)
        stamp=self.read()["snapshot_stamp"]
        def revoke(scope,*args):
            features=self.perms.authorize(A,Feature.SALES_STATS).enabled_features
            self.assertTrue(self.repo.set_subscription_features(self.scope_a.user_id,
                [f.value for f in features if f != Feature.ITEMS_LIST]))
            return original(scope,*args)
        with patch.object(type(self.scope_a),"sku_journal_set",revoke),self.assertRaises(PermissionError):
            self.change(entry=self.entry,stamp=stamp)
        self.assertEqual(self.count(),0)
        self.svc._api.assert_not_awaited()

    def test_concurrent_cas_and_team_denied(self):
        member=946522;self.assertTrue(self.scope_a.team_member_add(member,"operator"));self.accept_team_invite(member)
        with self.assertRaises(PermissionError):self.read(member)
        stamp=self.read()["snapshot_stamp"]
        def create(kind):
            try:return self.change(entry={**self.entry,"kind":kind},stamp=stamp)["slots"][0]["revision"]
            except ValueError as error:self.assertIn("stale_sku_review",str(error));return 0
        with ThreadPoolExecutor(2) as pool:result=list(pool.map(create,["cost","stock"]))
        self.assertEqual(sorted(result),[0,1])

    def test_signed_origin_exact_local_read_and_no_private_projection(self):
        cfg=replace(self.config,telegram_bot_token=TOKEN)
        async def scenario():
            async with TestClient(TestServer(create_app(cfg,self.svc))) as http:
                path=f"/api/seller/sku-review-journal?connection_id={self.cid}"
                auth={"Authorization":"tma "+signed_init_data(A)}
                headers={**auth,"Origin":str(http.make_url("/").origin())}
                get=await http.get(path,headers=auth)
                self.assertEqual(get.status,200);result=await get.json()
                body={"operation":"create","slot":1,"revision":0,"entry":self.entry,"snapshot_stamp":result["snapshot_stamp"]}
                self.assertGreaterEqual((await http.post(path,headers=auth,json=body)).status,400)
                self.assertGreaterEqual((await http.get(path)).status,400)
                response=await http.post(path,headers=headers,json=body)
                self.assertEqual(response.status,200)
                output=repr(await response.json())
                for private in ("private item name","test-secret-ref","shop-one","credentials_ref"):
                    self.assertNotIn(private,output)
        asyncio.run(scenario())
        self.svc._api.assert_not_awaited()

    def test_same_account_reverified_invalidates_old_snapshot_stamp(self):
        stamp=self.read()["snapshot_stamp"]
        self.now+=timedelta(seconds=3)
        self.scope_a.set_connection_status(self.cid,"active","shop-one")
        self.cache(self.scope_a,raw=True)
        with self.assertRaises(PermissionError):
            self.change(entry=self.entry,stamp=stamp)
        self.assertEqual(self.count(),0)
        self.assertEqual(self.change(entry=self.entry)["slots"][0]["entry"]["baseline"]["source"],
                         "local_raw_snapshot_v1")
