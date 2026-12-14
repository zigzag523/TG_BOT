import json
import sqlite3
import unittest
from pathlib import Path

from database.engine import Database
from database.migrate_json import migrate_owner, sha256
from database.models import Plan

from tests.base import A, B, OWNER, Base

OLD_STATE = {
    "state": {"autoreply": True, "dry_run": False, "auto_confirm": True, "unknown_flag": True},
    "last_reply": {"chat1": 1.0},
    "confirmed_deals": ["D1", "D2"],
    "replied_deals": ["D1", "D3"],
    "listed_keys": ["k1", "k2"],
    "listing_drafts": {"k3": "draft-1"},
    "listing_templates": {"Основной": "tmpl-id"},
    "active_template": "Основной",
    "listing_password": "SUPER-SECRET-PASSWORD-123",
    "description_template": "Описание {style}",
    "buyer_comment_template": "",
    "default_photo": "default_photo.jpg",
}
OLD_STATS = {"version": 1, "deals": {
    "D1": {"id": "D1", "name": "Товар 1", "price": 150.0, "cat": "success",
           "paid_ts": 1764590000.0, "success_ts": 1764590100.0, "refund_ts": None, "cancel_ts": None},
    "D2": {"id": "D2", "name": "Товар 2", "price": None, "cat": "refund",
           "paid_ts": 1764590000.0, "success_ts": 1764590050.0, "refund_ts": 1764600000.0, "cancel_ts": None},
    "D3": {"id": "D3", "name": "Товар 3", "price": 90, "cat": "active",
           "paid_ts": 1764591000.0, "success_ts": None, "refund_ts": None, "cancel_ts": None},
    "BAD": {"name": "без id"},
}}


