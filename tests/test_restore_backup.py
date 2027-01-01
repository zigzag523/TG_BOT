"""Восстановление из резервной копии проверяется на временных базах (не на рабочей).

Существование файла бэкапа само по себе ничего не доказывает: проверяем, что данные
возвращаются, текущая база сохраняется, битые копии отклоняются, а запущенный бот
блокирует восстановление.
"""
from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path

from core.backup import make_backup, restore_backup
from database.engine import Database
from tests.base import Base


class RestoreBackupTests(Base):
    def setUp(self):
        super().setUp()
        self.db_path = self.db.path
        self.repo.get_or_create_user(4242)
        self.backup_dir = Path(self.tmp.name) / "backups"

    def _user_ids(self, path) -> set[int]:
        conn = sqlite3.connect(str(path))
        try:
            return {row[0] for row in conn.execute("SELECT telegram_id FROM users")}
        finally:
            conn.close()

    def test_restore_returns_previous_data_and_keeps_current_db(self):
        backup = make_backup(self.db, self.backup_dir, keep=5)
        self.assertIn(4242, self._user_ids(backup))
        # Данные, которых нет в копии.
        self.repo.get_or_create_user(7777)
        self.assertIn(7777, self._user_ids(self.db_path))

        result = restore_backup(self.db_path, backup, force=True)
        self.assertEqual(self._user_ids(self.db_path), self._user_ids(backup))
        self.assertNotIn(7777, self._user_ids(self.db_path))
        safety = Path(result["safety_copy"])
        self.assertTrue(safety.exists())
        self.assertIn(7777, self._user_ids(safety))      # текущая база не потеряна

    def test_running_instance_blocks_restore(self):
        from core.instance_lock import acquire_instance_lock

        backup = make_backup(self.db, self.backup_dir, keep=5)
        handle = acquire_instance_lock(Path(self.tmp.name))
        try:
            with self.assertRaisesRegex(RuntimeError, "Остановите бота"):
                restore_backup(self.db_path, backup, lock_root=Path(self.tmp.name))
        finally:
            handle.close()
        self.assertIn(4242, self._user_ids(self.db_path))

    def test_custom_database_locked_across_separate_project_roots(self):
        from core.instance_lock import acquire_database_lock
        backup = make_backup(self.db, self.backup_dir, keep=5)
        other = Path(self.tmp.name) / "other-project"
        self.repo.get_or_create_user(7777)
        alias = Path(self.tmp.name) / "alias.db"
        alias.symlink_to(self.db_path)
        handle = acquire_database_lock(alias)
        try:
            with self.assertRaisesRegex(RuntimeError, "Остановите бота"):
                restore_backup(self.db_path, backup, lock_root=other)
            self.assertIn(7777, self._user_ids(self.db_path))
        finally:
            handle.close()
        # Both locks must be released after a failed acquisition.
        restore_backup(self.db_path, backup, lock_root=other)
        self.assertNotIn(7777, self._user_ids(self.db_path))

    def test_invalid_backup_is_rejected_before_any_change(self):
        garbage = Path(self.tmp.name) / "garbage.db"
        garbage.write_bytes(b"not a database")
        with self.assertRaises(RuntimeError):
            restore_backup(self.db_path, garbage, force=True)
        self.assertIn(4242, self._user_ids(self.db_path))

    def test_foreign_sqlite_without_migrations_is_rejected(self):
        other = Path(self.tmp.name) / "other.db"
        conn = sqlite3.connect(str(other))
        try:
            conn.execute("CREATE TABLE x(id INTEGER)")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaisesRegex(RuntimeError, "schema_migrations"):
            restore_backup(self.db_path, other, force=True)

    def test_stale_wal_is_removed_after_restore(self):
        backup = make_backup(self.db, self.backup_dir, keep=5)
        wal = Path(f"{self.db_path}-wal")
        wal.write_bytes(b"stale")
        restore_backup(self.db_path, backup, force=True)
        self.assertFalse(wal.exists())
        self.assertEqual(Database(self.db_path).integrity_problems(), [])


if __name__ == "__main__":
    unittest.main()
