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
                         "revenue": 100 if offset >= 21 else 200, "priced_count": 1})
        result = build_sales_forecast(rows, today)
        self.assertTrue(result["available"])
        self.assertLessEqual(result["trend_factor"], 1.25)
        self.assertGreaterEqual(result["trend_factor"], 0.75)
        self.assertEqual(result["period_days"], 28)
        self.assertIsNotNone(result["revenue_next_7_days"])
        self.assertIn(result["confidence"], {"high", "medium", "low"})

    def test_forecast_hides_revenue_when_recent_prices_are_only_partially_known(self):
        today = date(2026, 12, 11)
        rows = []
        for offset in range(14):
            day = today - timedelta(days=offset)
            rows.append({"day": day.isoformat(), "sales_count": 1, "revenue": 100,
                         "priced_count": 0 if offset == 0 else 1})
        result = build_sales_forecast(rows, today)
        self.assertTrue(result["available"])
        self.assertIsNone(result["revenue_next_7_days"])

    def test_forecast_does_not_invent_revenue_when_prices_missing(self):
        today = date(2026, 12, 11)
        rows = [{"day": (today - timedelta(days=27 - i)).isoformat(), "sales_count": 1,
                 "revenue": 0, "priced_count": 0} for i in range(28)]
        self.assertIsNone(build_sales_forecast(rows, today)["revenue_next_7_days"])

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
        observed = next(row for row in insights if row["kind"] == "conversion")
        self.assertEqual(observed["severity"], "info")
        self.assertIn("не доказаны", observed["message"])


if __name__ == "__main__":
    unittest.main()
