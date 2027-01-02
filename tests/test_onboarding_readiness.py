"""#53: local first-value checklist, not live authentication or data completeness."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import AccessDenied, Feature
from database.models import Plan
from database.repository import UserScope
from tests.base import A, B, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


class TestOnboardingReadiness(Base):
    def setUp(self):
        super().setUp()
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.repo = self.repo
        self.service.config = self.config
        self.service._ctx = self.perms.authorize_basic
        # No upstream client or manager installed in this fixture; no live requests.
        self.service.miniapp_refresh_dashboard_balance = None

    def readiness(self, actor=A):
        return self.service.miniapp_dashboard(actor)["onboarding_readiness"]

    def test_no_shop_no_subscription_and_disabled_is_not_missing(self):
        self.assertEqual(self.readiness(), {"version": 1, "connection_id": None,
            "connection": "missing", "catalog_access": "no_subscription", "first_snapshot": "unknown"})
        self.give(A, Plan.START)
        self.assertEqual(self.readiness()["catalog_access"], "allowed")
        cid = self.scope(A).add_connection("test-ref", 3).id
        self.assertEqual(self.readiness()["connection"], "pending")
        self.scope(A).set_connection_status(cid, "active")
        self.assertEqual(self.readiness()["connection"], "unverified")
        self.scope(A).set_connection_status(cid, "disabled")
        self.assertEqual(self.readiness()["connection"], "disabled")
        self.assertIsNone(self.readiness()["connection_id"])

    def test_first_value_scoped_and_not_moved_when_switching(self):
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        a1 = self.connect_test_account(A, "a1-private")
        a2 = self.connect_test_account(A, "a2-private")
        b1 = self.connect_test_account(B, "b1-private")
        self.scope(A).bind(a1).save_item_metric_snapshots([{"id": "private-item"}])
        self.scope(B).bind(b1).save_item_metric_snapshots([{"id": "foreign"}])
        self.scope(A).set_active_connection(a1)
        result = self.readiness()
        self.assertEqual(result["first_snapshot"], "observed")
        self.assertEqual(result["connection"], "recorded")
        self.assertNotIn("private", str(result))
        self.assertNotIn("test-secret", str(result))
        self.scope(A).set_active_connection(a2)
        self.assertEqual(self.readiness()["connection_id"], a2)
        self.assertEqual(self.readiness()["first_snapshot"], "unknown")
        self.scope(A).set_active_connection(a1)
        for status in ("auth_failed", "error", "pending"):
            self.scope(A).set_connection_status(a1, status)
            self.assertEqual(self.readiness()["connection"], status)
            self.assertEqual(self.readiness()["first_snapshot"], "unknown")

    def test_entitlement_rechecked_and_team_denied(self):
        self.give(A, Plan.START)
        cid = self.connect_test_account(A, "own")
        self.scope(A).bind(cid).save_item_metric_snapshots([{"id": "own"}])
        original = self.perms.authorize
        def authorize(actor, feature, **kwargs):
            if feature == Feature.ITEMS_LIST:
                raise AccessDenied("feature_disabled", "disabled")
            return original(actor, feature, **kwargs)
        with patch.object(self.perms, "authorize", side_effect=authorize):
            result = self.readiness()
            self.assertEqual(result["catalog_access"], "disabled")
            self.assertEqual(result["first_snapshot"], "unknown")
        for actor, role in ((771001, "operator"), (771002, "analyst")):
            self.scope(A).team_member_add(actor, role)
            self.accept_team_invite(actor)
            self.assertIsNone(self.readiness(actor))
        self.now = self.now.replace(year=self.now.year + 1)
        self.assertEqual(self.readiness()["catalog_access"], "no_subscription")
        self.assertEqual(self.readiness()["first_snapshot"], "unknown")

    def test_switch_or_revocation_during_read_discards_projection(self):
        self.give(A, Plan.START)
        a1 = self.connect_test_account(A, "a1")
        a2 = self.connect_test_account(A, "a2")
        self.scope(A).set_active_connection(a1)
        ctx = self.perms.authorize_basic(A)
        original = UserScope.latest_metric_totals
        def switch(scope):
            result = original(scope)
            self.scope(A).set_active_connection(a2)
            return result
        with patch.object(UserScope, "latest_metric_totals", switch):
            self.assertIsNone(self.service._miniapp_onboarding_readiness(A, ctx))
        self.scope(A).set_active_connection(a1)
        ctx = self.perms.authorize_basic(A)
        def revoke(scope):
            result = original(scope)
            self.scope(A).set_connection_status(a1, "auth_failed")
            return result
        with patch.object(UserScope, "latest_metric_totals", revoke):
            self.assertIsNone(self.service._miniapp_onboarding_readiness(A, ctx))

    def test_future_or_unparseable_batch_is_unknown(self):
        self.give(A, Plan.START)
        self.connect_test_account(A, "a1")
        ctx = self.perms.authorize_basic(A)
        for stamp in ("bad", "2027-01-01T00:00:00+00:00", "2026-12-01T00:00:00"):
            with self.subTest(stamp=stamp), patch.object(UserScope, "latest_metric_totals",
                    return_value={"items": 1, "collected_at": stamp}):
                self.assertEqual(self.service._miniapp_onboarding_readiness(A, ctx)["first_snapshot"], "unknown")

    def test_signed_bootstrap_uses_actual_actor(self):
        self.give(A, Plan.START)
        cid = self.connect_test_account(A, "own")
        self.scope(A).bind(cid).save_item_metric_snapshots([{"id": "private-item"}])
        async def run():
            config = replace(self.config, telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600)
            async with TestClient(TestServer(create_app(config, self.service))) as client:
                for actor, expected in ((A, "observed"), (B, "unknown")):
                    headers = {"Authorization": "tma " + signed_init_data(actor)}
                    response = await client.get("/api/bootstrap", headers=headers)
                    self.assertEqual(response.status, 200)
                    self.assertIn("no-store", response.headers["Cache-Control"])
                    projection = (await response.json())["dashboard"]["onboarding_readiness"]
                    self.assertEqual(projection["first_snapshot"], expected)
                    self.assertEqual(projection["connection_id"], cid if actor == A else None)
                self.assertGreaterEqual((await client.get("/api/bootstrap")).status, 400)
        asyncio.run(run())
