"""Read-only seller subscription schedule from recorded local periods (#54)."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import AccessDenied, Feature
from database.models import Plan
from database.repository import UserScope, iso
from tests.base import A, B, OWNER, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


class TestSubscriptionTimeline(Base):
    def setUp(self):
        super().setUp()
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.repo = self.repo
        self.service.config = self.config
        self.service.users = self.users
        self.service.miniapp_refresh_dashboard_balance = None

    def read(self, actor=A):
        return self.service.miniapp_dashboard(actor)["subscription_timeline"]

    def test_current_upgrade_remainder_and_lower_plan_queue(self):
        first = self.give(A, Plan.START, 30)
        self.now += timedelta(days=10)
        upgraded = self.give(A, Plan.ULTRA, 7)
        self.give(A, Plan.PRO, 4)
        before = self.scope(A).list_subscriptions()
        result = self.read()
        self.assertEqual(result["state"], "active")
        self.assertEqual(result["source"], "local_subscription_records")
        self.assertEqual(result["current"], {"plan":"ULTRA", "starts_at":upgraded.starts_at,
                                              "expires_at":upgraded.expires_at})
        self.assertEqual([p["plan"] for p in result["queued"]], ["START", "PRO"])
        self.assertEqual(result["queued"][0]["starts_at"], upgraded.expires_at)
        self.assertEqual(result["queued"][0]["expires_at"], iso(self.now + timedelta(days=27)))
        self.assertEqual(result["queued"][1]["starts_at"], result["queued"][0]["expires_at"])
        self.assertNotIn("license", str(result))
        self.assertEqual(self.scope(A).list_subscriptions(), before)
        self.now += timedelta(days=7)
        result = self.read()
        self.assertEqual(result["current"]["plan"], "START")
        self.assertEqual(len(result["queued"]), 1)

    def test_expiry_exact_boundary_and_gap_no_fake_renewal(self):
        active = self.give(A, Plan.PRO, 2)
        future = self.give(A, Plan.START, 2)
        with self.db.tx() as c:
            c.execute("UPDATE subscriptions SET status='cancelled' WHERE id=?", (active.id,))
        result = self.read()
        self.assertEqual(result["state"], "none")
        self.assertIsNone(result["current"])
        self.assertEqual(result["queued"][0]["starts_at"], future.starts_at)
        self.now += timedelta(days=2)
        self.assertEqual(self.read()["state"], "active")
        self.now += timedelta(days=2)
        result = self.read()
        self.assertEqual(result["state"], "none")
        self.assertEqual(result["queued"], [])
        self.assertFalse(result["has_more"])

    def test_bounded_queue_and_ordinary_seller_no_store(self):
        self.assertEqual(self.read()["state"], "none")
        user_id = self.scope(A).user_id
        self.repo.grant_subscription(user_id, Plan.START, 1)
        for _ in range(22):
            self.repo.grant_subscription(user_id, Plan.START, 1)
        result = self.read()
        self.assertEqual(len(result["queued"]), 20)
        self.assertTrue(result["has_more"])
        self.assertEqual(result["queued"][0]["starts_at"], result["current"]["expires_at"])
        self.assertEqual(self.read(B)["queued"], [])
        self.assertEqual(self.read(OWNER)["state"], "owner")

    def test_team_roles_hidden_blocked_actor_rejected(self):
        self.give(A, Plan.START)
        self.give(A, Plan.START)
        for actor, role in ((771541,"operator"), (771542,"analyst")):
            self.scope(A).team_member_add(actor, role)
            self.accept_team_invite(actor)
            self.assertIsNone(self.read(actor))
        self.repo.set_user_status(self.scope(A).user_id, "blocked")
        with self.assertRaises(AccessDenied):
            self.read()

    def test_entitlement_changes_keep_current_dashboard_features_truthful(self):
        self.give(A, Plan.PRO, 30)
        self.give(A, Plan.START, 30)
        self.repo.set_subscription_features(self.scope(A).user_id, [Feature.ITEMS_LIST.value])
        dashboard = self.service.miniapp_dashboard(A)
        self.assertEqual(dashboard["subscription_timeline"]["state"], "active")
        self.assertEqual(dashboard["features"], ["items_list"])
        self.assertEqual(dashboard["subscription_timeline"]["queued"][0]["plan"], "START")
        self.assertNotIn("features", dashboard["subscription_timeline"]["queued"][0])

    def test_change_during_read_and_conflicting_periods_fail_closed(self):
        sub = self.give(A, Plan.START, 10)
        ctx = self.perms.authorize_basic(A)
        original = UserScope.subscription_schedule

        def change(scope, as_of):
            result = original(scope, as_of)
            self.repo.set_subscription_features(scope.user_id, [])
            return result
        with patch.object(UserScope, "subscription_schedule", change):
            self.assertIsNone(self.service._miniapp_subscription_timeline(A, ctx, sub, self.now))
        self.repo.grant_subscription(self.scope(A).user_id, Plan.START, 10)
        ctx = self.perms.authorize_basic(A)
        sub = ctx.scope.current_subscription()
        conflicting = {"current":[{"plan":"START", "starts_at":sub.starts_at, "expires_at":sub.expires_at}],
                       "queued":[{"plan":"PRO", "starts_at":iso(self.now+timedelta(days=1)),
                                  "expires_at":iso(self.now+timedelta(days=2))}],"has_more":False}
        with patch.object(UserScope, "subscription_schedule", return_value=conflicting):
            result = self.service._miniapp_subscription_timeline(A, ctx, sub, self.now)
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(result["queued"], [])

    def test_signed_bootstrap_only_own_subscription_schedule(self):
        self.give(A, Plan.PRO, 10)
        self.give(A, Plan.START, 10)
        async def run():
            config = replace(self.config, telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600)
            async with TestClient(TestServer(create_app(config, self.service))) as client:
                for actor, expected in ((A,"active"), (B,"none")):
                    response = await client.get("/api/bootstrap", headers={
                        "Authorization":"tma " + signed_init_data(actor)})
                    self.assertEqual(response.status, 200)
                    self.assertIn("no-store", response.headers["Cache-Control"])
                    projection = (await response.json())["dashboard"]["subscription_timeline"]
                    self.assertEqual(projection["state"], expected)
                    self.assertEqual(len(projection["queued"]), 1 if actor == A else 0)
                self.assertGreaterEqual((await client.get("/api/bootstrap")).status, 400)
        asyncio.run(run())
