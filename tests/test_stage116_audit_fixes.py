from __future__ import annotations

import asyncio
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from bot.service import BotService
from core.permissions import AccessDenied, Feature
from modules.operations_health import OperationsHealthService
from playerok.listener import ListenerManager
from database.models import Plan
from tests.base import A, Base


class TestStage116TeamAccessGuards(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.connection_a = self.connect_test_account(A, "stage116-team-a")
        self.connection_b = self.connect_test_account(A, "stage116-team-b")
        owner = self.perms.authorize(A, Feature.SALES_STATS).for_connection(self.connection_a)
        owner.scope.team_member_add(771116, "analyst")
        owner.scope.team_member_add(771117, "operator")
        self.accept_team_invite(771116)
        self.accept_team_invite(771117)

        self.service = object.__new__(BotService)
        self.service.users = self.users
        self.service.perms = self.perms
        self.service.repo = self.repo
        self.service.config = self.config

    def test_analyst_cannot_switch_or_disconnect_playerok_accounts(self):
        before = self.repo.active_connection_id(self.repo.find_user_by_telegram_id(A).id)
        switch_reply = self.service.account_switch(771116, str(self.connection_b))
        off_reply = self.service.account_off_ask(771116, str(self.connection_a))

        self.assertIn("только владельцу магазина", switch_reply.text)
        self.assertIn("только владельцу магазина", off_reply.text)
        off_result = asyncio.run(self.service.account_off(771116, str(self.connection_a)))
        self.assertIn("только владельцу магазина", off_result.text)
        self.assertEqual(self.repo.active_connection_id(self.repo.find_user_by_telegram_id(A).id), before)
        self.assertIsNotNone(self.scope(A).get_connection(self.connection_a))

        with self.assertRaises(AccessDenied) as denied:
            self.service.miniapp_switch_connection(771116, self.connection_b)
        self.assertEqual(denied.exception.code, "team_role_restricted")

        disconnect_reply = asyncio.run(self.service.disconnect(771116))
        self.assertIn("только владельцу магазина", disconnect_reply.text)
        self.assertIsNotNone(self.scope(A).get_connection(self.connection_a))

    def test_analyst_cannot_add_or_reauthorize_playerok_account(self):
        reply = self.service.connect_begin(771116)
        self.assertIn("только владельцу магазина", reply.text)

        self.service._login = {
            771116: SimpleNamespace(
                reauth_id=None, expires=self.repo.clock() + timedelta(minutes=5),
            )
        }
        input_reply = asyncio.run(self.service.connect_input(771116, "plk_invalid"))
        self.assertIn("только владельцу магазина", input_reply.text)
        self.assertNotIn(771116, self.service._login)

    def test_analyst_cannot_read_wallet_profile_or_transaction_history(self):
        ctx = self.perms.authorize(771116, Feature.SALES_STATS)

        class Client:
            async def get_account_snapshot(self):
                raise AssertionError("analyst must not read the seller profile")

            async def get_balance(self):
                raise AssertionError("analyst must not read the wallet balance")

            async def list_transactions(self, **_kwargs):
                raise AssertionError("analyst must not read wallet transactions")

        api_calls = []

        async def api(_telegram_id, _feature):
            api_calls.append((_telegram_id, _feature))
            return ctx, self.connection_a, Client()

        self.service._api = api
        with self.assertRaises(AccessDenied) as account_denied:
            asyncio.run(self.service.miniapp_seller_account(771116))
        with self.assertRaises(AccessDenied) as transactions_denied:
            asyncio.run(self.service.miniapp_seller_transactions(771116))
        self.assertEqual(account_denied.exception.code, "team_role_restricted")
        self.assertEqual(transactions_denied.exception.code, "team_role_restricted")
        self.assertEqual(api_calls, [])

    def test_analyst_dashboard_does_not_disclose_subscription_or_account_management_data(self):
        result = self.service.miniapp_dashboard(771116)
        self.assertIsNone(result["plan"])
        self.assertIsNone(result["subscription_expires_at"])
        self.assertEqual(result["connections"], [])
        self.assertEqual(result["active_connection_status"], "not_available")
        self.assertIn("sales", result)

    def test_analyst_cannot_change_shared_statistics_settings(self):
        scope = self.scope(A)
        before = scope.get_settings()
        stats_reply = self.service.set_stats_visible(771116, False)
        timezone_reply = self.service.set_timezone(771116, "Europe/Moscow")
        after = scope.get_settings()

        self.assertIn("только владельцу магазина и оператору", stats_reply.text)
        self.assertIn("только владелец или оператор", timezone_reply.text)
        self.assertEqual(after.get("stats_visible", True), before.get("stats_visible", True))
        self.assertEqual(after.get("stats_timezone"), before.get("stats_timezone"))

    def test_operator_cannot_change_owner_global_connection_state(self):
        self.assertTrue(self.scope(A).set_active_connection(self.connection_a))
        with self.assertRaises(AccessDenied) as denied:
            self.service.miniapp_switch_connection(771117, self.connection_b)
        self.assertEqual(denied.exception.code, "team_role_restricted")
        for reply in (self.service.account_switch(771117, str(self.connection_b)),
                      self.service.account_off_ask(771117, str(self.connection_a)),
                      asyncio.run(self.service.account_off(771117, str(self.connection_a))),
                      asyncio.run(self.service.disconnect(771117)), self.service.connect_begin(771117)):
            self.assertIn("только владельцу магазина", reply.text)
        with self.assertRaises(AccessDenied):
            asyncio.run(self.service.submit_playerok_key(771117, "plk_fixture", self.connection_a))
        self.assertEqual(self.scope(A).connection_id, self.connection_a)
        dashboard = self.service.miniapp_dashboard(771117)
        self.assertFalse(dashboard["can_manage_connections"])
        self.assertEqual([row["id"] for row in dashboard["connections"]], [self.connection_a])
        self.assertFalse(self.service.accounts(771117).menu)
        self.assertTrue(self.service.miniapp_dashboard(A)["can_manage_connections"])
        self.assertEqual(self.service.miniapp_switch_connection(A, self.connection_b)["active_connection_id"], self.connection_b)

    def test_diagnostics_requires_operations_health_feature(self):
        self.service.operations_health = OperationsHealthService(self.repo)

        async def denied_snapshot(*_args, **_kwargs):
            return await self.service.miniapp_diagnostics(998877)

        self.users.register(998877)  # пользователь без тарифа
        with self.assertRaises(AccessDenied) as denied:
            asyncio.run(denied_snapshot())
        self.assertEqual(denied.exception.code, "no_subscription")

    def test_analyst_can_use_diagnostics_when_feature_is_included(self):
        self.service.operations_health = OperationsHealthService(self.repo)
        result = asyncio.run(self.service.miniapp_diagnostics(771116))
        self.assertEqual(result["source"], "local_database")
        self.assertTrue(result["checks"])


class TestStage116ReviewResume(Base):
    def test_review_sync_uses_total_count_when_has_next_page_is_false(self):
        self.give(A, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "stage116-review-total-count")
        ctx = self.perms.authorize(A, Feature.SALES_STATS).for_connection(connection_id)
        listener = object.__new__(ListenerManager)
        listener.perms = self.perms

        async def sleep(seconds: float):
            if seconds > 1:
                raise asyncio.CancelledError

        listener._sleep = sleep
        pages = {
            None: (0, 24, "cursor-1"),
            "cursor-1": (24, 24, "cursor-2"),
            "cursor-2": (48, 24, "cursor-3"),
            "cursor-3": (72, 8, None),
        }
        calls = []

        class Client:
            async def list_my_reviews(self, cursor=None, first=24):
                calls.append(cursor)
                start, count, next_cursor = pages[cursor]
                return {
                    "items": [{"id": f"review-{i}", "rating": 5, "text": "ok"}
                              for i in range(start, start + count)],
                    "has_next": False,
                    "end_cursor": next_cursor,
                    "total": 80,
                }

        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(listener._sync_seller_reviews_loop(ctx, Client(), connection_id))

        self.assertEqual(calls, [None, "cursor-1", "cursor-2", "cursor-3"])
        self.assertEqual(ctx.scope.seller_review_count(), 80)
        completed = ctx.scope.get_settings()
        self.assertIs(completed.get("seller_review_sync_partial"), False)
        self.assertIsNone(completed.get("seller_review_sync_cursor"))
        self.assertIsNotNone(completed.get("seller_review_sync_at"))

    def test_review_sync_follows_full_page_cursor_when_total_count_is_missing(self):
        self.give(A, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "stage116-review-no-total")
        ctx = self.perms.authorize(A, Feature.SALES_STATS).for_connection(connection_id)
        listener = object.__new__(ListenerManager)
        listener.perms = self.perms

        async def sleep(seconds: float):
            if seconds > 1:
                raise asyncio.CancelledError

        listener._sleep = sleep
        calls = []

        class Client:
            async def list_my_reviews(self, cursor=None, first=24):
                calls.append(cursor)
                if cursor is None:
                    return {
                        "items": [{"id": f"review-{i}", "rating": 5} for i in range(24)],
                        "has_next": False, "end_cursor": "cursor-1",
                    }
                return {
                    "items": [{"id": f"review-{i}", "rating": 4} for i in range(24, 27)],
                    "has_next": False, "end_cursor": None,
                }

        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(listener._sync_seller_reviews_loop(ctx, Client(), connection_id))

        self.assertEqual(calls, [None, "cursor-1"])
        self.assertEqual(ctx.scope.seller_review_count(), 27)
        completed = ctx.scope.get_settings()
        self.assertIs(completed.get("seller_review_sync_partial"), False)
        self.assertIsNone(completed.get("seller_review_sync_cursor"))
        self.assertIsNotNone(completed.get("seller_review_sync_at"))

    def test_review_sync_resumes_after_page_limit_instead_of_restarting_at_head(self):
        self.give(A, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "stage116-review-resume")
        ctx = self.perms.authorize(A, Feature.SALES_STATS).for_connection(connection_id)

        async def sleep(seconds: float):
            if seconds > 1:
                raise asyncio.CancelledError

        listener = object.__new__(ListenerManager)
        listener.perms = self.perms
        listener._sleep = sleep

        first_seen: list[str | None] = []

        class FirstClient:
            async def list_my_reviews(self, cursor=None, first=24):
                first_seen.append(cursor)
                page_number = len(first_seen)
                return {
                    "items": [{"id": f"review-{page_number}", "rating": 5, "text": "ok"}],
                    "has_next": True,
                    "end_cursor": f"cursor-{page_number}",
                }

        with patch("playerok.listener.SELLER_REVIEW_SYNC_MAX_PAGES", 2):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(listener._sync_seller_reviews_loop(ctx, FirstClient(), connection_id))

        partial = ctx.scope.get_settings()
        self.assertEqual(first_seen, [None, "cursor-1"])
        self.assertEqual(partial.get("seller_review_sync_cursor"), "cursor-2")
        self.assertIs(partial.get("seller_review_sync_partial"), True)
        self.assertEqual(ctx.scope.seller_review_count(), 2)

        resumed_seen: list[str | None] = []

        class ResumedClient:
            async def list_my_reviews(self, cursor=None, first=24):
                resumed_seen.append(cursor)
                return {
                    "items": [{"id": "review-3", "rating": 4, "text": "ok"}],
                    "has_next": False,
                    "end_cursor": None,
                }

        with patch("playerok.listener.SELLER_REVIEW_SYNC_MAX_PAGES", 2):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(listener._sync_seller_reviews_loop(ctx, ResumedClient(), connection_id))

        completed = ctx.scope.get_settings()
        self.assertEqual(resumed_seen, ["cursor-2"])
        self.assertIsNone(completed.get("seller_review_sync_cursor"))
        self.assertIs(completed.get("seller_review_sync_partial"), False)
        self.assertEqual(ctx.scope.seller_review_count(), 3)
        self.assertIsNotNone(completed.get("seller_review_sync_at"))


if __name__ == "__main__":
    unittest.main()