"""Данные одного пользователя `UserScope`: идемпотентность событий и строк импорта Excel.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

import json
from datetime import timedelta

from .support import iso

class ScopeEventsMixin:
    """Идемпотентность событий и строк импорта Excel."""

    def claim_fulfillment(self, binding, deal_id: str) -> int | None:
        """Reserve once before lookup. A crash or uncertain outcome leaves a permanent hold."""
        account = binding.playerok_account_id
        if not account or not deal_id or binding.id != self.connection_id or binding.user_id != self.user_id:
            return None
        # Independent of connection row/relogin. JSON prevents delimiter collisions
        # and avoids the numeric prefix rewritten on account reconnection.
        key = json.dumps(["playerok", account, deal_id], separators=(",", ":"))
        with self._db.tx() as c:  # BEGIN IMMEDIATE serializes all three states across workers.
            if not self._fulfillment_source(c, binding):
                return None
            if c.execute("SELECT 1 FROM processed_events WHERE user_id=? AND event_id=? "
                         "AND event_type IN ('fulfillment_hold','fulfillment_local','fulfillment_kosell')",
                         (self.user_id, key)).fetchone():
                return None
            return c.execute("INSERT INTO processed_events(user_id,event_id,event_type,processed_at) "
                             "VALUES(?,?,'fulfillment_hold',?)", (self.user_id, key, self._now())).lastrowid

    def _fulfillment_source(self, c, binding):
        return c.execute(
            "SELECT 1 FROM playerok_connections WHERE user_id=? AND id=? AND connection_status='active' "
            "AND playerok_account_id=? AND encrypted_credentials_reference=?",
            (self.user_id, self.connection_id, binding.playerok_account_id, binding.credentials_ref),
        ).fetchone()

    def decide_fulfillment(self, claim: int, binding, deal_id: str, item_id: str, status: str, mapped: bool) -> str:
        """Only the winner may change its hold to one dispatch, never to a receipt."""
        key = json.dumps(["playerok", binding.playerok_account_id, deal_id], separators=(",", ":"))
        args = (self.user_id, self.connection_id, deal_id)
        with self._db.tx() as c:
            if not self._fulfillment_source(c, binding):
                return "hold"
            paid = c.execute("SELECT status,item_id,paid_at_verified,paid_at FROM deals "
                             "WHERE user_id=? AND connection_id=? AND playerok_deal_id=?", args).fetchone()
            if not paid or paid["status"] != status or paid["item_id"] != item_id:
                return "hold"
            # Pre-upgrade attempts already belong to a handler. Do not revive
            # uncertain provider work, or fall through to a newly selected route.
            # KOSell journals stay on the original row when the verified
            # account is added again. Include disabled connections as well.
            if c.execute(
                "SELECT 1 FROM playerok_connections pc WHERE pc.user_id=? AND pc.playerok_account_id=? "
                "AND (EXISTS (SELECT 1 FROM kosell_fulfillments f WHERE f.user_id=pc.user_id "
                "AND f.connection_id=pc.id AND f.playerok_deal_id=?) "
                "OR EXISTS (SELECT 1 FROM kosell_offline_fulfillments o WHERE o.user_id=pc.user_id "
                "AND o.connection_id=pc.id AND o.playerok_deal_id=?))",
                (self.user_id, binding.playerok_account_id, deal_id, deal_id),
            ).fetchone():
                return "hold"
            prior = c.execute("SELECT status FROM customer_deliveries WHERE user_id=? AND connection_id=? "
                              "AND playerok_deal_id=?", args).fetchone()
            if prior:
                return "review" if prior["status"] == "sent" and mapped is False else "hold"
            mappings = c.execute(
                "SELECT updated_at FROM kosell_listing_mappings WHERE user_id=? AND connection_id=? "
                "AND playerok_item_id=? AND enabled=1 UNION ALL "
                "SELECT updated_at FROM kosell_offline_listing_mappings WHERE user_id=? AND connection_id=? "
                "AND playerok_item_id=? AND enabled=1", (self.user_id, self.connection_id, item_id) * 2,
            ).fetchall()
            if mappings:
                if not paid["paid_at_verified"] or not paid["paid_at"]:
                    return "hold"
                if mapped != any(row["updated_at"] <= paid["paid_at"] for row in mappings):
                    return "hold"
            if mapped is True and status == "PAID" and mappings:
                route = "kosell"
            elif mapped is False:
                route = "local"
            else:
                return "hold"
            changed = c.execute("UPDATE processed_events SET event_type=? WHERE id=? AND user_id=? "
                                "AND event_id=? AND event_type='fulfillment_hold'",
                                ("fulfillment_" + route, claim, self.user_id, key))
            return route if changed.rowcount == 1 else "hold"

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
