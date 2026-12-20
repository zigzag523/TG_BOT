"""Данные одного пользователя `UserScope`: идемпотентность событий и строк импорта Excel.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

from datetime import timedelta

from .support import iso

class ScopeEventsMixin:
    """Идемпотентность событий и строк импорта Excel."""

    def claim_event(self, event_type: str, event_id: str) -> bool:
        """True — событие обработать должен этот вызов; False — оно уже обработано.

        Шаблон: claim -> обработка -> при ошибке release_event, чтобы событие не потерялось.
        """
        with self._db.tx() as c:
            event_key = f"{self.connection_id}:{event_id}" if self.connection_id is not None else str(event_id)
            return c.execute(
                "INSERT OR IGNORE INTO processed_events(user_id, event_id, event_type, processed_at) "
                "VALUES (?,?,?,?)", (self.user_id, event_key, event_type, self._now())).rowcount == 1

    def release_event(self, event_type: str, event_id: str) -> bool:
        with self._db.tx() as c:
            event_key = f"{self.connection_id}:{event_id}" if self.connection_id is not None else str(event_id)
            return c.execute(
                "DELETE FROM processed_events WHERE user_id = ? AND event_type = ? AND event_id = ?",
                (self.user_id, event_type, event_key)).rowcount == 1

    def has_event(self, event_type: str, event_id: str) -> bool:
        """Проверяет долговечное свидетельство события в границах текущего аккаунта."""
        event_key = f"{self.connection_id}:{event_id}" if self.connection_id is not None else str(event_id)
        with self._db.tx(write=False) as c:
            return c.execute(
                "SELECT 1 FROM processed_events WHERE user_id=? AND event_type=? AND event_id=? LIMIT 1",
                (self.user_id, str(event_type), event_key),
            ).fetchone() is not None

    def claim_event_with_ttl(self, event_type: str, event_id: str, ttl_seconds: int = 300) -> bool:
        """Аренда маркера события: после аварийного завершения зависшая операция может быть восстановлена."""
        now_dt = self._repo.clock()
        now = iso(now_dt)
        cutoff = iso(now_dt - timedelta(seconds=max(1, min(int(ttl_seconds), 86400))))
        event_key = f"{self.connection_id}:{event_id}" if self.connection_id is not None else str(event_id)
        with self._db.tx() as c:
            return c.execute(
                "INSERT INTO processed_events(user_id,event_id,event_type,processed_at) VALUES (?,?,?,?) "
                "ON CONFLICT(user_id,event_type,event_id) DO UPDATE SET processed_at=excluded.processed_at "
                "WHERE processed_events.processed_at < ?",
                (self.user_id, event_key, str(event_type), now, cutoff),
            ).rowcount == 1

    def claim_excel_import_row(self, connection_id: int, row_hash: str, row_number: int, item_name: str) -> bool:
        """Атомарно резервирует hash строки в processed_events и создаёт запись результата.

        Если процесс завершится после запроса Playerok, повторный импорт увидит claim и не создаст дубль.
        """
        event_id = f"{int(connection_id)}:{str(row_hash)}"
        now = self._now()
        with self._db.tx() as c:
            claimed = c.execute(
                "INSERT OR IGNORE INTO processed_events(user_id,event_id,event_type,processed_at) VALUES (?,?,?,?)",
                (self.user_id, event_id, "excel_import_row", now)).rowcount == 1
            if not claimed:
                return False
            c.execute(
                "INSERT INTO excel_import_rows(user_id,connection_id,row_hash,row_number,item_name,status,created_at,updated_at) "
                "VALUES (?,?,?,?,?,'processing',?,?) "
                "ON CONFLICT(user_id,connection_id,row_hash) DO UPDATE SET row_number=excluded.row_number, "
                "item_name=excluded.item_name,status='processing',new_item_id=NULL,error='',updated_at=excluded.updated_at",
                (self.user_id, int(connection_id), str(row_hash), int(row_number), str(item_name)[:140], now, now))
            return True

    def update_excel_import_row(self, connection_id: int, row_hash: str, status: str,
                                new_item_id: str | None = None, error: str = "") -> None:
        allowed = {"processing", "created_unverified", "created_verified", "not_sent", "unknown"}
        if status not in allowed:
            raise ValueError("Недопустимый статус результата импорта Excel.")
        with self._db.tx() as c:
            c.execute(
                "UPDATE excel_import_rows SET status=?,new_item_id=COALESCE(?,new_item_id),error=?,updated_at=? "
                "WHERE user_id=? AND connection_id=? AND row_hash=?",
                (status, str(new_item_id) if new_item_id else None, str(error)[:300], self._now(),
                 self.user_id, int(connection_id), str(row_hash)))

    def get_excel_import_row(self, connection_id: int, row_hash: str) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT row_number,item_name,status,new_item_id,error,created_at,updated_at FROM excel_import_rows "
                "WHERE user_id=? AND connection_id=? AND row_hash=?",
                (self.user_id, int(connection_id), str(row_hash))).fetchone()
            return dict(row) if row else None

    def excel_import_known_item_ids(self, connection_id: int) -> set[str]:
        """ID карточек, уже учтённых строками правил/импорта: их нельзя «усыновлять» как неизвестный черновик."""
        with self._db.tx(write=False) as c:
            rows = c.execute("SELECT new_item_id FROM excel_import_rows WHERE user_id=? AND connection_id=? "
                             "AND new_item_id IS NOT NULL", (self.user_id, int(connection_id))).fetchall()
        return {str(r["new_item_id"]) for r in rows}
