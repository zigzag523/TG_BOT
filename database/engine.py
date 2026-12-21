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

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
# Версия миграции попадает в SQL как часть INSERT: имя файла проверяем до применения.
_MIGRATION_NAME_RE = re.compile(r"^[0-9]{3}_[a-z0-9_]+$")


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.create_function("normalize_buyer_id", 1, normalize_buyer_id, deterministic=True)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        # База содержит данные пользователей, финансовую историю и ссылки на секреты.
        # SQLite создаёт файл с учётом системного umask, но на сервере он может быть слишком широким.
        # Ужимаем права и на основном файле, и на WAL/SHM; на платформах без chmod это best effort.
        if self.path != ":memory:":
            for filename in (self.path, self.path + "-wal", self.path + "-shm"):
                try:
                    os.chmod(filename, 0o600)
                except OSError:
                    pass
        return conn

    @contextmanager
    def tx(self, write: bool = True) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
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
