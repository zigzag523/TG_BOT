"""Observed paid-date cohorts: no clock inference, cross-store joins or network."""
from datetime import datetime, timedelta, timezone
from dataclasses import replace
import json
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from core.buyer_cohorts import MAX_COHORT_ROWS, observed_buyer_cohorts
from core.permissions import AccessDenied, Feature
from database.models import Plan
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def event(buyer, days_ago, verified=True, source="explicit_paid_at"):
    return {"buyer_id": buyer, "paid_at": (NOW - timedelta(days=days_ago)).isoformat(),
            "paid_at_verified": int(verified), "paid_at_source": source}


class CohortMetricTests(unittest.TestCase):
    def test_mature_windows_and_boundary(self):
        rows = [event(f"person-{i}", 90) for i in range(5)]
        rows += [event("person-0", 83), event("person-1", 60)]
        rows += [event("recent", 6), event("recent", 5)]
        result = observed_buyer_cohorts(rows, NOW)
        self.assertEqual(result["coverage"], "partial")
        self.assertEqual(result["sample_buyers"], 6)
        self.assertEqual(result["summary"]["observed_repeat_buyers"], 3)
        windows = result["summary"]["windows"]
        self.assertEqual([w["mature_buyers"] for w in windows], [5, 5, 5, 5])
        self.assertEqual([w["repeat_percent"] for w in windows], [20.0, 40.0, 40.0, 40.0])
        self.assertIsNone(result["summary"]["median_repeat_days"])
        self.assertNotIn("person-", json.dumps(result))

    def test_missing_and_future_times_remove_affected_buyers(self):
        rows = [event("undated", 120), event("undated", 110, source=None),
                event("future", 90), event("future", -1),
                event("legacy", 90, verified=False), event(None, 99),
                event("known", 100), event("known", 100),
                {**event("invalid", 80), "paid_at": "invalid"}]
        result = observed_buyer_cohorts(rows, NOW)
        self.assertEqual(result["confirmed_count"], 9)
        self.assertEqual(result["missing_buyer_count"], 1)
        self.assertEqual(result["missing_paid_count"], 4)
        self.assertEqual(result["excluded_undated_buyers"], 4)
        self.assertEqual(result["sample_sales"], 2)
        self.assertEqual(result["sample_buyers"], 1)
        self.assertEqual(result["summary"]["observed_repeat_buyers"], 1)
        self.assertTrue(all(w["repeat_percent"] is None for w in result["summary"]["windows"]))

    def test_monetary_uses_only_known_net_and_complete_buyers(self):
        rows = [
            {**event(f"known-{i}", 90), "price": i * 10, "amount_basis": "net"}
            for i in range(5)
        ]
        rows += [
            {**event("mixed", 90), "price": 100, "transaction_fee": 25, "amount_basis": "gross"},
            {**event("mixed", 80), "price": 99, "amount_basis": "gross"},
            {**event("invalid", 90), "price": 10, "transaction_fee": 20, "amount_basis": "gross"},
            {**event("excluded", 90), "price": 10000, "amount_basis": "net"},
            {**event("excluded", 80, False), "price": 10000, "amount_basis": "net"},
            {**event("nonfinite", 90), "price": "NaN", "amount_basis": "net"},
        ]
        report = observed_buyer_cohorts(rows, NOW)
        self.assertEqual(report["monetary"], {
            "currency": "RUB", "known_credit_rows": 6, "unknown_credit_rows": 3,
            "known_credit_total": "175.00", "complete_credit_buyers": 5,
            "median_complete_buyer_credit": "20.00",
        })
        zero = observed_buyer_cohorts([rows[0]], NOW)["monetary"]
        self.assertEqual(zero["known_credit_total"], "0.00")
        self.assertIsNone(zero["median_complete_buyer_credit"])
        self.assertIsNone(observed_buyer_cohorts([event("unknown", 90)], NOW)["monetary"]["known_credit_total"])
        self.assertNotIn("known-", json.dumps(report))

    def test_median_and_months_are_observed_not_lifetime(self):
        rows = []
        for i in range(5):
            rows += [event(f"b{i}", 100), event(f"b{i}", 90-i)]
        result = observed_buyer_cohorts(rows, NOW)
        self.assertEqual(result["summary"]["median_repeat_days"], 12)
        self.assertEqual(result["cadence"], {
            "median_recency_days": 88.0, "median_observed_purchases": 2,
            "repeat_buyer_sample": 5, "review_after_days": 24,
            "repeat_buyers_without_observed_purchase": 5,
        })
        self.assertEqual(result["cohorts"][0]["month"], "2026-08")
        self.assertEqual(observed_buyer_cohorts([event("b", 1)] * (MAX_COHORT_ROWS+1), NOW)["status"],
                         "history_too_large")


