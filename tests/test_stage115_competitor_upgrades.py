from __future__ import annotations

import asyncio
import unittest

from core.permissions import AccessDenied, Feature
from database.models import Plan
from modules.customer_delivery import CustomerDelivery
from playerok.listener import ListenerManager
from tests.base import A, B, Base


class TestStage115TeamAndReviewStorage(Base):
    def test_team_roles_resolve_to_owner_and_analyst_is_restricted(self):
        self.give(A, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "stage115-team")
        owner_ctx = self.perms.authorize(A, Feature.SALES_STATS).for_connection(connection_id)
        owner_user_id = owner_ctx.user_id

        owner_ctx.scope.team_member_add(771001, "operator")
        owner_ctx.scope.team_member_add(771002, "analyst")
        self.accept_team_invite(771001, owner_user_id)
        self.accept_team_invite(771002, owner_user_id)
        operator = self.perms.authorize(771001, Feature.EDIT_ITEMS)
        analyst = self.perms.authorize(771002, Feature.SALES_STATS)

        self.assertEqual(operator.user_id, owner_user_id)
        self.assertEqual(operator.team_role, "operator")
        self.assertEqual(operator.telegram_id, 771001)
        self.assertEqual(analyst.user_id, owner_user_id)
        self.assertEqual(analyst.team_role, "analyst")
        self.assertTrue(self.perms.allows(analyst, Feature.ITEMS_LIST))
        self.assertFalse(self.perms.allows(analyst, Feature.EDIT_ITEMS))
        with self.assertRaises(AccessDenied) as denied:
            self.perms.authorize(771002, Feature.EDIT_ITEMS)
        self.assertEqual(denied.exception.code, "team_role_restricted")

        owner_ctx.scope.team_member_remove(2)
        with self.assertRaises(AccessDenied) as removed:
            self.perms.authorize(771002, Feature.SALES_STATS)
        self.assertEqual(removed.exception.code, "unknown_user")

    def test_scoped_card_reviews_and_snapshot_isolation(self):
        from bot.service import BotService

        self.give(A, Plan.ULTRA)
        self.scope(A).update_settings({"seller_transactions_cache": {"items": ["unowned"]}})
        first = self.connect_test_account(A, "first")
        second = self.connect_test_account(A, "second")
        scope = self.scope(A).bind(first)
        other = scope.bind(second)
        for key in ("seller_reviews_cache", "seller_transactions_cache"):
            self.assertNotIn(key, scope.get_settings())
            scope.update_settings({key: {"items": ["first"]}})
            self.assertNotIn(key, other.get_settings())
        scope.record_deal("d", "CONFIRMED", "Same", 100, item_id="item")
        scope.record_deal("e", "CONFIRMED", "Same", 100, item_id="other")
        other.record_deal("d", "CONFIRMED", "Same", 100, item_id="item")
        row = {"id": "r", "rating": 5, "deal_id": "d", "status": "APPROVED", "text": "PRIVATE"}
        other.upsert_seller_reviews([dict(row, rating=1)])
        scope.upsert_seller_reviews([row, row, dict(row, id="bad", status="REJECTED", rating=2),
                                     dict(row, id="e", deal_id="e", rating=1)])
        service = object.__new__(BotService)
        service.perms = self.perms
        summary = asyncio.run(service.miniapp_item_testimonial_stats(A, "item"))
        self.assertEqual((summary["reviews_count"], summary["rating"]), (1, 5))
        self.assertTrue(summary["partial"])
        self.assertNotIn("PRIVATE", repr(summary))
        scope.upsert_seller_reviews([dict(row, status="REMOVED")])
        self.assertIsNone(scope.item_review_summary("item")["reviews_count"])
        self.assertIsNone(scope.bind(None).item_review_summary("item")["rating"])
        self.assertEqual(other.item_review_summary("item")["rating"], 1)

    def test_reviews_are_persistent_deduplicated_and_connection_scoped(self):
        self.give(A, Plan.ULTRA)
        first_connection = self.connect_test_account(A, "stage115-review-a")
        second_connection = self.connect_test_account(A, "stage115-review-b")
        first = self.perms.authorize(A, Feature.SALES_STATS).for_connection(first_connection).scope
        second = self.perms.authorize(A, Feature.SALES_STATS).for_connection(second_connection).scope

        self.assertEqual(first.upsert_seller_reviews([{
            "id": "review-1", "rating": 5, "text": "Отлично", "created_at": "2026-12-01T10:00:00Z"
        }]), 1)
        self.assertEqual(first.upsert_seller_reviews([{
            "id": "review-1", "rating": 4, "text": "Обновлённый текст"
        }]), 0)
        rows = first.list_seller_reviews()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["rating"], 4)
        self.assertEqual(rows[0]["text"], "Обновлённый текст")
        self.assertEqual(first.seller_review_count(), 1)
        self.assertEqual(second.seller_review_count(), 0)

    def test_listener_review_sync_persists_the_page_and_finishes_cursor(self):
        self.give(A, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "stage115-review-loop")
        ctx = self.perms.authorize(A, Feature.SALES_STATS).for_connection(connection_id)
        ctx.scope.update_settings({"seller_review_sync_cursor": "stale-old-cursor"})
        seen_cursors = []

        class ReviewClient:
            async def list_my_reviews(self, cursor=None, first=24):
                seen_cursors.append(cursor)
                return {"items": [{"id": "background-review", "rating": 5, "text": "Спасибо"}],
                        "has_next": False, "end_cursor": None, "total": 1}

        listener = object.__new__(ListenerManager)
        listener.perms = self.perms
        async def stop_after_one_cycle(_seconds):
            raise asyncio.CancelledError
        listener._sleep = stop_after_one_cycle
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(listener._sync_seller_reviews_loop(ctx, ReviewClient(), connection_id))
        self.assertEqual(ctx.scope.seller_review_count(), 1)
        self.assertEqual(seen_cursors, [None])
        self.assertIsNone(ctx.scope.get_settings().get("seller_review_sync_cursor"))
        self.assertEqual(ctx.scope.seller_review_sync_status()["error"], None)

    def test_account_settings_for_review_sync_and_stock_pause_are_isolated(self):
        self.give(A, Plan.ULTRA)
        first_connection = self.connect_test_account(A, "stage115-settings-a")
        second_connection = self.connect_test_account(A, "stage115-settings-b")
        first = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(first_connection).scope
        second = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(second_connection).scope
        first.update_settings({"stock_auto_pause": True, "seller_review_sync_cursor": "cursor-a",
                               "seller_review_sync_partial": True})
        self.assertTrue(first.get_settings()["stock_auto_pause"])
        self.assertEqual(first.get_settings()["seller_review_sync_cursor"], "cursor-a")
        self.assertIs(first.get_settings()["seller_review_sync_partial"], True)
        self.assertNotIn("stock_auto_pause", second.get_settings())
        self.assertNotIn("seller_review_sync_cursor", second.get_settings())
        self.assertNotIn("seller_review_sync_partial", second.get_settings())


