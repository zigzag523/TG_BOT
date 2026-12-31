"""Данные одного пользователя `UserScope`: операции перевыставления, пересоздания и цен.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

import sqlite3


class ScopeOperationsMixin:
    """Операции перевыставления, пересоздания и цен."""

    def observed_deal_evidence(self, deal_id: str) -> dict | None:
        """Exact local observation only; disclose no raw transaction or secret data."""
        if self.connection_id is None:
            raise PermissionError("connection_required")
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT status,created_at,updated_at FROM deals "
                "WHERE user_id=? AND connection_id=? AND playerok_deal_id=? LIMIT 2",
                (self.user_id, self.connection_id, deal_id)).fetchall()
            return dict(rows[0]) if len(rows) == 1 else None

    def relist_get(self, item_id: str) -> dict | None:
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT item_id, status, error, updated_at FROM relist_operations "
                          "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                          (self.user_id, str(item_id), *self._cxp)).fetchone()
            return dict(r) if r else None

    def relist_begin(self, item_id: str) -> bool:
        """True — операцию начинает этот вызов. Невозможно, пока прошлая в состоянии started/unknown."""
        now = self._now()
        with self._db.tx() as c:
            c.execute("INSERT OR IGNORE INTO relist_operations(user_id, connection_id, item_id, status, created_at, updated_at) "
                      "VALUES (?, ?, ?, 'verified', ?, ?)", (self.user_id, self.connection_id, str(item_id), now, now))
            return c.execute("UPDATE relist_operations SET status='started',error='',updated_at=? "
                             "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?) "
                             "AND status IN ('verified','failed')",
                             (now, self.user_id, str(item_id), *self._cxp)).rowcount == 1

    def relist_finish(self, item_id: str, status: str, error: str = "") -> None:
        with self._db.tx() as c:
            c.execute("UPDATE relist_operations SET status=?,error=?,updated_at=? "
                      "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                      (status, error[:200], self._now(), self.user_id, str(item_id), *self._cxp))

    def relist_verified_count(self) -> int:
        with self._db.tx(write=False) as c:
            return c.execute("SELECT COUNT(*) AS n FROM relist_operations WHERE user_id=? "
                             "AND (? IS NULL OR connection_id=?) AND status='verified' "
                             "AND error NOT IN ('seed','checked_later')",
                             (self.user_id, *self._cxp)).fetchone()["n"]

    def customer_delivery_status(self, deal_id: str) -> str | None:
        row = self._repo.get_customer_delivery(self.user_id, str(deal_id), self.connection_id)
        return str(row["status"]) if row else None

    def recreate_get(self, old_item_id: str) -> dict | None:
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT old_item_id,new_item_id,status,backup_json,error,updated_at FROM recreate_operations "
                          "WHERE user_id=? AND old_item_id=? AND (? IS NULL OR connection_id=?)",
                          (self.user_id, str(old_item_id), *self._cxp)).fetchone()
            return dict(r) if r else None

    def recreate_begin(self, old_item_id: str, backup_json: str) -> tuple[str, dict]:
        """('new'|'resume'|'busy', строка). Резервная копия пишется ДО любой записи на площадке.

        new — операцию начинает этот вызов; resume — новая карточка уже создана, продолжаем без повторного создания;
        busy — прошлая операция started/unknown (исход неизвестен), автоматически не повторяем.
        """
        now, old_item_id = self._now(), str(old_item_id)
        with self._db.tx() as c:
            c.execute("INSERT OR IGNORE INTO recreate_operations(user_id,connection_id,old_item_id,status,backup_json,created_at,updated_at) "
                      "VALUES (?,?,?,'done','{}',?,?)", (self.user_id, self.connection_id, old_item_id, now, now))
            started = c.execute(
                "UPDATE recreate_operations SET status='started',new_item_id=NULL,backup_json=?,error='',attempts=0,updated_at=? "
                "WHERE user_id=? AND old_item_id=? AND (? IS NULL OR connection_id=?) "
                "AND (status='done' OR (status='failed' AND new_item_id IS NULL))",
                (backup_json, now, self.user_id, old_item_id, *self._cxp)).rowcount == 1
            found = c.execute(
                "SELECT old_item_id,new_item_id,status,backup_json,error,updated_at FROM recreate_operations "
                "WHERE user_id=? AND old_item_id=? AND (? IS NULL OR connection_id=?)",
                (self.user_id, old_item_id, *self._cxp),
            ).fetchone()
            if found is None:
                return "busy", {"old_item_id": old_item_id, "new_item_id": None, "status": "unknown", "backup_json": "{}"}
            row = dict(found)
        if started:
            return "new", row
        if row["status"] in ("created", "published", "approved") and row["new_item_id"]:
            return "resume", row
        return "busy", row

    def recreate_update(self, old_item_id: str, status: str, new_item_id: str | None = None, error: str = "") -> None:
        with self._db.tx() as c:
            c.execute("UPDATE recreate_operations SET status=?,new_item_id=COALESCE(?,new_item_id),error=?,updated_at=? "
                      "WHERE user_id=? AND old_item_id=? AND (? IS NULL OR connection_id=?)",
                      (status, new_item_id, error[:200], self._now(), self.user_id, str(old_item_id), *self._cxp))

    def recreate_pending(self, max_attempts: int, older_than: str, limit: int = 5) -> list[dict]:
        """Незавершённые пересоздания (новая карточка создана), которым пора повторить публикацию/проверку."""
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT old_item_id, new_item_id, status, backup_json, attempts FROM recreate_operations "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND status IN ('created','published','approved','unknown') AND new_item_id IS NOT NULL "
                "AND attempts<? AND updated_at<=? ORDER BY updated_at LIMIT ?",
                (self.user_id, *self._cxp, int(max_attempts), older_than, int(limit)))]

    def recreate_unresolved(self, older_than: str, limit: int = 5) -> list[dict]:
        """Исход создания неизвестен и ID копии не получен: кандидаты на автосверку черновиков."""
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT old_item_id,status,backup_json FROM recreate_operations WHERE user_id=? "
                "AND (? IS NULL OR connection_id=?) AND status='unknown' AND new_item_id IS NULL "
                "AND backup_json!='{}' AND updated_at<=? ORDER BY updated_at LIMIT ?",
                (self.user_id, *self._cxp, older_than, int(limit)))]

    def recreate_known_item_ids(self) -> set[str]:
        """ID карточек, уже учтённых операциями пересоздания (старые и копии): их нельзя «усыновлять» как неизвестный черновик."""
        with self._db.tx(write=False) as c:
            rows = c.execute("SELECT old_item_id,new_item_id FROM recreate_operations WHERE user_id=? "
                             "AND (? IS NULL OR connection_id=?)", (self.user_id, *self._cxp)).fetchall()
        return {str(v) for r in rows for v in (r["old_item_id"], r["new_item_id"]) if v}

    def recreate_bump(self, old_item_id: str) -> None:
        with self._db.tx() as c:
            c.execute("UPDATE recreate_operations SET attempts=attempts+1 WHERE user_id=? AND old_item_id=? "
                      "AND (? IS NULL OR connection_id=?)", (self.user_id, str(old_item_id), *self._cxp))

    def recreate_done_count(self, since: str | None = None) -> int:
        """Завершённые (done) пересоздания; since — ISO-граница по updated_at."""
        with self._db.tx(write=False) as c:
            return c.execute("SELECT COUNT(*) AS n FROM recreate_operations WHERE user_id=? "
                             "AND (? IS NULL OR connection_id=?) AND status='done' AND backup_json!='{}' AND updated_at>=?",
                             (self.user_id, *self._cxp, since or "")).fetchone()["n"]

    def recreate_blocking(self) -> list[dict]:
        """Операции с неясным исходом или в процессе: пока они есть, автозапуск пересоздания не стартует."""
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT old_item_id, new_item_id, status, error, updated_at FROM recreate_operations "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND status IN ('started','unknown','created','published','approved') ORDER BY updated_at",
                (self.user_id, *self._cxp))]

    def recreate_ack(self, old_item_id: str) -> bool:
        """Владелец проверил Playerok вручную: исход создания (копии нет/удалена) снят с блокировки. Только без new_item_id."""
        with self._db.tx() as c:
            return c.execute("UPDATE recreate_operations SET status='failed',error='acked_by_user',updated_at=? "
                             "WHERE user_id=? AND old_item_id=? AND (? IS NULL OR connection_id=?) "
                             "AND status IN ('started','unknown') AND new_item_id IS NULL",
                             (self._now(), self.user_id, str(old_item_id), *self._cxp)).rowcount == 1

    def recreate_recent(self, since: str) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT old_item_id, new_item_id, status, error, updated_at FROM recreate_operations "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) AND updated_at>=? "
                "AND backup_json!='{}' ORDER BY updated_at DESC LIMIT 50", (self.user_id, *self._cxp, since))]

    def price_enqueue(self, item_id: str, old_price: int, new_price: int, reason: str, run_at: str | None = None) -> int | None:
        """ID новой записи; None — по товару в этом аккаунте уже есть активное изменение."""
        now = self._now()
        try:
            with self._db.tx() as c:
                return c.execute(
                    "INSERT INTO price_changes(user_id,connection_id,item_id,old_price,new_price,reason,status,"
                    "next_attempt_at,created_at,updated_at) VALUES (?,?,?,?,?,?,'queued',?,?,?)",
                    (self.user_id, self.connection_id, str(item_id), int(old_price), int(new_price), reason,
                     run_at or now, now, now)).lastrowid
        except sqlite3.IntegrityError:
            return None

    def price_claim_due(self, limit: int, stale_before: str) -> list[dict]:
        """Атомарно берёт в работу только очередь текущего подключения."""
        now, out = self._now(), []
        with self._db.tx() as c:
            rows = c.execute(
                "SELECT id FROM price_changes WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND ((status='queued' AND next_attempt_at<=?) OR (status='applying' AND updated_at<=?)) "
                "ORDER BY id LIMIT ?",
                (self.user_id, *self._cxp, now, stale_before, int(limit)),
            ).fetchall()
            for row in rows:
                c.execute(
                    "UPDATE price_changes SET status='applying',attempts=attempts+1,updated_at=? "
                    "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                    (now, row["id"], self.user_id, *self._cxp),
                )
                claimed = c.execute(
                    "SELECT * FROM price_changes WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                    (row["id"], self.user_id, *self._cxp),
                ).fetchone()
                if claimed:
                    out.append(dict(claimed))
        return out

    def price_finish(self, change_id: int, status: str, error: str = "", next_attempt_at: str | None = None) -> None:
        with self._db.tx() as c:
            c.execute(
                "UPDATE price_changes SET status=?,error=?,next_attempt_at=COALESCE(?,next_attempt_at),updated_at=? "
                "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (status, error[:200], next_attempt_at, self._now(), int(change_id), self.user_id, *self._cxp),
            )

    def price_cancel(self, change_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute(
                "UPDATE price_changes SET status='cancelled',error='by_user',updated_at=? "
                "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?) AND status='queued'",
                (self._now(), int(change_id), self.user_id, *self._cxp),
            ).rowcount == 1

    def price_list(self, limit: int = 20) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT id,item_id,old_price,new_price,reason,status,attempts,error,updated_at FROM price_changes "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) ORDER BY id DESC LIMIT ?",
                (self.user_id, *self._cxp, int(limit)),
            )]
