"""Owner reviewed support snapshot: allowlist, current grant and scope."""
from __future__ import annotations
import asyncio
from datetime import timedelta
from dataclasses import replace

from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from tests.test_miniapp_server import TOKEN, signed_init_data
from unittest.mock import patch

from bot.service import BotService
from core.permissions import AccessDenied
from database.models import Plan
from modules.support_snapshot import support_snapshot
from tests.base import A, B, Base


class TestSupportSnapshot(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.a1 = self.connect_test_account(A, "PRIVATE-ACCOUNT-ID")
        self.a2 = self.connect_test_account(A, "other-account")
        self.b1 = self.connect_test_account(B, "foreign-account")
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.repo = self.repo
        self.service.users = self.users
        self.service.config = self.config
        self.scope(A).set_active_connection(self.a1)

    def read(self, actor=A, cid=None):
        return asyncio.run(self.service.miniapp_support_snapshot(actor, self.a1 if cid is None else cid))

    def test_exact_allowlist_and_unique_nonsensitive_reference(self):
        self.scope(A).bind(self.a1).update_settings({
            "sales_sync": {"state":"done", "at":self.repo.now_iso(), "details":"PRIVATE-CREDENTIAL"},
            "seller_review_sync_error":"ClientRateLimited",
            "seller_transactions_cache":{"cached_at":self.repo.now_iso(), "items":[{"balance":123456789.12,"buyer":"PRIVATE-BUYER"}]},
            "balance":{"at":self.repo.now_iso(),"frozen":727272},
        })
        before = self.scope(A).get_settings()
        packet = self.read()
        copy = self.read()["text"]
        self.assertIn("deals: fresh", packet["text"])
        self.assertIn("reviews: blocked; error=rate_limited", packet["text"])
        self.assertNotEqual(packet["text"], copy)
        for secret in ("PRIVATE-ACCOUNT-ID", "PRIVATE-CREDENTIAL", "PRIVATE-BUYER", "123456789", "727272",
                       "test-secret-ref"):
            self.assertNotIn(secret, packet["text"])
        self.assertEqual(before,self.scope(A).get_settings())
        pure = support_snapshot(self.now, "SECRET", "SECRET", [
            {"domain":"catalog","status":"SECRET","error":"SECRET","last_success":"SECRET",
             "data":{"path":"/secret/file","id":"PRIVATE-BUYER"}},
            {"domain":"PRIVATE-BUYER","status":"fresh"},
        ], "/secret/config")
        self.assertNotIn("SECRET",pure)
        self.assertNotIn("/secret",pure)
        self.assertNotIn("PRIVATE-BUYER",pure)
        self.assertIn("catalog: unknown",pure)

    def test_owner_role_and_active_shop_required(self):
        operator = 970123
        self.scope(A).team_member_add(operator, "operator")
        self.accept_team_invite(operator)
        with self.assertRaises(AccessDenied): self.read(operator)
        with self.assertRaises(AccessDenied): self.read(B,self.a1)
        with self.assertRaises(AccessDenied): self.read(A,self.a2)
        self.assertTrue(self.service.miniapp_dashboard(A)["support_snapshot_available"])
        self.assertFalse(self.service.miniapp_dashboard(operator)["support_snapshot_available"])
        self.now += timedelta(days=31)
        with self.assertRaises(AccessDenied): self.read()

    def test_auth_failed_is_not_falsely_reported_as_live(self):
        self.scope(A).set_connection_status(self.a1,"auth_failed")
        # The store retains its prior verified account identifier.
        text = self.read()["text"]
        self.assertIn("local_connection_state: auth_failed", text)
        self.assertIn("catalog: blocked",text)
        self.assertIn("not live verification",text)

    def test_scope_change_while_building_snapshot_rejects(self):
        original=self.service._dashboard_data_coverage
        def switch(*args):
            result=original(*args)
            self.scope(A).set_active_connection(self.a2)
            return result
        with patch.object(self.service,"_dashboard_data_coverage",side_effect=switch):
            with self.assertRaises(AccessDenied): self.read()

    def test_signed_support_route_and_no_raw_ids_in_copy(self):
        async def run():
            config = replace(self.config, telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600)
            async with TestClient(TestServer(create_app(config, self.service))) as client:
                path = f"/api/diagnostics/support?connection_id={self.a1}"
                headers = {"Authorization": "tma " + signed_init_data(A)}
                good = await client.get(path, headers=headers)
                self.assertEqual(good.status, 200)
                self.assertNotIn("PRIVATE-ACCOUNT-ID", (await good.json())["text"])
                self.assertEqual((await client.get(path, headers={
                    "Authorization":"tma " + signed_init_data(B)})).status,403)
                self.assertEqual((await client.get(path+"&connection_id=2",headers=headers)).status,400)
                self.assertGreaterEqual((await client.get(path)).status,400)
        asyncio.run(run())
