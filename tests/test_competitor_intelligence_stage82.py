from __future__ import annotations

import unittest
from pathlib import Path

from database.engine import Database, MIGRATIONS_DIR
from database.models import Plan
from modules.competitor_pricing import recommend_price, cap_automatic_drop
from tests.base import A, Base


class TestCompetitorPriceRecommendations(unittest.TestCase):
    def test_undercut_and_match(self):
        undercut = recommend_price(current_price=120, competitor_price=100, strategy="undercut",
                                  adjustment=2, min_price=80)
        self.assertEqual((undercut.suggested_price, undercut.change), (98, -22))
        match = recommend_price(current_price=120, competitor_price=100, strategy="match",
                                adjustment=10, min_price=80)
        self.assertEqual(match.suggested_price, 100)

    def test_minimum_price_and_profit_floor_are_never_crossed(self):
        result = recommend_price(current_price=150, competitor_price=80, strategy="undercut",
                                  adjustment=1, min_price=100)
        self.assertEqual(result.suggested_price, 100)
        self.assertTrue(result.floor_limited)
        self.assertEqual(result.floor_price, 100)

    def test_invalid_values_fail_closed(self):
        for kwargs in (
            dict(current_price=0, competitor_price=100, strategy="match", adjustment=0, min_price=1),
            dict(current_price=10, competitor_price=100, strategy="match", adjustment=-1, min_price=1),
            dict(current_price=True, competitor_price=100, strategy="match", adjustment=0, min_price=1),
            dict(current_price=10, competitor_price=100, strategy="automatic", adjustment=0, min_price=1),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                recommend_price(**kwargs)

    def test_auto_drop_is_capped_and_never_crosses_floor_or_raises_price(self):
        self.assertEqual(cap_automatic_drop(current_price=100, target_price=50,
                                            floor_price=60, max_drop_percent=10), 90)
        self.assertEqual(cap_automatic_drop(current_price=100, target_price=85,
                                            floor_price=80, max_drop_percent=10), 90)
        self.assertEqual(cap_automatic_drop(current_price=100, target_price=95,
                                            floor_price=97, max_drop_percent=10), 97)
        self.assertEqual(cap_automatic_drop(current_price=100, target_price=110,
                                            floor_price=50, max_drop_percent=10), 100)
        for values in (
            dict(current_price=True, target_price=50, floor_price=1, max_drop_percent=10),
            dict(current_price=100, target_price=50, floor_price=1, max_drop_percent=0),
            dict(current_price=100, target_price=50, floor_price=1, max_drop_percent=26),
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                cap_automatic_drop(**values)


class TestCompetitorRuleRepository(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.connection_a = self.connect_test_account(A, "seller-a")
        self.connection_b = self.connect_test_account(A, "seller-b")
        uid = self.repo.find_user_by_telegram_id(A).id
        self.scope_a = self.repo.scope(uid, self.connection_a)
        self.scope_b = self.repo.scope(uid, self.connection_b)

    def test_rule_is_bound_to_watch_user_and_connection(self):
        watch_id = self.scope_a.competitor_watch_add("competitor-1", "Competition", 100, 5)
        self.assertTrue(self.scope_a.competitor_price_rule_save(
            watch_id, "own-item-1", "undercut", 2, 75, 20, True, 8
        ))
        rule = self.scope_a.competitor_price_rule_get(watch_id)
        self.assertEqual(rule["own_item_id"], "own-item-1")
        self.assertEqual((rule["auto_apply"], rule["max_drop_percent"]), (1, 8))
        self.assertIsNone(self.scope_b.competitor_price_rule_get(watch_id))
        self.assertEqual(self.scope_b.competitor_price_rules(), [])
        self.assertFalse(self.scope_b.competitor_price_rule_remove(watch_id))

    def test_rule_is_removed_when_watch_is_removed(self):
        watch_id = self.scope_a.competitor_watch_add("competitor-2", "Competition 2", 200, 5)
        self.scope_a.competitor_price_rule_save(watch_id, "own-item-2", "match", 0, 100, None)
        self.assertTrue(self.scope_a.competitor_watch_remove(watch_id))
        self.assertIsNone(self.scope_a.competitor_price_rule_get(watch_id))

    def test_invalid_rule_values_are_rejected(self):
        watch_id = self.scope_a.competitor_watch_add("competitor-3", "Competition 3", 200, 5)
        for args in (("own", "auto", 1, 1, None), ("own", "match", -1, 1, None),
                     ("own", "match", 1, 0, None), ("own", "match", 1, 100, -1)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.scope_a.competitor_price_rule_save(watch_id, *args)
        with self.assertRaises(ValueError):
            self.scope_a.competitor_price_rule_save(watch_id, "own", "match", 1, 100, None, True, 26)

    def test_migration_028_preserves_existing_price_queue_rows(self):
        legacy_db = Database(Path(self.tmp.name) / "before_028.sqlite")
        conn = legacy_db._connect()
        try:
            conn.execute(
                "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            for migration in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if migration.stem == "028_competitor_price_queue_reason":
                    break
                conn.executescript(
                    "BEGIN IMMEDIATE;\n" + migration.read_text(encoding="utf-8")
                    + f"\nINSERT INTO schema_migrations(version) VALUES ('{migration.stem}');\nCOMMIT;"
                )
            conn.execute(
                "INSERT INTO users(telegram_id,created_at) VALUES (?,?)", (9090, "2026-12-01T00:00:00Z")
            )
            user_id = int(conn.execute("SELECT id FROM users WHERE telegram_id=9090").fetchone()[0])
            conn.execute(
                "INSERT INTO price_changes(user_id,item_id,old_price,new_price,reason,status,attempts,next_attempt_at,error,created_at,updated_at,connection_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (user_id, "legacy-item", 100, 90, "manual", "queued", 2,
                 "2026-12-01T00:00:00Z", "retry", "2026-11-30T00:00:00Z", "2026-12-01T00:00:00Z"),
            )
            migration = MIGRATIONS_DIR / "028_competitor_price_queue_reason.sql"
            conn.executescript(
                "BEGIN IMMEDIATE;\n" + migration.read_text(encoding="utf-8")
                + "\nINSERT INTO schema_migrations(version) VALUES ('028_competitor_price_queue_reason');\nCOMMIT;"
            )
            row = conn.execute("SELECT * FROM price_changes WHERE user_id=? AND item_id='legacy-item'", (user_id,)).fetchone()
            self.assertEqual((row["old_price"], row["new_price"], row["reason"], row["status"], row["attempts"], row["error"]),
                             (100, 90, "manual", "queued", 2, "retry"))
            conn.execute(
                "INSERT INTO price_changes(user_id,item_id,old_price,new_price,reason,status,next_attempt_at,created_at,updated_at,connection_id) "
                "VALUES (?,?,?,?,?,'queued',?,?,?,NULL)",
                (user_id, "new-item", 120, 117, "competitor_recommendation", "2026-12-01T00:00:00Z",
                 "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
            )
        finally:
            conn.close()

    def test_migration_037_preserves_queue_rows_and_adds_auto_reason(self):
        legacy_db = Database(Path(self.tmp.name) / "before_037.sqlite")
        conn = legacy_db._connect()
        try:
            conn.execute(
                "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            for migration in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if migration.stem == "037_competitor_auto_repricing":
                    break
                conn.executescript(
                    "BEGIN IMMEDIATE;\n" + migration.read_text(encoding="utf-8")
                    + f"\nINSERT INTO schema_migrations(version) VALUES ('{migration.stem}');\nCOMMIT;"
                )
            conn.execute(
                "INSERT INTO users(telegram_id,created_at) VALUES (?,?)", (9191, "2026-12-01T00:00:00Z")
            )
            user_id = int(conn.execute("SELECT id FROM users WHERE telegram_id=9191").fetchone()[0])
            conn.execute(
                "INSERT INTO price_changes(user_id,item_id,old_price,new_price,reason,status,attempts,next_attempt_at,error,created_at,updated_at,connection_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (user_id, "pending-before-037", 100, 90, "competitor_recommendation", "queued", 1,
                 "2026-12-01T00:00:00Z", "", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
            )
            migration = MIGRATIONS_DIR / "037_competitor_auto_repricing.sql"
            conn.executescript(
                "BEGIN IMMEDIATE;\n" + migration.read_text(encoding="utf-8")
                + "\nINSERT INTO schema_migrations(version) VALUES ('037_competitor_auto_repricing');\nCOMMIT;"
            )
            row = conn.execute(
                "SELECT old_price,new_price,reason,status,attempts FROM price_changes WHERE item_id='pending-before-037'"
            ).fetchone()
            self.assertEqual(tuple(row), (100, 90, "competitor_recommendation", "queued", 1))
            conn.execute(
                "INSERT INTO price_changes(user_id,item_id,old_price,new_price,reason,status,next_attempt_at,created_at,updated_at,connection_id) "
                "VALUES (?,?,?,?,?,'queued',?,?,?,NULL)",
                (user_id, "auto-after-037", 100, 90, "competitor_auto_reprice", "2026-12-01T00:00:00Z",
                 "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
            )
        finally:
            conn.close()

    def test_migration_027_is_applied_and_has_expected_tables(self):
        with self.db.tx(write=False) as conn:
            version = conn.execute("SELECT 1 FROM schema_migrations WHERE version='027_competitor_intelligence_and_stock_pools'").fetchone()
            queue_reason_migration = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version='028_competitor_price_queue_reason'"
            ).fetchone()
            tables = {row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
        self.assertIsNotNone(version)
        self.assertIsNotNone(queue_reason_migration)
        self.assertIn("competitor_price_rules", tables)
        self.assertIn("customer_delivery_stock_items", tables)
