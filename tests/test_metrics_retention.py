"""Ретенция: rollup метрик сохраняет историю, журналы чистятся пакетами."""
from __future__ import annotations

import asyncio
import sqlite3
import unittest

from core.maintenance import run_retention
from tests.base import A, Base


class MetricsRetentionTests(Base):
    def setUp(self):
        super().setUp()
        self.shop = self.connect_test_account(A, "seller")
        uid = self.repo.find_user_by_telegram_id(A).id
        self.scope = self.repo.scope(uid, self.shop)

    def _insert_snapshot(self, item_id, views, collected_at):
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO item_metric_snapshots"
                "(user_id,connection_id,item_id,name,price,status,views,deals,collected_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (self.scope.user_id, self.shop, item_id, item_id, 100.0, "APPROVED", views, 0, collected_at),
            )

    def test_migration_has_daily_table(self):
        conn = sqlite3.connect(self.db.path)
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='item_metric_daily'"
            ).fetchone()
            self.assertIsNotNone(row)
        finally:
            conn.close()

    def test_rollup_keeps_latest_per_day_and_deletes_only_rolled_rows(self):
        # Два снимка за день (берётся последний), снимок за другой день и свежий снимок.
        self._insert_snapshot("item-1", 10, "2026-11-01T08:00:00Z")
        self._insert_snapshot("item-1", 25, "2026-11-01T20:00:00Z")
        self._insert_snapshot("item-1", 31, "2026-11-02T12:00:00Z")
        self._insert_snapshot("item-1", 99, "2026-12-01T11:00:00Z")
        deleted = self.repo.rollup_item_metric_batch("2026-11-24T00:00:00Z", 100)
        self.assertEqual(deleted, 3)
        with self.db.tx(write=False) as c:
            daily = {
                r["day"]: (r["views"], r["captured_at"])
                for r in c.execute(
                    "SELECT day,views,captured_at FROM item_metric_daily WHERE user_id=? ORDER BY day",
                    (self.scope.user_id,),
                )
            }
            raw_count = c.execute(
                "SELECT COUNT(*) AS n FROM item_metric_snapshots WHERE user_id=?", (self.scope.user_id,)
            ).fetchone()["n"]
        self.assertEqual(daily["2026-11-01"], (25, "2026-11-01T20:00:00Z"))
        self.assertEqual(daily["2026-11-02"], (31, "2026-11-02T12:00:00Z"))
        self.assertEqual(raw_count, 1)

        # История объединяет свежие снимки и суточные агрегаты, ничего не пропадает.
        history = self.scope.item_metric_history(10)
        stamps = [row["collected_at"] for row in history]
        self.assertIn("2026-12-01T11:00:00Z", stamps)
        self.assertIn("2026-11-01T20:00:00Z", stamps)
        self.assertIn("2026-11-02T12:00:00Z", stamps)

    def test_run_retention_prunes_old_logs_and_events_but_keeps_recent(self):
        self.scope.log("old_op", "ok", "")
        self.scope.log("new_op", "ok", "")
        self.scope.claim_event("old-event", "e1")
        self.scope.claim_event("new-event", "e2")
        with self.db.tx() as c:
            c.execute(
                "UPDATE operation_logs SET created_at='2025-01-01T00:00:00Z' WHERE operation='old_op'"
            )
            c.execute(
                "UPDATE processed_events SET processed_at='2025-01-01T00:00:00Z' WHERE event_id LIKE '%e1'"
            )
        report = asyncio.run(run_retention(self.repo, self.now, batch=100))
        self.assertEqual(report["logs_deleted"], 1)
        self.assertEqual(report["events_deleted"], 1)
        with self.db.tx(write=False) as c:
            ops = {r["operation"] for r in c.execute("SELECT operation FROM operation_logs WHERE user_id=?",
                                                      (self.scope.user_id,))}
            events = {r["event_id"] for r in c.execute("SELECT event_id FROM processed_events WHERE user_id=?",
                                                       (self.scope.user_id,))}
        self.assertIn("new_op", ops)
        self.assertNotIn("old_op", ops)
        self.assertTrue(any(key.endswith("e2") for key in events))
        self.assertFalse(any(key.endswith("e1") for key in events))


    def test_retention_keeps_durable_trade_deduplication_and_unknown_outcome_guards(self):
        protected = ["excel_import_row", "buyer_confirm", "buyer_refund", "auto_confirm_unknown",
                     "auto_confirm_delivery_verified", "auto_confirm_external_required",
                     "miniapp_promotion_purchase", "miniapp_bulk_promotion"]
        for event_type in protected:
            self.scope.claim_event(event_type, f"old-{event_type}")
        self.scope.claim_event("digest", "old-digest")
        with self.db.tx() as c:
            c.execute("UPDATE processed_events SET processed_at='2025-01-01T00:00:00Z' WHERE user_id=?",
                      (self.scope.user_id,))
        report = asyncio.run(run_retention(self.repo, self.now, batch=100))
        self.assertEqual(report["events_deleted"], 1)
        for event_type in protected:
            self.assertTrue(self.scope.has_event(event_type, f"old-{event_type}"))
        self.assertFalse(self.scope.has_event("digest", "old-digest"))


if __name__ == "__main__":
    unittest.main()
