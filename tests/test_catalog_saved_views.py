"""Offline tests of the #74 exact-store local preference API subset."""
from __future__ import annotations

import asyncio
from dataclasses import replace

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import AccessDenied
from database.models import Plan
from tests.base import A, B, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


class TestCatalogSavedViews(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.a1 = self.connect_test_account(A, "store-a1")
        self.a2 = self.connect_test_account(A, "store-a2")
        self.b1 = self.connect_test_account(B, "store-b1")
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        # No client or connections manager; any attempt to contact upstream fails.

    def read(self, actor=A, cid=None):
        return asyncio.run(self.service.miniapp_catalog_saved_views(actor, self.a1 if cid is None else cid))

    def payload(self, **kwargs):
        return {"version": 1, "slot": 1, "revision": 0, "status": "APPROVED",
                "favorites_only": True, **kwargs}

    def set(self, actor=A, cid=None, **kwargs):
        return asyncio.run(self.service.miniapp_catalog_saved_view_set(
            actor, self.a1 if cid is None else cid, self.payload(**kwargs)))

    def test_slots_create_edit_delete_and_stale_revision(self):
        self.assertEqual([r["revision"] for r in self.read()["slots"]], [0] * 5)
        saved = self.set()["saved"]
        self.assertEqual(saved, {"slot": 1, "revision": 1, "status": "APPROVED", "favorites_only": True})
        self.assertEqual(self.set(revision=1)["saved"], saved)
        self.assertEqual(self.set(revision=1, status="EXPIRED")["saved"]["revision"], 2)
        with self.assertRaisesRegex(ValueError, "stale_saved_view"):
            self.set(revision=1)
        deleted = self.set(revision=2, status=None, favorites_only=None)["saved"]
        self.assertEqual(deleted["revision"], 3)
        self.assertIsNone(deleted["status"])
        with self.assertRaisesRegex(ValueError, "stale_saved_view"):
            self.set()
        self.assertEqual(self.set(revision=3)["saved"]["revision"], 4)
        self.assertEqual(self.db.migrate(), [])
        self.assertEqual(self.db.integrity_problems(), [])

    def test_exact_scope_independent_of_active_store(self):
        self.set()
        self.set(cid=self.a2, status="SOLD")
        self.set(actor=B, cid=self.b1, status="DRAFT")
        self.scope(A).set_active_connection(self.a2)
        self.assertEqual(self.read()["slots"][0]["status"], "APPROVED")
        self.assertEqual(self.read(cid=self.a2)["slots"][0]["status"], "SOLD")
        self.assertEqual(self.read(actor=B, cid=self.b1)["slots"][0]["status"], "DRAFT")
        with self.assertRaises(PermissionError):
            self.read(actor=B, cid=self.a1)
        with self.assertRaises(PermissionError):
            self.set(actor=A, cid=self.b1)
        with self.assertRaises(PermissionError):
            self.scope(A).bind(None).catalog_saved_views(A)

    def test_connection_status_guard_and_data_not_moved(self):
        self.set()
        scope = self.scope(A)
        for status in ("pending", "error", "auth_failed", "disabled"):
            scope.set_connection_status(self.a1, status)
            with self.subTest(status=status):
                with self.assertRaises(PermissionError):
                    self.read()
                with self.assertRaises(PermissionError):
                    self.set(revision=1, status="SOLD")
        scope.set_connection_status(self.a1, "active")
        self.assertEqual(self.read()["slots"][0]["status"], "APPROVED")

    def test_validation_duplicate_and_bounded_slots(self):
        invalid = ({"slot": 0}, {"slot": 6}, {"slot": True}, {"status": "unknown"},
                   {"status": None}, {"favorites_only": 1}, {"revision": True},
                   {"version": 2}, {"search": "private"}, {"folder": "private"}, {"owner_id": 1})
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.set(**args)
        self.set()
        with self.assertRaisesRegex(ValueError, "duplicate_saved_view"):
            self.set(slot=2)
        for slot, status in enumerate(("DRAFT", "EXPIRED", "SOLD", "ALL"), start=2):
            self.set(slot=slot, status=status)
        self.assertEqual(len(self.read()["slots"]), 5)

    def test_no_subscription_and_no_verified_account(self):
        no_account = self.scope(A).add_connection("ref", 3)
        self.scope(A).set_connection_status(no_account.id, "active")
        with self.assertRaises(PermissionError):
            self.read(cid=no_account.id)
        self.now = self.now.replace(year=self.now.year + 1)
        with self.assertRaises(AccessDenied):
            self.read()
        with self.assertRaises(AccessDenied):
            self.set()

    def test_team_grants_not_assumed_and_blocked_owner(self):
        actor = 771234
        self.scope(A).team_member_add(actor, "analyst")
        self.accept_team_invite(actor)
        with self.assertRaises(AccessDenied):
            self.read(actor=actor)
        with self.assertRaises(AccessDenied):
            self.set(actor=actor)
        with self.assertRaises(PermissionError):
            self.scope(A).bind(self.a1).catalog_saved_views(actor)
        self.set()
        with self.db.tx() as c:
            c.execute("UPDATE users SET status='blocked' WHERE telegram_id=?", (A,))
        with self.assertRaises(AccessDenied):
            self.read()
        with self.assertRaises(AccessDenied):
            self.set(revision=1)

    def test_dashboard_advertises_views_only_for_verified_personal_seller(self):
        self.service._ctx = self.perms.authorize_basic
        self.service.repo = self.repo
        self.service.config = self.config
        self.service._dashboard_metrics = lambda *_args: None
        self.scope(A).set_active_connection(self.a1)
        self.assertTrue(self.service.miniapp_dashboard(A)["catalog_saved_views_available"])
        actor = 771235
        self.scope(A).team_member_add(actor, "operator")
        self.accept_team_invite(actor)
        self.assertFalse(self.service.miniapp_dashboard(actor)["catalog_saved_views_available"])
        self.scope(A).set_connection_status(self.a1, "pending")
        self.assertFalse(self.service.miniapp_dashboard(A)["catalog_saved_views_available"])

    def test_signed_http_route_and_current_authorization(self):
        async def run():
            config = replace(self.config, telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600)
            async with TestClient(TestServer(create_app(config, self.service))) as client:
                path = f"/api/items/saved-views?connection_id={self.a1}"
                headers = {"Authorization": "tma " + signed_init_data(A),
                           "Origin": str(client.make_url("/").origin())}
                response = await client.get(path, headers=headers)
                self.assertEqual(response.status, 200)
                self.assertIn("no-store", response.headers["Cache-Control"])
                r = await client.post(path, json=self.payload(), headers=headers)
                self.assertEqual(r.status, 200)
                self.assertEqual((await r.json())["saved"]["revision"], 1)
                self.assertEqual((await client.post(path, json=self.payload(), headers={
                    **headers, "Origin": "https://foreign.invalid"})).status, 403)
                self.assertEqual((await client.get(path, headers={
                    "Authorization": "tma " + signed_init_data(B)})).status, 403)
                self.assertEqual((await client.get(path + "&connection_id=2", headers=headers)).status, 400)
                self.assertEqual((await client.get(path + "&user_id=1", headers=headers)).status, 400)
                self.assertGreaterEqual((await client.get(path)).status, 400)
                self.scope(A).set_connection_status(self.a1, "disabled")
                self.assertEqual((await client.get(path, headers=headers)).status, 403)
        asyncio.run(run())
