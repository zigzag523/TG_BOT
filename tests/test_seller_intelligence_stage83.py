from datetime import date, timedelta
import unittest

from modules.seller_intelligence import build_sales_forecast, build_seller_insights


class TestSellerIntelligenceStage83(unittest.TestCase):
    def test_forecast_requires_real_sales(self):
        forecast = build_sales_forecast([], date(2026, 12, 11))
        self.assertFalse(forecast["available"])
        self.assertIn("минимум 3", forecast["reason"])

    def test_forecast_is_bounded_and_uses_only_confirmed_daily_rows(self):
        today = date(2026, 12, 11)
        rows = []
        for offset in range(28):
            day = today - timedelta(days=27 - offset)
            rows.append({"day": day.isoformat(), "sales_count": 1 if offset >= 21 else 2,
                         "revenue": 100 if offset >= 21 else 200, "priced_count": 1, "gross_count": 1})
        result = build_sales_forecast(rows, today)
        self.assertTrue(result["available"])
        self.assertLessEqual(result["trend_factor"], 1.25)
        self.assertGreaterEqual(result["trend_factor"], 0.75)
        self.assertEqual(result["period_days"], 28)
        self.assertIsNotNone(result["revenue_next_7_days"])
        self.assertIsNone(result["confidence"])
        self.assertEqual(result["coverage"], "observed_only")
        self.assertEqual(result["backtest"]["windows"], 8)
        self.assertTrue(result["backtest"]["available"])
        self.assertEqual(result["backtest"]["target"], "local_record_counts")

    def test_forecast_hides_revenue_when_recent_prices_are_only_partially_known(self):
        today = date(2026, 12, 11)
        rows = []
        for offset in range(14):
            day = today - timedelta(days=offset)
            rows.append({"day": day.isoformat(), "sales_count": 1, "revenue": 100,
                         "priced_count": 0 if offset == 0 else 1, "gross_count": 0 if offset == 0 else 1})
        result = build_sales_forecast(rows, today)
        self.assertTrue(result["available"])
        self.assertIsNone(result["revenue_next_7_days"])

    def test_forecast_does_not_invent_revenue_when_prices_missing(self):
        today = date(2026, 12, 11)
        rows = [{"day": (today - timedelta(days=27 - i)).isoformat(), "sales_count": 1,
                 "revenue": 0, "priced_count": 0} for i in range(28)]
        self.assertIsNone(build_sales_forecast(rows, today)["revenue_next_7_days"])

    def test_missing_days_and_mixed_price_basis_are_not_sales_or_revenue(self):
        today = date(2026, 12, 11)
        rows = [{"day": today.isoformat(), "sales_count": 3, "revenue": 100, "priced_count": 3, "gross_count": 2}]
        result = build_sales_forecast(rows, today)
        self.assertEqual(result["observed_days"], 1)
        self.assertIsNone(result["daily"][-2]["sales"])
        self.assertIsNone(result["daily"][-1]["revenue"])
        self.assertIsNone(result["revenue_next_7_days"])
        self.assertFalse(result["backtest"]["available"])
        self.assertIsNone(result["backtest"]["model_mae"])

    def test_rolling_error_is_record_count_only_and_no_calibrated_confidence(self):
        today = date(2026, 12, 11)
        rows = [{"day": (today - timedelta(days=27-i)).isoformat(), "sales_count": 1,
                 "revenue": 100, "priced_count": 1, "gross_count": 1} for i in range(28)]
        result = build_sales_forecast(rows, today)
        self.assertEqual(result["sales_next_7_days"], 7)
        self.assertEqual(result["revenue_next_7_days"], 700)
        self.assertEqual(result["backtest"], {"available": True, "windows": 8,
                         "target": "local_record_counts", "model_mae": 0.0,
                         "naive_mae": 0.0, "overlapping_windows": True, "retrospective_current_snapshot": True})
        self.assertIsNone(result["confidence"])

    def test_rolling_origins_use_only_preceding_weeks_not_the_target(self):
        today = date(2026, 12, 11)
        rows = [{"day": (today - timedelta(days=23-i)).isoformat(), "sales_count": 1 if i < 14 else 3,
                 "revenue": 100, "priced_count": 1, "gross_count": 1} for i in range(24)]
        result = build_sales_forecast(rows, today, history_days=24)
        self.assertEqual(result["backtest"]["windows"], 4)
        self.assertEqual(result["backtest"]["model_mae"], 9.0)
        self.assertEqual(result["backtest"]["naive_mae"], 11.0)

    def test_invalid_record_amount_is_not_zero_gross(self):
        today = date(2026, 12, 11)
        result = build_sales_forecast([{"day": today.isoformat(), "sales_count": 3,
            "revenue": float("inf"), "priced_count": 3, "gross_count": 3}], today)
        self.assertIsNone(result["revenue_next_7_days"])
        self.assertIsNone(result["daily"][-1]["revenue"])

    def test_insights_do_not_treat_missing_views_as_zero(self):
        insights = build_seller_insights(
            analytics={"items_count": 12, "views_total": None, "views_known_count": 0,
                        "conversion_percent": None, "high_views_no_deals_count": None},
            forecast={"available": False}, profit=None, expired_count=0,
            commission_configured=True,
        )
        self.assertIn("views_unavailable", {row["kind"] for row in insights})
        self.assertNotIn("conversion", {row["kind"] for row in insights})

    def test_insights_include_evidence_and_no_false_healthy_claim(self):
        forecast = {"available": True, "change_percent": -35}
        insights = build_seller_insights(
            analytics={"views_total": 1000, "conversion_percent": 0.1, "high_views_no_deals_count": 2},
            forecast=forecast, profit={"missing_cost": 3}, expired_count=4, commission_configured=False,
        )
        self.assertGreaterEqual(len(insights), 4)
        self.assertTrue(all(row["evidence"] for row in insights))
        self.assertIn("sales_trend", {row["kind"] for row in insights})
        self.assertEqual(next(row for row in insights if row["kind"] == "sales_trend")["severity"], "info")
        observed = next(row for row in insights if row["kind"] == "conversion")
        self.assertEqual(observed["severity"], "info")
        self.assertIn("не доказаны", observed["message"])


if __name__ == "__main__":
    unittest.main()