class TestStage115AutoPause(Base):
    def test_zero_stock_can_pause_bot_delivery_template_without_unpublishing_listing(self):
        self.give(A, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "stage115-autopause")
        ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(connection_id)
        ctx.scope.set_customer_delivery_item("*", "encrypted-secret-reference")
        ctx.scope.set_customer_delivery_stock("*", 0)
        ctx.scope.update_settings({"stock_auto_pause": True})
        alerts = []

        async def notify(telegram_id: int, text: str):
            alerts.append((telegram_id, text))

        delivery = CustomerDelivery(None, self.repo, notify=notify, perms=self.perms, manager=self.delivery_manager())
        asyncio.run(delivery._after_consume(ctx, "*"))

        template = ctx.scope.get_customer_delivery_item("*")
        self.assertFalse(bool(template["enabled"]))
        self.assertTrue(any("остаётся опубликованной" in text for _tid, text in alerts))
        self.assertEqual(ctx.scope.get_customer_delivery_item("*")["secret_ref"], "encrypted-secret-reference")

    def test_auto_pause_is_opt_in(self):
        self.give(A, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "stage115-autopause-off")
        ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(connection_id)
        ctx.scope.set_customer_delivery_item("*", "encrypted-secret-reference")
        ctx.scope.set_customer_delivery_stock("*", 0)
        delivery = CustomerDelivery(None, self.repo, perms=self.perms, manager=self.delivery_manager())
        asyncio.run(delivery._after_consume(ctx, "*"))
        self.assertTrue(bool(ctx.scope.get_customer_delivery_item("*")["enabled"]))


class TestStage115PriceGuards(Base):
    def test_daily_drop_and_cooldown_are_saved_with_safe_bounds(self):
        self.give(A, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "stage115-price")
        scope = self.perms.authorize(A, Feature.COMPETITOR_PRICES).for_connection(connection_id).scope
        watch_id = scope.competitor_watch_add("competitor-item", "Товар конкурента", 100, 5)
        self.assertIsNotNone(watch_id)
        self.assertTrue(scope.competitor_price_rule_save(
            watch_id, "own-item", "undercut", 1, 50, None, True, 5, 12, 90
        ))
        rule = scope.competitor_price_rule_get(watch_id)
        self.assertEqual(rule["max_daily_drop_percent"], 12)
        self.assertEqual(rule["cooldown_minutes"], 90)
        with self.assertRaises(ValueError):
            scope.competitor_price_rule_save(
                watch_id, "own-item", "undercut", 1, 50, None, True, 5, 30, 90
            )


if __name__ == "__main__":
    unittest.main()
