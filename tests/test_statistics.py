import unittest
from datetime import datetime, timedelta, timezone

from database.models import Plan
from database.repository import Repository
from modules.statistics import build_report
from sales_stats import STATS_TZ

from tests.base import A, B, Base
from tests.test_bot_service import ServiceBase


def local(*a):
    return datetime(*a, tzinfo=STATS_TZ).astimezone(timezone.utc)


class TestStatistics(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.sa, self.sb = self.scope(A), self.scope(B)

    def sale(self, scope, deal_id, price, when, name="Товар"):
        self.now = when
        scope.record_deal(deal_id, "PAID", name, price)
        scope.record_deal(deal_id, "CONFIRMED", name, price)

    def sold(self, scope, kind, at):
        text = build_report(scope, kind, at)
        line = next(l for l in text.splitlines() if l.startswith("✅ Продано"))
        return line

    def test_last_one_day_uses_rolling_24_hour_window(self):
        self.sale(self.sa, "before", 100, local(2026, 11, 29, 11, 59, 59))
        self.sale(self.sa, "start", 200, local(2026, 11, 29, 12, 0, 0))
        self.sale(self.sa, "inside", 300, local(2026, 11, 30, 11, 59, 59))
        self.sale(self.sa, "end", 400, local(2026, 11, 30, 12, 0, 0))
        self.assertIn("Продано: 2 на 500", self.sold(self.sa, "day", local(2026, 11, 30, 12)))

    def test_last_seven_and_thirty_days(self):
        self.sale(self.sa, "w0", 1, local(2026, 11, 26, 9, 59, 59))
        self.sale(self.sa, "w1", 2, local(2026, 11, 26, 10, 0, 0))
        self.sale(self.sa, "w2", 4, local(2026, 11, 30, 23, 59, 59))
        self.sale(self.sa, "w3", 8, local(2026, 12, 3, 9, 59, 59))
        self.sale(self.sa, "w4", 16, local(2026, 12, 3, 10, 0, 0))
        self.assertIn("Продано: 3 на 14", self.sold(self.sa, "week", local(2026, 12, 3, 10)))

        self.sale(self.sa, "m0", 16, local(2026, 12, 16, 9, 59, 59))
        self.sale(self.sa, "m1", 32, local(2026, 12, 16, 10, 0, 0))
        self.sale(self.sa, "m2", 64, local(2027, 1, 14, 23, 59, 59))
        self.sale(self.sa, "m3", 128, local(2027, 1, 15, 10, 0, 0))
        self.assertIn("Продано: 2 на 96", self.sold(self.sa, "month", local(2027, 1, 15, 10)))

    def test_statuses_are_separate_and_events_not_double_counted(self):
        at = local(2026, 11, 30, 12)
        self.now = at
        for _ in range(3):                                   # повтор одного и того же события
            self.sa.record_deal("s", "PAID", "Продан", 100)
        self.sa.record_deal("s", "CONFIRMED", "Продан", 100)
        self.sa.record_deal("s", "CONFIRMED", "Продан", 100)
        self.sa.record_deal("r", "PAID", "Возврат", 50)
        self.sa.record_deal("r", "ROLLED_BACK", "Возврат", 50)
        self.sa.record_deal("f", "FAILED", "Неудача", 70)
        self.sa.record_deal("p", "PAID", "Ждёт", 30)
        self.sa.record_deal("n", "PENDING", "Неоплачен", 999)
        text = build_report(self.sa, "day", at + timedelta(seconds=1))
        self.assertIn("Продано: 1 на 100", text)
        self.assertIn("Оплачено, ждёт подтверждения (сейчас): 1 на 30", text)
        self.assertIn("Сделки с возвратом: 1 · сохранённая сумма 50", text)
        self.assertIn("Фактическая сумма возврата покупателю не подтверждена", text)
        self.assertIn("FAILED (отдельно): 1 на 70", text)
        self.assertNotIn("Неоплачен", text)
        self.assertIn("не прибыль", text)

    def test_refund_after_confirm_stays_in_sales_and_shows_refund_later(self):
        self.sale(self.sa, "x", 80, local(2026, 11, 30, 10))
        self.now = local(2026, 12, 1, 10)
        self.sa.record_deal("x", "ROLLED_BACK", "Товар", 80)
        self.assertIn("Продано: 1 на 80", self.sold(self.sa, "day", local(2026, 11, 30, 20)))
        d2 = build_report(self.sa, "day", local(2026, 12, 1, 20))
        self.assertIn("Продано: 0 на 0", d2)
        self.assertIn("Сделки с возвратом: 1 · сохранённая сумма 80", d2)

    def test_empty_no_price_and_limit(self):
        for kind in ("day", "week", "month"):
            self.assertIn("Продано: 0 на 0", build_report(self.sa, kind, local(2026, 11, 30, 12)))
        self.sale(self.sa, "np", None, local(2026, 11, 30, 9), "Без цены")
        self.assertIn("без цены", build_report(self.sa, "day", local(2026, 11, 30, 12)))
        for i in range(45):
            self.sale(self.sa, f"L{i}", 1, local(2026, 11, 30, 10, 0, i))
        text = build_report(self.sa, "day", local(2026, 11, 30, 12))
        self.assertIn("Продано: 46 на 45", text)
        self.assertIn("и ещё 6", text)

    def test_users_have_separate_reports(self):
        self.sale(self.sa, "a1", 500, local(2026, 11, 30, 10))
        self.assertIn("Продано: 0 на 0", build_report(self.sb, "day", local(2026, 11, 30, 12)))
        self.sale(self.sb, "a1", 7, local(2026, 11, 30, 11))            # тот же ID сделки у другого пользователя
        self.assertIn("Продано: 1 на 500", build_report(self.sa, "day", local(2026, 11, 30, 12)))
        self.assertIn("Продано: 1 на 7", build_report(self.sb, "day", local(2026, 11, 30, 12)))

    def test_timezone_is_per_user_and_defaults_to_bishkek(self):
        self.sa.record_deal("tz-sale", "CONFIRMED", "Товар", 25,
                            success_at="2026-11-30T20:30:00Z")
        self.assertIn("Продано: 1 на 25", build_report(self.sa, "day", self.now))
        self.assertIn("Asia/Bishkek", build_report(self.sa, "day", self.now))

        changed = self.svc.set_timezone(A, "Europe/Moscow")
        self.assertIn("установлен", changed.text)
        report_a = build_report(self.sa, "day", self.now)
        report_b = build_report(self.sb, "day", self.now)
        self.assertIn("Europe/Moscow", report_a)
        self.assertIn("Продано: 1 на 25", report_a)
        self.assertIn("Asia/Bishkek", report_b)
        self.assertIn("Продано: 0 на 0", report_b)

    def test_timezone_rejects_unknown_zone(self):
        result = self.svc.set_timezone(A, "Not/A_Real_Zone")
        self.assertIn("Неизвестный часовой пояс", result.text)
        self.assertIn("Asia/Bishkek", self.svc.set_timezone(A).text)

    def test_persists_after_restart(self):
        self.sale(self.sa, "k", 10, local(2026, 11, 30, 10))
        fresh = Repository(self.db).scope(self.sa.user_id)
        self.assertIn("Продано: 1 на 10", build_report(fresh, "day", local(2026, 11, 30, 12)))

    def test_via_service_permissions_menu_and_toggle(self):
        self.sale(self.sa, "s1", 120, local(2026, 12, 2, 10))
        self.now = local(2026, 12, 2, 12)
        r = self.svc.section(A, "stats")
        self.assertIn("Продано: 1 на 120", r.text)
        self.assertEqual([k for _, k in r.menu], ["stats_week", "stats_month", "m:stats:toggle:"])
        self.assertIn("за последние 7 дней", self.svc.callback(A, "stats_week").text)
        self.assertIn("🚫", self.svc.callback(5555, "stats_day").text)              # без подписки отчёт недоступен
        self.assertIn("Продано: 0 на 0", self.svc.callback(B, "stats_day").text)    # чужие данные не видны
        self.assertIn("отключены", self.svc.set_stats_visible(A, False).text)
        self.assertIn("отключены", self.svc.callback(A, "stats_month").text)
        self.assertIn("Продано: 0", self.svc.callback(B, "stats_month").text)       # у B отчёты по-прежнему включены
        self.svc.set_stats_visible(A, True)
        self.assertIn("Продано: 1 на 120", self.svc.callback(A, "stats_day").text)

    def test_confirmed_sale_times_is_minimal_and_respects_user_scope(self):
        self.sa.record_deal("old-sale", "CONFIRMED", "Old", 10,
                            success_at="2025-01-01T10:00:00Z")
        self.sa.record_deal("recent-sale", "CONFIRMED", "Recent", 20,
                            success_at="2026-12-01T10:00:00Z")
        self.sb.record_deal("other-user-sale", "CONFIRMED", "Other", 99,
                            success_at="2025-01-01T10:00:00Z")
        rows = self.sa.confirmed_sale_times("0001-01-01T00:00:00Z", "2027-01-01T00:00:00Z")
        self.assertEqual([row["success_at"] for row in rows], [
            "2025-01-01T10:00:00Z", "2026-12-01T10:00:00Z"
        ])

    def test_balance_line_does_not_invent_total_when_frozen_is_unknown(self):
        """Отсутствующий frozen — «неизвестно», а не ноль (совместимо с PR #4)."""
        self.now = local(2026, 11, 30, 12)
        self.sa.update_settings({"balance": {"at": "2026-11-30T06:00:00Z", "available": "100",
                                             "withdrawable": "90"}})
        without_frozen = build_report(self.sa, "day", self.now)
        self.assertIn("Доступно: 100", without_frozen)
        self.assertNotIn("Всего на балансе", without_frozen)

        self.sa.update_settings({"balance": {"at": "2026-11-30T06:00:00Z", "available": "100",
                                             "frozen": "25", "withdrawable": "90"}})
        with_frozen = build_report(self.sa, "day", self.now)
        self.assertIn("Всего на балансе: 125", with_frozen)
        self.assertIn("Заморожено: 25", with_frozen)

    def test_period_queries_reject_unknown_column(self):
        with self.assertRaises(ValueError):
            self.sa.period_summary("price; DROP TABLE deals", "a", "b")


if __name__ == "__main__":
    unittest.main()
