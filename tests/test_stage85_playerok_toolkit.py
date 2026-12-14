from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timezone

from bot.service import BotService
from core.permissions import AccessDenied
from database.models import Plan
from modules.deal_deadlines import build_deadline_snapshot, due_alert_stages
from modules.playerok_compliance import review_text
from modules.premium_economics import estimate, price_tier
from modules.sales_heatmap import build_heatmap
from tests.base import A, B, Base


class TestPlayerokComplianceToolkit(unittest.TestCase):
    def test_external_contacts_and_off_platform_payments_are_blocked(self):
        for text in (
            "Напишите в Telegram @seller_support для получения товара",
            "Оплатите на карту Сбербанка после оформления",
            "Подробности https://example.org/offer",
            "Подробности t.me/seller_support",
            "Наш сайт example.com/offer",
            "Связь: seller@example.org",
            "+7 999 123-45-67",
        ):
            with self.subTest(text=text):
                result = review_text(text, kind="message")
                self.assertTrue(result["blocking"])
                self.assertTrue(any(item["blocking"] for item in result["findings"]))

    def test_normal_playerok_listing_is_not_blocked(self):
        result = review_text(
            "Вы получите цифровой товар после оплаты заказа на Playerok. Поддержка в чате площадки.",
            kind="listing",
        )
        self.assertFalse(result["blocking"])
        self.assertEqual(result["score"], 100)
        self.assertIn("не решение модерации", result["disclaimer"])

    def test_risky_category_and_disclaimer_are_warnings_not_false_block(self):
        result = review_text("Аккаунт Steam. Без гарантий, претензии не принимаю.")
        self.assertFalse(result["blocking"])
        codes = {item["code"] for item in result["findings"]}
        self.assertIn("restricted_category_review", codes)
        self.assertIn("liability_disclaimer", codes)

    def test_playerok_hostname_is_matched_exactly_not_by_substring(self):
        self.assertTrue(review_text("Подробнее https://www.playerok.com/help") ["blocking"] is False)
        result = review_text("Обманный адрес https://playerok.com.evil.example/path")
        self.assertTrue(result["blocking"])

    def test_invalid_kind_rejected(self):
        with self.assertRaises(ValueError):
            review_text("text", kind="other")


class TestPremiumEconomics(unittest.TestCase):
    def test_premium_and_boost_cost_are_calculated_from_published_tier(self):
        result = estimate(price=1000, commission_percent=20, cost_price=100,
                          premium_enabled=True, keep_in_sale_sales=2, boost_count=2)
        self.assertEqual(result["premium_total"], 98)
        self.assertEqual(result["boost_total"], 50)
        self.assertEqual(result["estimated_cost"], 148)
        self.assertEqual(result["net_per_sale"], 700)
        self.assertEqual(result["break_even_sales"], 1)
        self.assertIn("ничего не покупает", result["disclaimer"])

    def test_published_tier_boundaries_and_10000_gap_are_not_guessed(self):
        self.assertEqual(price_tier(499, 10)["premium_cost"], 19)
        self.assertEqual(price_tier(500, 10)["premium_cost"], 25)
        self.assertEqual(price_tier(9999, 20)["boost_cost"], 49)
        gap = price_tier(10000, 10)
        self.assertIsNone(gap["premium_cost"])
        self.assertIsNone(gap["boost_cost"])
        self.assertFalse(estimate(price=10000, commission_percent=10, cost_price=0)["available"])

    def test_invalid_economics_input_rejected(self):
        with self.assertRaises(ValueError):
            estimate(price=True, commission_percent=20, cost_price=10)
        with self.assertRaises(ValueError):
            estimate(price=1000, commission_percent=20, cost_price=10, boost_count=101)
        with self.assertRaises(ValueError):
            estimate(price=1000, commission_percent=20, cost_price=10, withdrawal_fee_percent=51)


