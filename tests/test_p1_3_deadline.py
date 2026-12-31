import unittest
from datetime import datetime, timedelta, timezone

from modules.deal_deadlines import build_deadline_snapshot
from database.models import Plan
from playerok.listener import ingest_deal
from tests.base import A, Base


class PaidTimestampTests(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO, 30)
        self.connect_test_account(A, "paid-accounting")
        self.deal_scope = self.scope(A)
        self.now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

    def test_paid_without_paid_at_is_unknown_not_created_at(self):
        ingested = ingest_deal(self.deal_scope, {
            "id": "d1", "direction": "OUT", "status": "PAID",
            "item_name": "Без времени", "item_price": 100,
            "created_at": "2026-12-01T10:00:00Z",
        })
        self.assertEqual(ingested, "new")
        row = self.deal_scope.get_deal_by_playerok_id("d1")
        self.assertIsNotNone(row)
        self.assertFalse(row.paid_at_verified)
        snapshot = build_deadline_snapshot(self.deal_scope.deadline_deals(), now=self.now)
        self.assertEqual(snapshot["verified"], 0)
        self.assertEqual(snapshot["unverified_timestamp"], 1)
        self.assertEqual(snapshot["items"], [])

    def test_paid_completion_time_is_not_payment_evidence(self):
        ingest_deal(self.deal_scope, {
            "id": "d3", "direction": "OUT", "status": "PAID",
            "item_name": "С завершением", "item_price": 300,
            "created_at": "2026-12-01T10:00:00Z",
            "completed_at": "2026-12-10T08:00:00Z",
        })
        row = self.deal_scope.get_deal_by_playerok_id("d3")
        self.assertFalse(row.paid_at_verified)
        self.assertIsNone(row.paid_at)
        snapshot = build_deadline_snapshot(self.deal_scope.deadline_deals(), now=self.now)
        self.assertEqual(snapshot["unverified_timestamp"], 1)
        self.assertEqual(snapshot["items"], [])

    def test_paid_malformed_or_naive_explicit_timestamp_is_unknown(self):
        for i, value in enumerate(("not-a-time", "2026-12-10T08:00:00", "2026-12-10", True)):
            with self.subTest(value=value):
                deal_id = f"invalid-{i}"
                ingest_deal(self.deal_scope, {"id": deal_id, "direction": "OUT", "status": "PAID",
                            "paid_at": value, "completed_at": "2026-12-10T08:00:00Z"})
                row = self.deal_scope.get_deal_by_playerok_id(deal_id)
                self.assertFalse(row.paid_at_verified)
                self.assertIsNone(row.paid_at)

    def test_paid_uses_paid_at_not_created_at(self):
        ingest_deal(self.deal_scope, {
            "id": "d2", "direction": "OUT", "status": "PAID",
            "item_name": "С временем", "item_price": 200,
            "created_at": "2026-12-01T10:00:00Z",
            "paid_at": "2026-12-10T08:00:00Z",
        })
        row = self.deal_scope.get_deal_by_playerok_id("d2")
        self.assertTrue(row.paid_at_verified)
        self.assertEqual(row.paid_at, "2026-12-10T08:00:00Z")
        snapshot = build_deadline_snapshot(self.deal_scope.deadline_deals(), now=self.now)
        self.assertEqual(snapshot["verified"], 1)
        self.assertEqual(snapshot["items"][0]["deal_id"], "d2")
        self.assertEqual(snapshot["items"][0]["seconds_remaining"], 24 * 3600 - 4 * 3600)


if __name__ == "__main__":
    unittest.main()