"""Данные одного пользователя `UserScope`: блокировки и восстановление незавершённых операций.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

import re


class ScopeRecoveryMixin:
    """Блокировки и восстановление незавершённых операций."""

    def recovery_lock_acquire(self, lock_name: str, owner_token: str, lease_until: str) -> bool:
        """Межпроцессный lease: только один recovery на пользователя и подключение."""
        now = self._now()
        name, token = str(lock_name)[:40], str(owner_token)[:80]
        if not name or not token:
            return False
        with self._db.tx() as c:
            cur = c.execute(
                "INSERT INTO recovery_locks(user_id,connection_key,lock_name,owner_token,lease_until,updated_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(user_id,connection_key,lock_name) DO UPDATE SET "
                "owner_token=excluded.owner_token,lease_until=excluded.lease_until,updated_at=excluded.updated_at "
                "WHERE recovery_locks.lease_until<=? OR recovery_locks.owner_token=excluded.owner_token",
                (self.user_id, self.connection_id or 0, name, token, str(lease_until), now, now),
            )
            return cur.rowcount == 1

    def recovery_lock_renew(self, lock_name: str, owner_token: str, lease_until: str) -> bool:
        with self._db.tx() as c:
            return c.execute(
                "UPDATE recovery_locks SET lease_until=?,updated_at=? WHERE user_id=? AND connection_key=? "
                "AND lock_name=? AND owner_token=?",
                (str(lease_until), self._now(), self.user_id, self.connection_id or 0,
                 str(lock_name)[:40], str(owner_token)[:80]),
            ).rowcount == 1

    def recovery_lock_release(self, lock_name: str, owner_token: str) -> bool:
        with self._db.tx() as c:
            return c.execute(
                "DELETE FROM recovery_locks WHERE user_id=? AND connection_key=? AND lock_name=? AND owner_token=?",
                (self.user_id, self.connection_id or 0, str(lock_name)[:40], str(owner_token)[:80]),
            ).rowcount == 1

    def operation_attempt_begin(self, operation_type: str, operation_key: str) -> int:
        """Создаёт неизменяемую запись о новой попытке восстановления без пользовательских секретов."""
        allowed = {"pricing", "relist", "recreate", "customer_delivery", "service_delivery"}
        kind, key = str(operation_type), str(operation_key)[:128]
        if kind not in allowed or not key:
            raise ValueError("Некорректный тип или ключ попытки операции.")
        connection_key = self.connection_id or 0
        now = self._now()
        with self._db.tx() as c:
            row = c.execute(
                "SELECT COALESCE(MAX(attempt_no),0)+1 AS next_no FROM operation_attempts "
                "WHERE user_id=? AND connection_key=? AND operation_type=? AND operation_key=?",
                (self.user_id, connection_key, kind, key),
            ).fetchone()
            attempt_no = int(row["next_no"])
            cur = c.execute(
                "INSERT INTO operation_attempts(user_id,connection_id,connection_key,operation_type,operation_key,"
                "attempt_no,status,started_at) VALUES (?,?,?,?,?,?,'started',?)",
                (self.user_id, self.connection_id, connection_key, kind, key, attempt_no, now),
            )
            return int(cur.lastrowid)

    def operation_attempt_finish(self, attempt_id: int, status: str, error_code: str = "") -> bool:
        if status not in {"succeeded", "failed", "unknown", "skipped"}:
            raise ValueError("Недопустимый результат попытки операции.")
        # Только короткие идентификаторы: произвольный текст исключения/ответ Playerok не сохраняем.
        raw_error = str(error_code or "")
        safe_error = raw_error if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", raw_error) else "unspecified_error"
        with self._db.tx() as c:
            return c.execute(
                "UPDATE operation_attempts SET status=?,error_code=?,finished_at=? "
                "WHERE id=? AND user_id=? AND connection_key=? AND status='started'",
                (status, safe_error, self._now(), int(attempt_id), self.user_id, self.connection_id or 0),
            ).rowcount == 1

    def operation_attempts_attention(self, stale_before: str) -> dict[str, int]:
        """Состояния последних попыток по операциям; прежняя ошибка снимается новой успешной попыткой."""
        with self._db.tx(write=False) as c:
            row = c.execute(
                "WITH latest AS (SELECT a.* FROM operation_attempts a WHERE a.user_id=? AND a.connection_key=? "
                "AND a.id=(SELECT MAX(b.id) FROM operation_attempts b WHERE b.user_id=a.user_id "
                "AND b.connection_key=a.connection_key AND b.operation_type=a.operation_type "
                "AND b.operation_key=a.operation_key)) "
                "SELECT SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed, "
                "SUM(CASE WHEN status='unknown' THEN 1 ELSE 0 END) AS unknown, "
                "SUM(CASE WHEN status='started' AND started_at<=? THEN 1 ELSE 0 END) AS interrupted "
                "FROM latest",
                (self.user_id, self.connection_id or 0, str(stale_before)),
            ).fetchone()
        return {key: int(row[key] or 0) for key in ("failed", "unknown", "interrupted")}

    def recovery_attempt_candidates(self, operation_type: str, older_than: str, limit: int = 20) -> list[dict]:
        """Возвращает безопасные ключи операций, доступных для сверки/повтора."""
        kind = str(operation_type)
        bounded = min(100, max(1, int(limit)))
        if kind == "relist":
            return self.relist_recovery_pending(older_than, bounded)
        if kind == "recreate":
            with self._db.tx(write=False) as c:
                return [dict(r) for r in c.execute(
                    "SELECT old_item_id,new_item_id,status,backup_json,updated_at FROM recreate_operations "
                    "WHERE user_id=? AND (? IS NULL OR connection_id=?) AND updated_at<=? AND "
                    "(status IN ('created','published','approved') OR (status='unknown' AND backup_json!='{}')) "
                    "ORDER BY updated_at LIMIT ?",
                    (self.user_id, *self._cxp, str(older_than), bounded),
                )]
        if kind == "pricing":
            with self._db.tx(write=False) as c:
                return [dict(r) for r in c.execute(
                    "SELECT id,item_id,status,attempts,updated_at FROM price_changes WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status='applying' AND updated_at<=? "
                    "ORDER BY updated_at LIMIT ?",
                    (self.user_id, *self._cxp, str(older_than), bounded),
                )]
        if kind == "customer_delivery":
            with self._db.tx(write=False) as c:
                return [dict(r) for r in c.execute(
                    "SELECT id,playerok_deal_id,item_id,status,attempts,updated_at FROM customer_deliveries "
                    "WHERE user_id=? AND (? IS NULL OR connection_id=?) AND status IN ('sending','failed') "
                    "AND updated_at<=? ORDER BY updated_at LIMIT ?",
                    (self.user_id, *self._cxp, str(older_than), bounded),
                )]
        return []

    def relist_recovery_pending(self, older_than: str, limit: int = 20) -> list[dict]:
        bounded = min(100, max(1, int(limit)))
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT item_id,status,error,updated_at FROM relist_operations WHERE user_id=? "
                "AND (? IS NULL OR connection_id=?) AND status IN ('started','unknown') AND updated_at<=? "
                "ORDER BY updated_at LIMIT ?",
                (self.user_id, *self._cxp, str(older_than), bounded),
            )]

    def price_claim_stale(self, limit: int, stale_before: str) -> list[dict]:
        """Захватывает только зависшие applying; _apply выполнит read-before-write и verify-after-write."""
        now, out = self._now(), []
        bounded = min(100, max(1, int(limit)))
        with self._db.tx() as c:
            rows = c.execute(
                "SELECT id FROM price_changes WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND status='applying' AND updated_at<=? ORDER BY updated_at LIMIT ?",
                (self.user_id, *self._cxp, str(stale_before), bounded),
            ).fetchall()
            for row in rows:
                changed = c.execute(
                    "UPDATE price_changes SET attempts=attempts+1,updated_at=? WHERE id=? AND user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status='applying' AND updated_at<=?",
                    (now, row["id"], self.user_id, *self._cxp, str(stale_before)),
                ).rowcount
                if changed:
                    fresh = c.execute(
                        "SELECT * FROM price_changes WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                        (row["id"], self.user_id, *self._cxp),
                    ).fetchone()
                    if fresh:
                        out.append(dict(fresh))
        return out

    def recover_stale_customer_sending(self, older_than: str) -> int:
        """После падения pending безопасно повторяется после проверки сделки, sending -> unknown."""
        now = self._now()
        with self._db.tx() as c:
            # pending означает: выдача зарезервирована, но запрос отправки ещё не был захвачен.
            # Её можно вернуть в failed: CustomerDelivery.retry_failed сначала перепроверит сделку.
            pending_rows = c.execute(
                "SELECT playerok_deal_id FROM customer_deliveries WHERE user_id=? "
                "AND (? IS NULL OR connection_id=?) AND status='pending' AND updated_at<?",
                (self.user_id, *self._cxp, str(older_than)),
            ).fetchall()
            pending_ids = [str(row["playerok_deal_id"]) for row in pending_rows]
            if pending_ids:
                c.execute(
                    "UPDATE customer_deliveries SET status='failed',error='interrupted_before_send',updated_at=?, "
                    "next_attempt_at=NULL WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                    "AND status='pending' AND updated_at<?",
                    (now, self.user_id, *self._cxp, str(older_than)),
                )

            # sending может означать, что API уже принял сообщение. Повтор запрещён.
            sending_rows = c.execute(
                "SELECT playerok_deal_id FROM customer_deliveries WHERE user_id=? "
                "AND (? IS NULL OR connection_id=?) AND status='sending' AND updated_at<?",
                (self.user_id, *self._cxp, str(older_than)),
            ).fetchall()
            sending_ids = [str(row["playerok_deal_id"]) for row in sending_rows]
            if sending_ids:
                c.execute(
                    "UPDATE customer_deliveries SET status='unknown',error='interrupted',updated_at=? "
                    "WHERE user_id=? AND (? IS NULL OR connection_id=?) AND status='sending' AND updated_at<?",
                    (now, self.user_id, *self._cxp, str(older_than)),
                )
                c.executemany(
                    "UPDATE customer_delivery_stock_items SET status='unknown',updated_at=? WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status='reserved' AND deal_id=?",
                    [(now, self.user_id, *self._cxp, deal_id) for deal_id in sending_ids],
                )
            return len(pending_ids) + len(sending_ids)
