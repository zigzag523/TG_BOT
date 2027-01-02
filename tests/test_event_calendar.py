"""Manual calendar is local only: exact scope, safe references, revision CAS."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from core.permissions import Feature, AccessDenied
from database.models import Plan
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class EventCalendarTests(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        self.cid = self.connect_test_account(A, "shop-one")
        self.other = self.connect_test_account(A, "shop-two")
        self.foreign = self.connect_test_account(B, "shop-foreign")
        self.scope_a = self.scope(A).bind(self.cid)
        self.scope_a.set_active_connection(self.cid)
        self.event = {"title":"Public release", "category":"My game", "event_date":"2026-12-15",
                      "source_url":"https://example.com/events/release"}
        self.svc._api = AsyncMock(side_effect=AssertionError("no upstream"))

    def read(self, actor=A, cid=None):
        return asyncio.run(self.svc.miniapp_seller_calendar(actor,self.cid if cid is None else cid))

    def write(self, event, slot=1, revision=0, actor=A, cid=None, stamp=None):
        if stamp is None:
            stamp=self.read(actor,cid)["snapshot_stamp"]
        return asyncio.run(self.svc.miniapp_seller_calendar_set(actor,self.cid if cid is None else cid,
                               {"slot":slot,"revision":revision,"event":event,"snapshot_stamp":stamp}))

    def count(self):
        with self.db.tx(write=False) as c:
            return c.execute("SELECT COUNT(*) FROM seller_event_calendar").fetchone()[0]

    def test_durable_manual_create_edit_past_clear_no_demand(self):
        self.assertEqual(len(self.read()["slots"]),30)
        self.assertEqual(self.count(),0)
        first=self.write(self.event)["slots"][0]
        self.assertEqual(first["revision"],1)
        self.assertEqual(first["event"]["days_until"],14)
        self.assertEqual(first["event"]["source_status"],"seller_declared_unverified")
        self.assertIsNone(self.read()["forecast"])
        self.assertEqual(self.read()["slots"][0],first)
        edited=self.write({**self.event,"title":"Updated release"},revision=1)["slots"][0]
        self.assertEqual(edited["revision"],2)
        with self.assertRaisesRegex(ValueError,"stale_calendar_event"):
            self.write(self.event,revision=1)
        self.now += timedelta(days=16)
        self.assertEqual(self.read()["slots"][0]["event"]["relevance"],"past")
        cleared=self.write(None,revision=2)["slots"][0]
        self.assertEqual(cleared,{"slot":1,"revision":3,"event":None})
        self.assertEqual(self.read()["slots"][0],cleared)
        self.assertEqual(self.count(),1)
        self.svc._api.assert_not_awaited()

    def test_bounds_duplicate_noop_and_bad_source_no_write(self):
        invalid=(
            {"event_date":"2026-02-30"}, {"event_date":"2026-11-30"}, {"event_date":"2027-12-20"},
            {"event_date":"2026-12-10T12:00:00Z"}, {"source_url":"http://example.com"},
            {"source_url":"https://example.com?token=abc"}, {"source_url":"https://u:p@example.com/e"},
            {"source_url":"https://example.com/e#private"}, {"source_url":"https://127.0.0.1/event"},
            {"source_url":"https://example.local/a"}, {"source_url":"https://example.com:443"},
            {"source_url":"https://example.com/abc%20def"}, {"source_url":"https://example.com/a\nb"},
            {"source_url":"https://example.com/token/"+"x"*40}, {"source_url":"https://example.com/password"},
            {"title":"<script>"}, {"title":"API key abc"}, {"title":"x"*81},
            {"category":"secret"}, {"category":"\u202eunsafe"},
        )
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError): self.write({**self.event,**changes})
        for slot in (0,31,True):
            with self.assertRaises(ValueError): self.write(self.event,slot=slot)
        self.assertEqual(self.count(),0)
        self.write(self.event)
        with self.assertRaisesRegex(ValueError,"duplicate_calendar_event"):
            self.write(self.event,slot=2)
        self.assertEqual(self.write(self.event,revision=1)["slots"][0]["revision"],1)
        self.assertEqual(self.count(),1)
        self.svc._api.assert_not_awaited()

    def test_other_store_and_account_replacement_never_leak(self):
        self.write(self.event)
        for actor,cid in ((A,self.other),(A,self.foreign),(B,self.cid)):
            with self.assertRaises(PermissionError): self.read(actor,cid)
            with self.assertRaises(PermissionError): self.write(self.event,actor=actor,cid=cid)
        self.scope_a.set_active_connection(self.other)
        self.assertIsNone(self.read(cid=self.other)["slots"][0]["event"])
        self.write({**self.event,"title":"Other event"},cid=self.other)
        self.scope_a.set_active_connection(self.cid)
        self.assertEqual(self.read()["slots"][0]["event"]["title"],"Public release")
        old_stamp=self.read()["snapshot_stamp"]
        self.scope_a.set_connection_status(self.cid,"active","replacement")
        self.assertIsNone(self.read()["slots"][0]["event"])
        with self.assertRaises(PermissionError):
            self.write(self.event,slot=2,stamp=old_stamp)
        self.assertEqual(self.count(),2)
        self.svc._api.assert_not_awaited()

    def test_rechecks_selection_ref_and_grant_inside_write(self):
        original=type(self.scope_a).seller_calendar_set
        def switched(scope,*args):
            scope.set_active_connection(self.other)
            return original(scope,*args)
        with patch.object(type(self.scope_a),"seller_calendar_set",switched),self.assertRaises(PermissionError):
            self.write(self.event)
        self.scope_a.set_active_connection(self.cid)
        def rotated(scope,*args):
            old=scope.get_connection(self.cid).credentials_ref
            self.assertTrue(scope.replace_connection_credentials_ref(self.cid,old,"rotated-synthetic",verified_id="shop-one"))
            return original(scope,*args)
        with patch.object(type(self.scope_a),"seller_calendar_set",rotated),self.assertRaises(PermissionError):
            self.write(self.event)
        def revoked(scope,*args):
            self.assertTrue(self.repo.set_subscription_features(self.scope_a.user_id,[]))
            return original(scope,*args)
        with patch.object(type(self.scope_a),"seller_calendar_set",revoked),self.assertRaises(PermissionError):
            self.write(self.event)
        self.assertEqual(self.count(),0)
        self.svc._api.assert_not_awaited()

    def test_explicit_selection_and_visibility_required(self):
        self.scope_a.update_settings({"active_connection_id":None})
        with self.assertRaises(PermissionError): self.write(self.event)
        self.scope_a.set_active_connection(self.cid)
        self.scope_a.update_settings({"stats_visible":False})
        with self.assertRaises(PermissionError): self.read()
        with self.assertRaises(PermissionError): self.write(self.event)
        self.assertEqual(self.count(),0)

    def test_signed_origin_and_payload(self):
        config=replace(self.config,telegram_bot_token=TOKEN)
        async def scenario():
            async with TestClient(TestServer(create_app(config,self.svc))) as http:
                auth={"Authorization":"tma "+signed_init_data(A)}
                headers={**auth,"Origin":str(http.make_url("/").origin())}
                path=f"/api/seller/calendar?connection_id={self.cid}"
                snapshot=await (await http.get(path,headers=auth)).json()
                body={"slot":1,"revision":0,"event":self.event,"snapshot_stamp":snapshot["snapshot_stamp"]}
                self.assertGreaterEqual((await http.post(path,headers=auth,json=body)).status,400)
                self.assertGreaterEqual((await http.post(path,headers=headers,json={**body,"actor":B})).status,400)
                self.assertGreaterEqual((await http.get(path)).status,400)
                response=await http.post(path,headers=headers,json=body)
                self.assertEqual(response.status,200)
                result=await response.json()
                self.assertEqual(result["slots"][0]["revision"],1)
                self.assertNotIn("credentials_ref",repr(result))
                self.assertNotIn("test-secret-ref",repr(result))
                self.assertNotIn("shop-one",repr(result))
                self.assertEqual((await http.get(path,headers=auth)).status,200)
        asyncio.run(scenario())
        self.svc._api.assert_not_awaited()

    def test_operator_denied_and_concurrent_revision_cas(self):
        from concurrent.futures import ThreadPoolExecutor
        member=946512
        self.assertTrue(self.scope_a.team_member_add(member,"operator"))
        self.accept_team_invite(member)
        with self.assertRaises(PermissionError): self.read(member)
        initial=self.read()["snapshot_stamp"]
        def create(title):
            try:
                return self.write({**self.event,"title":title},stamp=initial)["slots"][0]["revision"]
            except ValueError as exc:
                self.assertIn("stale_calendar_event",str(exc))
                return 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            result=list(pool.map(create,["First event","Second event"]))
        self.assertEqual(sorted(result),[0,1])
        self.assertEqual(self.count(),1)