class TestMigrations(Base):
    def test_schema_migration_idempotent_and_consistent(self):
        self.assertEqual(self.db.migrate(), [])
        self.assertEqual(self.db.integrity_problems(), [])
        conn = sqlite3.connect(self.db.path)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        for t in ("users", "subscriptions", "licenses", "playerok_connections", "user_settings", "deals",
                  "processed_events", "excel_import_rows", "profit_records", "automation_tasks", "operation_logs"):
            self.assertIn(t, tables)

    def test_retired_telegram_stars_ledger_is_removed(self):
        with self.db.tx(write=False) as conn:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_star_payments'"
            ).fetchone()
            applied = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version='043_remove_telegram_stars'"
            ).fetchone()
        self.assertIsNone(row)
        self.assertIsNotNone(applied)

    def test_database_file_is_private(self):
        import os
        if os.name == "nt":
            self.skipTest("POSIX file mode is not available on Windows")
        mode = Path(self.db.path).stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_foreign_keys_enforced(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.tx() as c:
                c.execute("INSERT INTO deals(user_id, playerok_deal_id, status, category, created_at, updated_at) "
                          "VALUES (99999, 'x', 'PAID', 'active', 't', 't')")

    def test_failed_transaction_rolls_back(self):
        try:
            with self.db.tx() as c:
                c.execute("INSERT INTO users(telegram_id, created_at) VALUES (555, 't')")
                raise RuntimeError("сбой")
        except RuntimeError:
            pass
        self.assertIsNone(self.repo.find_user_by_telegram_id(555))

    def test_backup_is_consistent_and_not_overwritten(self):
        self.give(A, Plan.PRO)
        self.scope(A).record_deal("D1", "PAID", "t", 10)
        dest = self.db.backup(Path(self.tmp.name) / "bk" / "copy.db")
        copy = Database(dest)
        self.assertEqual(copy.integrity_problems(), [])
        conn = sqlite3.connect(dest)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM deals").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 3)
        conn.close()
        with self.assertRaises(FileExistsError):
            self.db.backup(dest)


class TestOwnerJsonMigration(Base):
    def setUp(self):
        super().setUp()
        self.dir = Path(self.tmp.name)
        self.state_path, self.stats_path = self.dir / "bot_state_fixed.json", self.dir / "sales_stats.json"
        self.state_path.write_text(json.dumps(OLD_STATE, ensure_ascii=False), encoding="utf-8")
        self.stats_path.write_text(json.dumps(OLD_STATS, ensure_ascii=False), encoding="utf-8")
        self.hashes = (sha256(self.state_path), sha256(self.stats_path))
        self.run_kwargs = dict(repo=self.repo, config=self.config, state_path=self.state_path,
                               stats_path=self.stats_path, backup_root=self.dir / "backups")

    def test_dry_run_changes_nothing(self):
        before = len(self.scope(OWNER).list_deals())
        report = migrate_owner(**self.run_kwargs, dry_run=True)
        self.assertEqual((report["deals"], report["events"]), (3, 4))
        self.assertIsNone(report["backup"])
        self.assertEqual(len(self.scope(OWNER).list_deals()), before)
        self.assertFalse((self.dir / "backups").exists())

    def test_migration_moves_only_owner_data_and_verifies(self):
        self.scope(A).record_deal("A-1", "PAID", "t", 5)
        report = migrate_owner(**self.run_kwargs)
        self.assertFalse(report["verified"], report["problems"])  # BAD без ID пропущена: перенос неполный
        self.assertTrue(any("пропущена" in p for p in report["problems"]))
        owner = self.scope(OWNER)
        deals = {d.playerok_deal_id: d for d in owner.list_deals()}
        self.assertEqual(set(deals), {"D1", "D2", "D3"})
        self.assertEqual((deals["D1"].category, deals["D1"].status, deals["D1"].price), ("success", "CONFIRMED", 150.0))
        self.assertEqual(deals["D2"].category, "refund")
        self.assertIsNone(deals["D2"].price)
        self.assertEqual(deals["D3"].status, "PAID")
        self.assertTrue(deals["D1"].success_at.endswith("Z"))
        settings = owner.get_settings()
        self.assertEqual(settings["flags"], {"autoreply": True, "dry_run": False, "auto_confirm": True})
        self.assertEqual(settings["legacy_listing"]["active_template"], "Основной")
        self.assertNotIn("buyer_comment_template", settings["legacy_listing"])  # пустое не переносим
        self.assertFalse(owner.claim_event("auto_reply", "D3"))                 # события перенесены
        self.assertFalse(owner.claim_event("auto_confirm", "D2"))
        # данные других пользователей не тронуты
        self.assertEqual([d.playerok_deal_id for d in self.scope(A).list_deals()], ["A-1"])
        self.assertEqual(self.scope(B).list_deals(), [])
        self.assertEqual(self.scope(A).get_settings(), {})

    def test_secrets_are_not_migrated(self):
        migrate_owner(**self.run_kwargs)
        conn = sqlite3.connect(self.db.path)
        dump = "\n".join(conn.iterdump())
        conn.close()
        self.assertNotIn("SUPER-SECRET-PASSWORD-123", dump)
        self.assertNotIn("listing_password", dump)

    def test_originals_untouched_and_backup_valid(self):
        report = migrate_owner(**self.run_kwargs)
        self.assertEqual((sha256(self.state_path), sha256(self.stats_path)), self.hashes)
        backup = Path(report["backup"])
        manifest = json.loads((backup / "MANIFEST.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["bot_state_fixed.json"], self.hashes[0])
        self.assertEqual(sha256(backup / "sales_stats.json"), self.hashes[1])

    def test_rerun_is_idempotent(self):
        migrate_owner(**self.run_kwargs)
        first = [(d.playerok_deal_id, d.category) for d in self.scope(OWNER).list_deals()]
        report = migrate_owner(**self.run_kwargs)
        self.assertFalse(report["verified"], report["problems"])  # пропущенная BAD остаётся проблемой и при повторе
        self.assertEqual(len(list((self.dir / "backups").iterdir())), 2)   # каждая копия — отдельная папка
        self.assertEqual([(d.playerok_deal_id, d.category) for d in self.scope(OWNER).list_deals()], first)

    def test_existing_newer_data_is_not_overwritten(self):
        owner = self.scope(OWNER)
        owner.record_deal("D1", "PAID", "Новее", 999)
        migrate_owner(**self.run_kwargs)
        d1 = owner.get_deal_by_playerok_id("D1")
        self.assertEqual((d1.category, d1.price), ("active", 999.0))

    def test_corrupt_json_aborts_before_any_write(self):
        self.stats_path.write_text("{oops", encoding="utf-8")
        with self.assertRaises(ValueError):
            migrate_owner(**self.run_kwargs)
        self.assertEqual(self.scope(OWNER).list_deals(), [])
        self.assertFalse((self.dir / "backups").exists())

    def test_missing_files_are_fine(self):
        report = migrate_owner(self.repo, self.config, self.dir / "nope.json", None, self.dir / "backups")
        self.assertEqual((report["deals"], report["backup"]), (0, None))


if __name__ == "__main__":
    unittest.main()
