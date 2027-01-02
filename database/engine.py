"""SQLite-движок: транзакции, миграции, резервная копия.

Каждая транзакция открывает своё соединение (безопасно для потоков и asyncio.to_thread).
Для записи используется BEGIN IMMEDIATE: две записи не «перепутаются» (например, активация
одной лицензии двумя пользователями). Переход на PostgreSQL потребует заменить этот слой и
плейсхолдеры `?`; SQL в repository.py намеренно простой.
"""
from __future__ import annotations

import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from core.identifiers import normalize_buyer_id
from core.restore_quarantine import RestoreQuarantined, assert_no_sidecar, assert_unquarantined

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
# Версия миграции попадает в SQL как часть INSERT: имя файла проверяем до применения.
_MIGRATION_NAME_RE = re.compile(r"^[0-9]{3}_[a-z0-9_]+$")


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._secured_paths: set[str] = set()

    def _secure_permissions(self) -> None:
        if self.path == ":memory:":
            return
        for filename in (self.path, self.path + "-wal", self.path + "-shm"):
            if filename in self._secured_paths:
                continue
            try:
                os.chmod(filename, 0o600)
                self._secured_paths.add(filename)
            except OSError:
                pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.create_function("normalize_buyer_id", 1, normalize_buyer_id, deterministic=True)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        # WAL + NORMAL: коммиты не делают fsync на каждый запрос; при отключении
        # питания может теряться последний коммит, но база не повреждается.
        conn.execute("PRAGMA synchronous = NORMAL")
        # База содержит данные пользователей, финансовую историю и ссылки на секреты.
        # Права ужимаем один раз на файл за процесс (а не три syscall на каждую транзакцию).
        self._secure_permissions()
        return conn

    @contextmanager
    def tx(self, write: bool = True, *, durable: bool = False) -> Iterator[sqlite3.Connection]:
        """Use a FULL-synchronous WAL commit for financial/irreversible operation fences.

        Set before BEGIN on the same connection; keep ordinary reads/writes at NORMAL.
        An external call must only follow a successfully returned durable transaction.
        """
        if durable and not write:
            raise ValueError("durable transactions must be writes")
        if write:
            assert_no_sidecar(self.path)
        conn = self._connect()
        try:
            if write:
                assert_unquarantined(self.path, conn)
            else:
                try:
                    assert_unquarantined(self.path, conn)
                except RestoreQuarantined:
                    conn.execute("PRAGMA query_only=ON")
            if durable:
                conn.execute("PRAGMA synchronous = FULL")
                if conn.execute("PRAGMA synchronous").fetchone()[0] != 2:
                    raise RuntimeError("durable SQLite transaction unavailable")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    def migrate(self) -> list[str]:
        """Применяет недостающие миграции по порядку; повторный запуск безопасен."""
        assert_unquarantined(self.path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        applied_now: list[str] = []
        conn = self._connect()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
            for file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if not _MIGRATION_NAME_RE.fullmatch(file.stem):
                    raise RuntimeError(f"Некорректное имя миграции: {file.name}")
                if file.stem in done:
                    continue
                script = file.read_text(encoding="utf-8")
                # executescript сам делает COMMIT, поэтому транзакцию задаём внутри скрипта.
                try:
                    conn.executescript(
                        "BEGIN IMMEDIATE;\n" + script
                        + f"\nINSERT INTO schema_migrations(version) VALUES ('{file.stem}');\nCOMMIT;"
                    )
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                applied_now.append(file.stem)
        finally:
            conn.close()
        return applied_now

    def backup(self, dest: Path | str) -> Path:
        """Согласованная копия работающей базы (онлайн-резервирование SQLite)."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            raise FileExistsError(f"Резервная копия уже существует: {dest}")
        src = self._connect()
        try:
            dst = sqlite3.connect(str(dest))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        return dest

    def integrity_problems(self) -> list[str]:
        """Пустой список = целостность и внешние ключи в порядке."""
        conn = self._connect()
        try:
            problems = [r[0] for r in conn.execute("PRAGMA integrity_check") if r[0] != "ok"]
            problems += [f"FK: {tuple(r)}" for r in conn.execute("PRAGMA foreign_key_check")]
            return problems
        finally:
            conn.close()
