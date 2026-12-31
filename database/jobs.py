"""Устойчивое хранилище фоновых заданий Mini App (SQLite).

Задания не являются пользовательскими бизнес-данными (нет заметок, секретов, сумм),
но их состояние нужно переживать рестарт процесса. Каждая операция фильтруется по
`telegram_id` проверенной Telegram-подписи. Новая авторизованная запись также
содержит идентификатор продавца-владельца, подключение, отпечаток запроса и права.
HTTP-слой перепроверяет их при чтении и повторном запуске.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .engine import Database

STATUSES = frozenset({"running", "succeeded", "failed", "cancelled", "interrupted"})
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "interrupted"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


MAX_RESULT_CHARS = 20_000


def _encode_result(result: Any) -> str:
    """Сериализует результат так, чтобы усечение никогда не ломало JSON."""
    try:
        encoded = json.dumps(result, ensure_ascii=False)
    except (TypeError, ValueError):
        encoded = json.dumps({"message": str(result)[:2000]}, ensure_ascii=False)
    if len(encoded) <= MAX_RESULT_CHARS:
        return encoded
    if isinstance(result, dict):
        compact = {str(key)[:64]: (value[:500] if isinstance(value, str) else value)
                   for key, value in list(result.items())[:40]
                   if isinstance(value, (str, int, float, bool, type(None)))}
    else:
        compact = {"message": str(result)[:500]}
    compact["truncated"] = True
    encoded = json.dumps(compact, ensure_ascii=False)
    if len(encoded) <= MAX_RESULT_CHARS:
        return encoded
    return json.dumps({"truncated": True, "message": str(result)[:500]}, ensure_ascii=False)


class MiniAppJobStore:
    """Persisted Mini App jobs with lease-based protection against double execution."""

    def __init__(self, db: Database, clock: Callable[[], datetime] | None = None,
                 *, lease_seconds: int = 900) -> None:
        if not 30 <= int(lease_seconds) <= 86_400:
            raise ValueError("lease_seconds вне допустимого диапазона")
        self.db = db
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.lease_seconds = int(lease_seconds)

    def _now(self) -> str:
        return _iso(self._clock())

    def _lease_until(self, now: datetime) -> str:
        return _iso(now + timedelta(seconds=self.lease_seconds))

    # --- запись -----------------------------------------------------------
    def create(self, job_id: str, telegram_id: int, action: str, *,
               idempotency_key: str = "", connection_id: int | None = None,
               user_id: int | None = None, request_hash: str | None = None,
               required_features: str | None = None) -> bool:
        """Создаёт запись задания. False — такое задание уже есть (idempotency)."""
        now = self._clock()
        stamp = _iso(now)
        with self.db.tx() as conn:
            user_row = conn.execute(
                "SELECT id FROM users WHERE telegram_id = ?", (int(telegram_id),)
            ).fetchone()
            # Old keyed jobs may have executed against an unspecified store. Do not
            # replay them under a guessed scope after migration.
            if request_hash is not None and idempotency_key and conn.execute(
                "SELECT 1 FROM miniapp_jobs WHERE telegram_id=? AND action=? AND idempotency_key=? "
                "AND request_hash IS NULL",
                (int(telegram_id), str(action), str(idempotency_key)),
            ).fetchone():
                return False
            try:
                conn.execute(
                    "INSERT INTO miniapp_jobs(job_id, telegram_id, user_id, connection_id, action, status,"
                    " progress, result_json, error_code, idempotency_key, lease_until, created_at, updated_at,"
                    " request_hash, required_features)"
                    " VALUES (?,?,?,?,?, 'running', 0, NULL, NULL, ?, ?, ?, ?, ?, ?)",
                    (str(job_id), int(telegram_id), user_id if user_id is not None else (user_row["id"] if user_row else None),
                     int(connection_id) if connection_id is not None else None, str(action),
                     str(idempotency_key or ""), self._lease_until(now), stamp, stamp, request_hash, required_features),
                )
            except sqlite3.IntegrityError:
                # Повтор с тем же idempotency key: задание уже создано, вернуть его.
                return False
        return True

    def update_progress(self, job_id: str, progress: int) -> bool:
        bounded = max(0, min(int(progress), 100))
        with self.db.tx() as conn:
            return conn.execute(
                "UPDATE miniapp_jobs SET progress = ?, updated_at = ?, lease_until = ?"
                " WHERE job_id = ? AND status = 'running'",
                (bounded, self._now(), self._lease_until(self._clock()), str(job_id)),
            ).rowcount == 1

    def touch(self, job_id: str) -> bool:
        """Продлевает lease активного задания (heartbeat)."""
        with self.db.tx() as conn:
            return conn.execute(
                "UPDATE miniapp_jobs SET updated_at = ?, lease_until = ?"
                " WHERE job_id = ? AND status = 'running'",
                (self._now(), self._lease_until(self._clock()), str(job_id)),
            ).rowcount == 1

    def finish(self, job_id: str, status: str, result: dict[str, Any] | None = None,
               error_code: str | None = None) -> bool:
        if status not in TERMINAL_STATUSES:
            raise ValueError("Недопустимый конечный статус задания")
        payload = None
        if result is not None:
            payload = _encode_result(result)
        with self.db.tx() as conn:
            return conn.execute(
                "UPDATE miniapp_jobs SET status = ?, result_json = ?, error_code = ?, progress = 100,"
                " lease_until = NULL, updated_at = ? WHERE job_id = ?",
                (status, payload, (str(error_code)[:64] if error_code else None), self._now(), str(job_id)),
            ).rowcount == 1

    def interrupt_running(self, *, reason: str = "process_restart") -> int:
        """Помечает «зависшие» running-задания после рестарта как interrupted.

        Результат неизвестен: UI обязан предложить сверить состояние Playerok,
        а не повторять мутацию автоматически.
        """
        with self.db.tx() as conn:
            return conn.execute(
                "UPDATE miniapp_jobs SET status = 'interrupted', error_code = ?, lease_until = NULL,"
                " result_json = COALESCE(result_json, ?), updated_at = ? WHERE status = 'running'",
                (str(reason)[:64],
                 json.dumps({"message": "Процесс был перезапущен. Проверьте состояние товара или сделки"
                                       " в Playerok перед повторной операцией.",
                             "error": "job_interrupted"}, ensure_ascii=False),
                 self._now()),
            ).rowcount

    def prune(self, *, keep_seconds: int = 3600, limit: int = 500) -> int:
        """Удаляет завершённые задания старше TTL, не затрагивая активные."""
        if keep_seconds < 0:
            raise ValueError("keep_seconds должен быть неотрицательным")
        cutoff = _iso(self._clock() - timedelta(seconds=keep_seconds))
        with self.db.tx() as conn:
            return conn.execute(
                "DELETE FROM miniapp_jobs WHERE job_id IN ("
                " SELECT job_id FROM miniapp_jobs WHERE status <> 'running' AND updated_at < ?"
                " ORDER BY updated_at ASC LIMIT ?)",
                (cutoff, max(1, int(limit))),
            ).rowcount

    # --- чтение -----------------------------------------------------------
    def get(self, telegram_id: int, job_id: str) -> dict[str, Any] | None:
        with self.db.tx(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM miniapp_jobs WHERE job_id = ? AND telegram_id = ?",
                (str(job_id), int(telegram_id)),
            ).fetchone()
        return self._row(row) if row else None

    def find_by_idempotency(self, telegram_id: int, action: str, key: str, *,
                            connection_id: int | None = None) -> dict[str, Any] | None:
        if not key:
            return None
        with self.db.tx(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM miniapp_jobs WHERE telegram_id = ? AND action = ? AND idempotency_key = ? "
                "AND connection_id IS ?",
                (int(telegram_id), str(action), str(key), connection_id),
            ).fetchone()
        return self._row(row) if row else None

    def has_unverified_key(self, telegram_id: int, action: str, key: str) -> bool:
        if not key:
            return False
        with self.db.tx(write=False) as conn:
            return conn.execute(
                "SELECT 1 FROM miniapp_jobs WHERE telegram_id=? AND action=? AND idempotency_key=? "
                "AND request_hash IS NULL",
                (int(telegram_id), str(action), str(key)),
            ).fetchone() is not None

    def find_running(self, telegram_id: int, action: str, *, connection_id: int | None = None,
                     request_hash: str | None = None, user_id: int | None = None) -> dict[str, Any] | None:
        now = self._now()
        with self.db.tx(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM miniapp_jobs WHERE telegram_id = ? AND action = ? AND status = 'running'"
                " AND connection_id IS ? AND request_hash IS ? "
                " AND (? IS NULL OR user_id = ?) AND lease_until IS NOT NULL AND lease_until > ? "
                " ORDER BY created_at DESC LIMIT 1",
                (int(telegram_id), str(action), connection_id, request_hash, user_id, user_id, now),
            ).fetchone()
        return self._row(row) if row else None

    def count_running(self, telegram_id: int | None = None) -> int:
        with self.db.tx(write=False) as conn:
            if telegram_id is None:
                row = conn.execute("SELECT COUNT(*) AS n FROM miniapp_jobs WHERE status = 'running'").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM miniapp_jobs WHERE status = 'running' AND telegram_id = ?",
                    (int(telegram_id),),
                ).fetchone()
        return int(row["n"] or 0)

    def count_running_pair(self, telegram_id: int) -> tuple[int, int]:
        """(всего активных, активных у пользователя) одним запросом."""
        with self.db.tx(write=False) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total,"
                " SUM(CASE WHEN telegram_id = ? THEN 1 ELSE 0 END) AS own"
                " FROM miniapp_jobs WHERE status = 'running'",
                (int(telegram_id),),
            ).fetchone()
        return int(row["total"] or 0), int(row["own"] or 0)

    def recent(self, telegram_id: int, limit: int = 10, *, include_context: bool = False) -> list[dict[str, Any]]:
        bounded = min(20, max(1, int(limit)))
        with self.db.tx(write=False) as conn:
            rows = conn.execute(
                "SELECT job_id, action, status, created_at, user_id, connection_id, request_hash, required_features "
                "FROM miniapp_jobs"
                " WHERE telegram_id = ? ORDER BY created_at DESC LIMIT ?",
                (int(telegram_id), bounded),
            ).fetchall()
        return [{"job_id": row["job_id"], "action": str(row["action"]) if include_context else str(row["action"])[:32],
                 "status": str(row["status"])[:16], "created_at": row["created_at"],
                 **({key: row[key] for key in ("user_id", "connection_id", "request_hash", "required_features")}
                    if include_context else {})} for row in rows]

    def held_lease(self, job_id: str, telegram_id: int) -> bool:
        """True — задание всё ещё активно: running и lease не истёк."""
        job = self.get(telegram_id, job_id)
        if not job or job["status"] != "running":
            return False
        lease = str(job.get("lease_until") or "")
        return bool(lease) and lease > self._now()

    @staticmethod
    def _row(row) -> dict[str, Any]:
        data = dict(row)
        raw = data.pop("result_json", None)
        try:
            data["result"] = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            data["result"] = None
        return data
