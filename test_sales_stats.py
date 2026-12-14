import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from sales_stats import STATS_TZ, SalesStats


def ts(*args):
    return datetime(*args, tzinfo=STATS_TZ).timestamp()


def dt(*args):
    return datetime(*args, tzinfo=STATS_TZ)


class T(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "s.json"
        self.s = SalesStats(self.path)

    def tearDown(self):
        self.dir.cleanup()

    def sold(self, kind, now):
        d = self.s.summary(kind, now)
        return len(d["sold"]), d["sold_total"][0]

    def test_day_boundary_uses_rolling_24_hours(self):
        self.s.record("a", "A", 100, "CONFIRMED", ts(2026, 11, 29, 23, 59, 59))
        self.s.record("b", "B", 200, "CONFIRMED", ts(2026, 11, 30, 0, 0, 0))
        self.s.record("c", "C", 300, "CONFIRMED", ts(2026, 11, 30, 23, 59, 59))
        self.s.record("d", "D", 400, "CONFIRMED", ts(2026, 12, 1, 0, 0, 0))
        self.assertEqual(self.sold("day", dt(2026, 11, 30, 12)), (2, 300))

    def test_week_boundary_uses_rolling_seven_days(self):
        self.s.record("a", "A", 1, "CONFIRMED", ts(2026, 11, 29, 23, 59, 59))
        self.s.record("b", "B", 2, "CONFIRMED", ts(2026, 11, 30, 0, 0, 0))
        self.s.record("c", "C", 4, "CONFIRMED", ts(2026, 12, 6, 23, 59, 59))
        self.s.record("d", "D", 8, "CONFIRMED", ts(2026, 12, 7, 0, 0, 0))
        self.assertEqual(self.sold("week", dt(2026, 12, 3, 10)), (2, 3))
        self.assertEqual(self.sold("week", dt(2026, 11, 30, 0, 0, 0)), (1, 1))

    def test_month_boundary_uses_rolling_thirty_days(self):
        self.s.record("a", "A", 1, "CONFIRMED", ts(2026, 1, 31, 23, 59, 59))
        self.s.record("b", "B", 2, "CONFIRMED", ts(2026, 2, 1, 0, 0, 0))
        self.s.record("c", "C", 4, "CONFIRMED", ts(2026, 2, 28, 23, 59, 59))
        self.s.record("d", "D", 8, "CONFIRMED", ts(2026, 3, 1, 0, 0, 0))
        self.assertEqual(self.sold("month", dt(2026, 2, 15)), (2, 3))
        self.assertEqual(self.sold("month", dt(2026, 12, 31, 23)), (0, 0))

    def test_december_month_end_uses_rolling_window(self):
        self.s.record("a", "A", 5, "CONFIRMED", ts(2026, 12, 31, 23, 59, 59))
        self.s.record("b", "B", 7, "CONFIRMED", ts(2027, 1, 1, 0, 0, 0))
        self.assertEqual(self.sold("month", dt(2027, 1, 1, 0, 0, 0)), (1, 5))

    def test_duplicate_event(self):
        w = ts(2026, 11, 30, 10)
        self.assertEqual(self.s.record("a", "A", 100, "PAID", w), "new")
        self.assertEqual(self.s.record("a", "A", 100, "PAID", w + 5), "duplicate")
        self.assertEqual(self.s.record("a", "A", 100, "CONFIRMED", w + 10), "updated")
        self.assertEqual(self.s.record("a", "A", 100, "CONFIRMED", w + 99), "duplicate")
        self.assertEqual(self.sold("day", dt(2026, 11, 30, 12)), (1, 100))

    def test_out_of_order_paid_after_confirmed(self):
        self.s.record("a", "A", 100, "CONFIRMED", ts(2026, 11, 30, 10))
        self.assertEqual(self.s.record("a", "A", 100, "PAID", ts(2026, 11, 30, 11)), "ignored")
        d = self.s.summary("day", dt(2026, 11, 30, 12))
        self.assertEqual((len(d["sold"]), len(d["waiting"])), (1, 0))

    def test_unpaid_and_unknown_ignored(self):
        self.assertEqual(self.s.record("a", "A", 100, "PENDING", ts(2026, 11, 30, 10)), "ignored")
        self.assertEqual(self.s.record("b", "B", 100, "WEIRD", ts(2026, 11, 30, 10)), "ignored")
        d = self.s.summary("day", dt(2026, 11, 30, 12))
        self.assertEqual(sum(len(d[k]) for k in ("sold", "waiting", "refunds", "cancelled")), 0)

    def test_paid_not_in_revenue(self):
        self.s.record("a", "A", 100, "PAID", ts(2026, 11, 30, 10))
        d = self.s.summary("day", dt(2026, 11, 30, 12))
        self.assertEqual((len(d["sold"]), len(d["waiting"])), (0, 1))

    def test_cancel(self):
        self.s.record("a", "A", 100, "PAID", ts(2026, 11, 30, 10))
        self.s.record("a", "A", 100, "FAILED", ts(2026, 11, 30, 11))
        self.assertEqual(self.s.record("a", "A", 100, "CONFIRMED", ts(2026, 11, 30, 12)), "ignored")
        d = self.s.summary("day", dt(2026, 11, 30, 13))
        self.assertEqual((len(d["sold"]), len(d["cancelled"]), len(d["waiting"])), (0, 1, 0))

    def test_real_enum_statuses_only(self):
        for i, st in enumerate(("PENDING", "PAID", "SENT", "CONFIRMED", "ROLLED_BACK", "FAILED")):
            self.s.record(f"x{i}", "X", 10, st, ts(2026, 11, 30, 10))
        d = self.s.summary("day", dt(2026, 11, 30, 12))
        self.assertEqual((len(d["sold"]), len(d["waiting"]), len(d["refunds"]), len(d["cancelled"])), (1, 2, 1, 1))
        for guessed in ("CANCELLED", "REFUNDED", "DECLINED"):
            self.assertEqual(self.s.record("g" + guessed, "G", 1, guessed, ts(2026, 11, 30, 10)), "ignored")

    def test_refund_before_and_after_confirm(self):
        self.s.record("a", "A", 100, "PAID", ts(2026, 11, 30, 10))
        self.s.record("a", "A", 100, "ROLLED_BACK", ts(2026, 11, 30, 11))   # возврат до подтверждения
        self.s.record("b", "B", 50, "CONFIRMED", ts(2026, 11, 30, 10))
        self.s.record("b", "B", 50, "ROLLED_BACK", ts(2026, 12, 1, 9))      # возврат на следующий день
        d_day1 = self.s.summary("day", dt(2026, 11, 30, 23))
        self.assertEqual((len(d_day1["sold"]), len(d_day1["refunds"])), (1, 1))
        d_day2 = self.s.summary("day", dt(2026, 12, 1, 12))
        self.assertEqual((len(d_day2["sold"]), len(d_day2["refunds"])), (0, 1))
        self.assertEqual(self.s.record("b", "B", 50, "CONFIRMED", ts(2026, 12, 1, 10)), "ignored")

    def test_restart(self):
        self.s.record("a", "A", 100, "CONFIRMED", ts(2026, 11, 30, 10))
        s2 = SalesStats(self.path)
        self.assertEqual(len(s2.summary("day", dt(2026, 11, 30, 12))["sold"]), 1)
        self.assertEqual(s2.record("a", "A", 100, "CONFIRMED", ts(2026, 11, 30, 11)), "duplicate")

    def test_empty_history(self):
        for kind in ("day", "week", "month"):
            text = self.s.format_report(kind, dt(2026, 11, 30, 12))
            self.assertIn("Продано: 0 на 0 ₽", text)

    def test_no_price(self):
        self.s.record("a", "A", None, "CONFIRMED", ts(2026, 11, 30, 10))
        d = self.s.summary("day", dt(2026, 11, 30, 12))
        self.assertEqual((len(d["sold"]), d["sold_total"]), (1, (0, 1)))
        self.assertIn("без цены", self.s.format_report("day", dt(2026, 11, 30, 12)))

    def test_corrupt_file(self):
        self.path.write_text("{oops", encoding="utf-8")
        s2 = SalesStats(self.path)
        self.assertEqual(s2.summary("day", dt(2026, 11, 30))["sold"], [])
        self.assertTrue(list(self.path.parent.glob("s.corrupt-*")))

    def test_report_text(self):
        self.s.record("a", "Товар 1", 150, "CONFIRMED", ts(2026, 11, 30, 14, 5))
        text = self.s.format_report("day", dt(2026, 11, 30, 20))
        self.assertIn("Продано: 1 на 150 ₽", text)
        self.assertIn("Товар 1 — 150 ₽ (30.11 14:05)", text)


if __name__ == "__main__":
    unittest.main()