class TestSalesHeatmap(unittest.TestCase):
    def test_utc_timestamp_is_grouped_in_user_timezone(self):
        # 18:00 UTC Friday = 00:00 Saturday in Bishkek.
        rows = [{"success_at": "2026-12-11T18:00:00Z"}, {"success_at": "2026-12-11T18:05:00Z"}]
        result = build_heatmap(rows, now=datetime(2026, 12, 12, 1, tzinfo=timezone.utc),
                               days=7, timezone_name="Asia/Bishkek")
        self.assertEqual(result["sales_count"], 2)
        self.assertEqual(result["timezone"], "Asia/Bishkek")
        self.assertEqual(result["hours"][0]["sales"], 2)
        self.assertEqual(result["weekdays"][5]["sales"], 2)

    def test_unverified_or_future_events_are_not_counted(self):
        now = datetime(2026, 12, 12, 1, tzinfo=timezone.utc)
        result = build_heatmap([
            {"success_at": "2026-12-11T18:00:00Z"},
            {"success_at": None},
            {"success_at": "2026-12-12T02:00:00Z"},
        ], now=now, days=7)
        self.assertEqual(result["sales_count"], 1)

    def test_all_time_includes_sales_older_than_90_days(self):
        now = datetime(2026, 12, 12, 1, tzinfo=timezone.utc)
        rows = [
            {"success_at": "2025-01-01T10:00:00Z"},
            {"success_at": "2026-12-11T18:00:00Z"},
            {"success_at": None},
        ]
        all_time = build_heatmap(rows, now=now, days=None, timezone_name="Asia/Bishkek")
        recent = build_heatmap(rows, now=now, days=90, timezone_name="Asia/Bishkek")
        self.assertEqual(all_time["sales_count"], 2)
        self.assertEqual(all_time["period"], "all")
        self.assertEqual(recent["sales_count"], 1)

    def test_only_supported_periods_are_allowed(self):
        with self.assertRaises(ValueError):
            build_heatmap([], now=datetime.now(timezone.utc), days=14)


class TestDealDeadlineLogic(unittest.TestCase):
    def test_only_verified_paid_timestamp_is_used(self):
        now = datetime(2026, 12, 11, 10, tzinfo=timezone.utc)
        snapshot = build_deadline_snapshot([
            {"playerok_deal_id": "paid-a", "status": "PAID", "paid_at": "2026-12-10T12:00:00Z",
             "paid_at_verified": 1, "item_name": "Game"},
            {"playerok_deal_id": "legacy", "paid_at": "2026-12-10T10:00:00Z",
             "paid_at_verified": 0},
        ], now=now)
        self.assertEqual(snapshot["verified"], 1)
        self.assertEqual(snapshot["unverified_timestamp"], 1)
        self.assertEqual(snapshot["items"][0]["seconds_remaining"], 7200)
        self.assertEqual(snapshot["items"][0]["stage"], "2h")

    def test_overdue_and_reminder_thresholds(self):
        now = datetime(2026, 12, 11, 13, tzinfo=timezone.utc)
        snapshot = build_deadline_snapshot([
            {"playerok_deal_id": "late", "paid_at": "2026-12-10T12:00:00Z", "paid_at_verified": True}
        ], now=now)
        self.assertEqual(snapshot["overdue"], 1)
        self.assertEqual(snapshot["items"][0]["urgency"], "critical")
        self.assertEqual(due_alert_stages(5 * 3600), ("6h",))
        self.assertEqual(due_alert_stages(90 * 60), ("2h",))
        self.assertEqual(due_alert_stages(20 * 60), ("30m",))
        self.assertEqual(due_alert_stages(-1), ("overdue",))


class TestVerifiedPaidTimestampsAndUserScope(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        self.conn_a = self.connect_test_account(A, "sla-a")
        self.conn_b = self.connect_test_account(B, "sla-b")

    def test_historical_import_does_not_fabricate_payment_time_then_api_timestamp_verifies_it(self):
        scope_a = self.scope(A)
        self.assertEqual(scope_a.record_deal("deal-a", "PAID", item_name="A", price=500, historical=True), "new")
        unverified = build_deadline_snapshot(scope_a.deadline_deals(), now=self.now)
        self.assertEqual(unverified["verified"], 0)
        self.assertEqual(unverified["unverified_timestamp"], 1)
        self.assertEqual(scope_a.record_deal("deal-a", "PAID", paid_at="2026-12-01T10:00:00Z", historical=True), "updated")
        rows = scope_a.deadline_deals()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["paid_at"], "2026-12-01T10:00:00Z")
        self.assertEqual(rows[0]["paid_at_verified"], 1)

    def test_deadline_records_are_isolated_by_user_and_connection(self):
        self.scope(A).record_deal("deal-a", "PAID", paid_at="2026-12-01T10:00:00Z")
        self.scope(B).record_deal("deal-b", "PAID", paid_at="2026-12-01T10:00:00Z")
        self.assertEqual([row["playerok_deal_id"] for row in self.scope(A).deadline_deals()], ["deal-a"])
        self.assertEqual([row["playerok_deal_id"] for row in self.scope(B).deadline_deals()], ["deal-b"])

    def test_sent_deals_are_not_shown_as_awaiting_delivery(self):
        scope = self.scope(A)
        scope.record_deal("deal-sent", "PAID", paid_at="2026-12-01T10:00:00Z")
        self.assertEqual(scope.record_deal("deal-sent", "SENT"), "duplicate")
        self.assertEqual(scope.deadline_deals(), [])
        # A delayed older PAID event must not regress SENT back to PAID.
        self.assertEqual(scope.record_deal("deal-sent", "PAID", historical=True), "duplicate")
        self.assertEqual(scope.deadline_deals(), [])


if __name__ == "__main__":
    unittest.main()
