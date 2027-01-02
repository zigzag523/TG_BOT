"""Offline read-only #45 worklist; local insertion time is not payment time."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import AccessDenied
from database.models import Plan
from database.repository import UserScope, iso
from playerok.listener import ingest_deal
from tests.base import A, B, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


class ObservedWorklistTests(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)
        self.give(B, Plan.PRO)
        self.one = self.connect_test_account(A, "worklist-one")
        self.two = self.connect_test_account(A, "worklist-two")
        self.foreign = self.connect_test_account(B, "worklist-other")
        self.a = self.scope(A).bind(self.one)
        self.service = object.__new__(BotService)
        self.service.perms = self.perms

    def read(self, cid=None, actor=A):
        return asyncio.run(self.service.miniapp_observed_deal_worklist(actor, self.one if cid is None else cid))

    def test_groups_local_insert_order_and_unknown_payment_provenance(self):
        first_seen = iso(self.now)
        ingest_deal(self.a, {"id": "fallback", "direction": "OUT", "status": "PAID",
                            "completed_at": "2026-11-01T00:00:00Z",
                            "item_name": "Fallback", "buyer_id": "secret-buyer", "item_price": 100})
        self.now += timedelta(minutes=2)
        ingest_deal(self.a, {"id": "explicit", "direction": "OUT", "status": "PAID",
                            "paid_at": "2026-11-01T00:00:00Z", "item_name": "Explicit"})
        self.a.record_deal("sent", "SENT", "Sent")
        self.a.record_deal("done", "CONFIRMED", "Done")
        self.scope(A).bind(self.two).record_deal("fallback", "PAID", "Other store")
        self.scope(B).bind(self.foreign).record_deal("fallback", "PAID", "Other owner")
        self.scope(A).set_active_connection(self.two)
        data = self.read()
        self.assertEqual(data["coverage"], "local_history_unknown")
        self.assertEqual(data["payment_time"], "unknown")
        self.assertEqual(data["deadline"], "unknown")
        paid, sent = data["groups"]
        self.assertEqual([r["deal_id"] for r in paid["items"]], ["fallback", "explicit"])
        self.assertEqual(paid["items"][0]["first_recorded_at"], first_seen)
        self.assertEqual([r["deal_id"] for r in sent["items"]], ["sent"])
        self.assertEqual(paid["local_count"], 2)
        self.assertEqual(set(paid["items"][0]), {"deal_id", "item_name", "first_recorded_at"})
        self.assertNotIn("secret-buyer", str(data))
        self.assertEqual(self.scope(A).connection_id, self.two)
        self.assertEqual(self.read(self.two)["groups"][0]["items"][0]["item_name"], "Other store")

    def test_status_transitions_and_bounded_coverage(self):
        self.a.record_deal("moving", "PAID", "Moving")
        self.a.record_deal("moving", "SENT", "Moving")
        self.a.record_deal("moving", "PAID", "Moving")
        for n in range(35):
            self.a.record_deal(f"p-{n}", "PAID", "Paid")
            self.a.record_deal(f"s-{n}", "SENT", "Sent")
        data = self.read()
        paid, sent = data["groups"]
        self.assertEqual((paid["local_count"], paid["shown_count"], paid["truncated"]), (35, 30, True))
        self.assertEqual((sent["local_count"], sent["shown_count"], sent["truncated"]), (36, 30, True))
        self.assertEqual(sent["items"][0]["deal_id"], "moving")
        self.a.record_deal("moving", "CONFIRMED", "Moving")
        self.assertEqual(self.read()["groups"][1]["local_count"], 35)

    def test_empty_and_invalid_local_timestamp_remain_unknown(self):
        self.assertEqual([g["local_count"] for g in self.read()["groups"]], [0, 0])
        self.a.record_deal("future", "PAID", "Future")
        self.a.record_deal("invalid", "PAID", "Invalid")
        with self.db.tx() as c:
            c.execute("UPDATE deals SET created_at=? WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                      (iso(self.now + timedelta(seconds=5)), self.a.user_id, self.one, "future"))
            c.execute("UPDATE deals SET created_at=? WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                      ("not-a-date", self.a.user_id, self.one, "invalid"))
        self.assertEqual([r["first_recorded_at"] for r in self.read()["groups"][0]["items"]], [None, None])

    def test_scope_and_current_permissions(self):
        for cid in (0, True, "1", 2**63):
            with self.subTest(cid=cid), self.assertRaises(ValueError):
                self.read(cid)
        with self.assertRaises(AccessDenied):
            self.read(self.foreign)
        with self.assertRaises(AccessDenied):
            self.read(self.one, actor=B)
        actor = 818181
        self.scope(A).team_member_add(actor, "operator")
        self.accept_team_invite(actor)
        with self.assertRaises(AccessDenied):
            self.read(self.one, actor=actor)
        self.a.set_connection_status(self.one, "auth_failed")
        with self.assertRaises(AccessDenied):
            self.read()
        self.a.set_connection_status(self.one, "active")
        self.now += timedelta(days=31)
        with self.assertRaises(AccessDenied):
            self.read()

    def test_scope_identity_rechecked_after_local_read(self):
        original = UserScope.observed_deal_worklist
        def rotate(scope, **kwargs):
            result = original(scope, **kwargs)
            with self.db.tx() as c:
                c.execute("UPDATE playerok_connections SET encrypted_credentials_reference=? WHERE id=?",
                          ("rotated-ref", self.one))
            return result
        with patch.object(UserScope, "observed_deal_worklist", rotate), self.assertRaises(AccessDenied):
            self.read()
        def disable(scope, **kwargs):
            result = original(scope, **kwargs)
            self.a.set_connection_status(self.one, "disabled")
            return result
        with patch.object(UserScope, "observed_deal_worklist", disable), self.assertRaises(AccessDenied):
            self.read()

    def test_signed_http_and_dashboard_capability(self):
        self.service._ctx = self.perms.authorize_basic
        self.service.repo = self.repo
        self.service.config = self.config
        self.service._dashboard_metrics = lambda *_args: None
        self.assertTrue(self.service.miniapp_dashboard(A)["deal_worklist_available"])
        actor = 818182
        self.scope(A).team_member_add(actor, "analyst")
        self.accept_team_invite(actor)
        self.assertFalse(self.service.miniapp_dashboard(actor)["deal_worklist_available"])

        async def probe():
            async with TestClient(TestServer(create_app(replace(self.config, telegram_bot_token=TOKEN), self.service))) as client:
                path = f"/api/seller-tools/worklist?connection_id={self.one}"
                headers = {"Authorization": "tma " + signed_init_data(A)}
                response = await client.get(path, headers=headers)
                self.assertEqual(response.status, 200)
                self.assertIn("no-store", response.headers["Cache-Control"])
                self.assertEqual((await response.json())["connection_id"], self.one)
                self.assertEqual((await client.get(path)).status, 401)
                self.assertEqual((await client.get(path + "&connection_id=2", headers=headers)).status, 400)
                self.assertEqual((await client.get(path + "&telegram_id=2", headers=headers)).status, 400)
                self.assertEqual((await client.get(path, headers={"Authorization": "tma " + signed_init_data(B)})).status, 403)
        asyncio.run(probe())