class CohortServiceTests(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        self.cid = self.connect_test_account(A, "seller")
        self.other = self.connect_test_account(A, "other-self")
        self.foreign = self.connect_test_account(B, "other-owner")
        self.uid = self.repo.find_user_by_telegram_id(A).id
        self.scope_a = self.repo.scope(self.uid, self.cid)
        self.scope_a.update_settings({"active_connection_id": self.cid})
        for cid, uid in ((self.cid, self.uid), (self.other, self.uid),
                         (self.foreign, self.repo.find_user_by_telegram_id(B).id)):
            scope = self.repo.scope(uid, cid)
            scope.record_deal("sale", "CONFIRMED", "Item", 100, buyer_id="same-buyer",
                              paid_at=NOW-timedelta(days=90), amount_basis="net")
            if cid != self.cid:
                scope.record_deal("repeat", "CONFIRMED", "Item", 100, buyer_id="same-buyer",
                                  paid_at=NOW-timedelta(days=80))
        self.scope_a.record_deal("pending", "PAID", "Item", buyer_id="same-buyer",
                                 paid_at=NOW-timedelta(days=80))
        self.scope_a.record_deal("refund", "ROLLED_BACK", "Item", buyer_id="same-buyer",
                                 paid_at=NOW-timedelta(days=80))
        self.svc._api = AsyncMock(side_effect=AssertionError("unexpected network"))

    async def test_exact_scope_and_no_network(self):
        data = await self.svc.miniapp_buyer_cohorts(A, self.cid)
        self.assertEqual(data["confirmed_count"], 1)
        self.assertEqual(data["sample_sales"], 1)
        self.assertEqual(data["monetary"]["known_credit_total"], "100.00")
        self.assertEqual(data["summary"]["observed_repeat_buyers"], 0)
        self.assertNotIn("same-buyer", json.dumps(data))
        for cid in (self.other, self.foreign):
            with self.assertRaises(PermissionError):
                await self.svc.miniapp_buyer_cohorts(A, cid)
        self.svc._api.assert_not_awaited()

    async def test_recheck_after_snapshot_switch_revocation_reassociation(self):
        typ = type(self.scope_a)
        original = typ.buyer_cohort_snapshot
        mutations = [
            lambda: self.scope_a.update_settings({"active_connection_id": self.other}),
            lambda: self.scope_a.set_connection_status(self.cid, "active", "replacement"),
            lambda: self.repo.set_subscription_features(self.uid, []),
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                self.scope_a.update_settings({"active_connection_id": self.cid})
                self.scope_a.set_connection_status(self.cid, "active", "seller")
                def changed(scope, *args):
                    result = original(scope, *args)
                    mutation()
                    return result
                with patch.object(typ, "buyer_cohort_snapshot", changed):
                    with self.assertRaises((PermissionError, AccessDenied)):
                        await self.svc.miniapp_buyer_cohorts(A, self.cid)
        self.svc._api.assert_not_awaited()

    async def test_signed_endpoint(self):
        cfg = replace(self.config, telegram_bot_token=TOKEN)
        client = TestClient(TestServer(create_app(cfg, self.svc)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        url = f"/api/buyers/cohorts?connection_id={self.cid}"
        response = await client.get(url, headers={"X-Telegram-Init-Data": signed_init_data(A)})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store, private")
        self.assertEqual((await response.json())["sample_sales"], 1)
        for bad in (url + f"&connection_id={self.cid}", "/api/buyers/cohorts", url + "&extra=x"):
            response = await client.get(bad, headers={"X-Telegram-Init-Data": signed_init_data(A)})
            self.assertEqual(response.status, 400)
        response = await client.get(url)
        self.assertEqual(response.status, 401)
        response = await client.get(url, headers={"X-Telegram-Init-Data": signed_init_data(B)})
        self.assertEqual(response.status, 403)
        self.svc._api.assert_not_awaited()
