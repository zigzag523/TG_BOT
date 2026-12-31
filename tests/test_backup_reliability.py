"""Надёжность бэкапов, SQLite-прагм, instance lock и путей запуска."""
from __future__ import annotations

import os
import tempfile
import unittest
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.backup import make_backup
from core.instance_lock import acquire_instance_lock
from database.engine import Database
from tests.base import Base

_Usage = namedtuple("usage", "total used free")


class BackupReliabilityTests(Base):
    def setUp(self):
        super().setUp()
        self.backups = Path(self.tmp.name) / "backups"

    def test_backup_creates_and_rotates_keeping_newest(self):
        base = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        paths = []
        for index in range(3):
            paths.append(make_backup(self.db, self.backups, keep=2,
                                     clock=lambda i=index: base + timedelta(seconds=i)))
            self.repo.get_or_create_user(9000 + index)
        kept = sorted(self.backups.glob("assistant-*.db"))
        self.assertEqual(len(kept), 2)
        self.assertIn(paths[-1], kept)

    def test_low_disk_space_fails_cleanly_and_keeps_existing_backups(self):
        first = make_backup(self.db, self.backups, keep=5)
        with patch("core.backup.shutil.disk_usage", return_value=_Usage(1000, 999, 1)):
            with self.assertRaisesRegex(RuntimeError, "Недостаточно свободного места"):
                make_backup(self.db, self.backups, keep=5,
                            clock=lambda: datetime(2026, 12, 2, tzinfo=timezone.utc))
        self.assertTrue(first.exists())
        self.assertEqual(len(list(self.backups.glob("assistant-*.db"))), 1)


class EngineAndLockTests(unittest.TestCase):
    def test_sqlite_uses_wal_and_normal_synchronous(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "t.db")
            db.migrate()
            conn = db._connect()
            try:
                self.assertEqual(str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
                self.assertEqual(int(conn.execute("PRAGMA synchronous").fetchone()[0]), 1)
            finally:
                conn.close()

    def test_different_project_roots_have_independent_instance_locks(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            first_root = Path(home) / "project-a"
            second_root = Path(home) / "project-b"
            first_root.mkdir()
            second_root.mkdir()
            first = acquire_instance_lock(first_root)
            try:
                second = acquire_instance_lock(second_root)
                second.close()
            finally:
                first.close()

    def test_main_resolves_paths_from_project_root_and_survives_bind_error(self):
        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        self.assertIn("os.chdir(PROJECT_ROOT)", source)
        self.assertIn("except OSError as error:", source)
        self.assertIn("miniapp_runner = None", source)
        self.assertIn('name="miniapp-tunnel-supervisor"', source)
        self.assertIn("supervise_quick_tunnel(", source)
        self.assertIn("miniapp_ready_task.cancel()", source)
        self.assertIn('service.mini_app_url = ""', source)


if __name__ == "__main__":
    unittest.main()
