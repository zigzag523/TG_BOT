"""Данные одного пользователя `UserScope`: подключения Playerok и их состояние.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

import json
import sqlite3

from ..models import Connection

from .support import (
    ConnectionConflictError,
    ConnectionLimitError,
    _conn,
)

class ScopeConnectionsMixin:
    """Подключения Playerok и их состояние."""

    def add_connection(self, credentials_ref: str, max_connections: int) -> Connection:
        now = self._now()
        with self._db.tx() as c:
            used = c.execute("SELECT COUNT(*) AS n FROM playerok_connections "
                             "WHERE user_id = ? AND connection_status <> 'disabled'", (self.user_id,)).fetchone()["n"]
            if used >= max_connections:
                raise ConnectionLimitError(f"Лимит подключений: {max_connections}.")
            cur = c.execute(
                "INSERT INTO playerok_connections(user_id, encrypted_credentials_reference, created_at, updated_at) "
                "VALUES (?,?,?,?)", (self.user_id, credentials_ref, now, now))
            return _conn(c.execute("SELECT * FROM playerok_connections WHERE user_id = ? AND id = ?",
                                   (self.user_id, cur.lastrowid)).fetchone())

    def get_connection(self, connection_id: int) -> Connection | None:
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT * FROM playerok_connections WHERE user_id = ? AND id = ?",
                          (self.user_id, connection_id)).fetchone()
            return _conn(r) if r else None

    def list_connections(self, include_disabled: bool = False) -> list[Connection]:
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT * FROM playerok_connections WHERE user_id = ? AND (? OR connection_status <> 'disabled') "
                "ORDER BY id", (self.user_id, int(include_disabled)))
            return [_conn(r) for r in rows]

    def replace_connection_credentials_ref(
        self, connection_id: int, expected_ref: str | None, new_ref: str, *, verified_id: str | None = None
    ) -> bool:
        """Атомарно обновляет ссылку на зашифрованную сессию только своего подключения."""
        if not new_ref or expected_ref == new_ref or (not expected_ref and not verified_id):
            return False
        with self._db.tx() as c:
            return c.execute(
                "UPDATE playerok_connections SET encrypted_credentials_reference = ?, updated_at = ?, "
                "connection_status = CASE WHEN ? IS NULL THEN connection_status ELSE 'active' END "
                "WHERE user_id = ? AND id = ? AND encrypted_credentials_reference IS ? "
                "AND (? IS NULL OR playerok_account_id = ?) "
                "AND connection_status <> 'disabled'",
                (new_ref, self._now(), verified_id, self.user_id, int(connection_id), expected_ref, verified_id, verified_id),
            ).rowcount == 1

    def reject_verified_connection(self, connection_id: int, expected_ref: str, account_id: str) -> bool:
        """CAS an auth failure against the exact installed credential generation."""
        with self._db.tx() as c:
            return c.execute(
                "UPDATE playerok_connections SET connection_status='auth_failed',updated_at=? "
                "WHERE user_id=? AND id=? AND connection_status='active' "
                "AND encrypted_credentials_reference=? AND playerok_account_id=?",
                (self._now(), self.user_id, connection_id, expected_ref, account_id),
            ).rowcount == 1

    def disable_connection_and_take_credentials_ref(self, connection_id: int) -> str | None:
        """Отключает своё подключение и атомарно забирает текущую ссылку на секрет."""
        with self._db.tx() as c:
            row = c.execute(
                "SELECT encrypted_credentials_reference FROM playerok_connections "
                "WHERE user_id = ? AND id = ?",
                (self.user_id, int(connection_id)),
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "UPDATE playerok_connections SET connection_status = 'disabled', "
                "encrypted_credentials_reference = NULL, updated_at = ? "
                "WHERE user_id = ? AND id = ?",
                (self._now(), self.user_id, int(connection_id)),
            )
            return row["encrypted_credentials_reference"]

    def set_connection_status(self, connection_id: int, status: str, playerok_account_id: str | None = None,
                              clear_credentials_ref: bool = False) -> bool:
        try:
            with self._db.tx() as c:
                done = c.execute(
                    "UPDATE playerok_connections SET connection_status = ?, "
                    "playerok_account_id = COALESCE(?, playerok_account_id), "
                    "encrypted_credentials_reference = CASE WHEN ? THEN NULL ELSE encrypted_credentials_reference END, "
                    "updated_at = ? WHERE user_id = ? AND id = ?",
                    (status, playerok_account_id, int(clear_credentials_ref), self._now(),
                     self.user_id, connection_id)).rowcount == 1
                if done and status == "active":
                    # Первое активное подключение забирает только legacy-маркеры без
                    # account-префикса; маркеры отключённых прежних магазинов остаются отдельно.
                    c.execute(
                        "UPDATE processed_events SET event_id=? || ':' || event_id "
                        "WHERE user_id=? AND event_type NOT IN "
                        "('fulfillment_hold','fulfillment_local','fulfillment_kosell','fulfillment_procurement') "
                        "AND NOT EXISTS (SELECT 1 FROM playerok_connections pc "
                        "WHERE pc.user_id=processed_events.user_id AND "
                        "substr(processed_events.event_id,1,length(CAST(pc.id AS TEXT))+1)=CAST(pc.id AS TEXT)||':')",
                        (str(int(connection_id)), self.user_id),
                    )
                if done and status == "active" and playerok_account_id:
                    # Повторное подключение того же Playerok-аккаунта: переносим историю,
                    # очереди, шаблоны, метрики, черновики и события со старого connection_id.
                    old_ids = [int(row["id"]) for row in c.execute(
                        "SELECT id FROM playerok_connections WHERE user_id=? AND id<>? "
                        "AND playerok_account_id=? AND connection_status='disabled'",
                        (self.user_id, connection_id, playerok_account_id),
                    ).fetchall()]
                    if old_ids:
                        now = self._now()
                        for old_id in old_ids:
                            params = (connection_id, self.user_id, old_id)
                            c.execute("UPDATE deals SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute(
                                "UPDATE seller_reviews AS r SET connection_id=? WHERE user_id=? AND connection_id=? "
                                "AND NOT EXISTS (SELECT 1 FROM seller_reviews dest WHERE dest.user_id=r.user_id "
                                "AND dest.connection_id=? AND dest.review_id=r.review_id)",
                                (*params, connection_id),
                            )
                            c.execute("UPDATE items_cache SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute("UPDATE excel_import_rows SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute("UPDATE relist_operations SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute("UPDATE recreate_operations SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute("UPDATE listing_drafts SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute("UPDATE item_metric_snapshots SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            # Только вместе с переносимым шаблоном. Чужой или уже
                            # настроенный склад назначения не пополняем старыми кодами.
                            c.execute(
                                "UPDATE customer_delivery_stock_items AS stock SET connection_id=? "
                                "WHERE stock.user_id=? AND stock.connection_id=? "
                                "AND EXISTS (SELECT 1 FROM customer_delivery_items t "
                                "WHERE t.user_id=stock.user_id AND t.connection_id=stock.connection_id "
                                "AND t.item_id=stock.template_item_id) "
                                "AND NOT EXISTS (SELECT 1 FROM customer_delivery_items dest "
                                "WHERE dest.user_id=stock.user_id AND dest.connection_id=? "
                                "AND dest.item_id=stock.template_item_id)",
                                (*params, connection_id),
                            )
                            c.execute(
                                "UPDATE buyer_profiles AS profile SET connection_id=? "
                                "WHERE profile.user_id=? AND profile.connection_id=? "
                                "AND NOT EXISTS (SELECT 1 FROM buyer_profiles dest "
                                "WHERE dest.user_id=profile.user_id AND dest.connection_id=? "
                                "AND dest.buyer_id=profile.buyer_id)",
                                (*params, connection_id),
                            )
                            # При совпадении товара сохраняем шаблон/настройку нового подключения.
                            c.execute(
                                "UPDATE customer_delivery_items SET connection_id=? WHERE user_id=? AND connection_id=? "
                                "AND NOT EXISTS (SELECT 1 FROM customer_delivery_items p2 "
                                "WHERE p2.user_id=customer_delivery_items.user_id AND p2.connection_id=? "
                                "AND p2.item_id=customer_delivery_items.item_id)",
                                (connection_id, self.user_id, old_id, connection_id),
                            )
                            c.execute(
                                "UPDATE competitor_price_watches SET connection_id=? WHERE user_id=? AND connection_id=? "
                                "AND NOT EXISTS (SELECT 1 FROM competitor_price_watches p2 "
                                "WHERE p2.user_id=competitor_price_watches.user_id AND p2.connection_id=? "
                                "AND p2.item_id=competitor_price_watches.item_id)",
                                (connection_id, self.user_id, old_id, connection_id),
                            )
                            # Старые ключи событий переносятся вместе с магазином; дубликаты
                            # уже существующих ключей в новом connection_id не создаём.
                            old_prefix, new_prefix = f"{old_id}:", f"{int(connection_id)}:"
                            c.execute(
                                "DELETE FROM processed_events WHERE user_id=? "
                                "AND substr(event_id,1,?)=? AND EXISTS ("
                                "SELECT 1 FROM processed_events p2 WHERE p2.user_id=processed_events.user_id "
                                "AND p2.event_type=processed_events.event_type "
                                "AND p2.event_id=? || substr(processed_events.event_id,?))",
                                (self.user_id, len(old_prefix), old_prefix, new_prefix, len(old_prefix) + 1),
                            )
                            c.execute(
                                "UPDATE processed_events SET event_id=? || substr(event_id,?) "
                                "WHERE user_id=? AND substr(event_id,1,?)=?",
                                (new_prefix, len(old_prefix) + 1, self.user_id, len(old_prefix), old_prefix),
                            )
                            # Если новый аккаунт уже содержит изменение этого товара, старое изменение не переносим
                            # активным: повторная попытка могла бы затронуть цену после ручной правки.
                            c.execute(
                                "UPDATE price_changes SET status='cancelled',error='reconnected_duplicate',updated_at=? "
                                "WHERE user_id=? AND connection_id=? AND status IN ('queued','applying') "
                                "AND EXISTS (SELECT 1 FROM price_changes p2 WHERE p2.user_id=price_changes.user_id "
                                "AND p2.connection_id=? AND p2.item_id=price_changes.item_id AND p2.status IN ('queued','applying'))",
                                (now, self.user_id, old_id, connection_id),
                            )
                            c.execute("UPDATE price_changes SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            # История старой выдачи сохраняется, если по той же сделке уже есть запись в новом подключении.
                            c.execute(
                                "UPDATE customer_deliveries SET connection_id=? WHERE user_id=? AND connection_id=? "
                                "AND NOT EXISTS (SELECT 1 FROM customer_deliveries p2 WHERE p2.user_id=customer_deliveries.user_id "
                                "AND p2.connection_id=? AND p2.playerok_deal_id=customer_deliveries.playerok_deal_id)",
                                (connection_id, self.user_id, old_id, connection_id),
                            )
                        for task in c.execute("SELECT id,settings FROM automation_tasks WHERE user_id=?", (self.user_id,)).fetchall():
                            task_settings = json.loads(task["settings"] or "{}")
                            if task_settings.get("connection_id") in old_ids:
                                task_settings["connection_id"] = int(connection_id)
                                c.execute("UPDATE automation_tasks SET settings=? WHERE user_id=? AND id=?",
                                          (json.dumps(task_settings, ensure_ascii=False), self.user_id, int(task["id"])))
                        # Переносим account-scoped пользовательские настройки по совпавшему
                        # Playerok account_id; настройки нового подключения имеют приоритет.
                        settings_row = c.execute("SELECT settings_json FROM user_settings WHERE user_id=?",
                                                 (self.user_id,)).fetchone()
                        if settings_row:
                            all_settings = json.loads(settings_row["settings_json"] or "{}")
                            accounts = all_settings.get("accounts")
                            if isinstance(accounts, dict):
                                target = accounts.setdefault(str(int(connection_id)), {})
                                for old_id in old_ids:
                                    previous = accounts.pop(str(old_id), {})
                                    if isinstance(previous, dict):
                                        for key, value in previous.items():
                                            target.setdefault(key, value)
                                if all_settings.get("active_connection_id") in old_ids:
                                    all_settings["active_connection_id"] = int(connection_id)
                                c.execute("UPDATE user_settings SET settings_json=? WHERE user_id=?",
                                          (json.dumps(all_settings, ensure_ascii=False), self.user_id))
                return done
        except sqlite3.IntegrityError as error:
            if "playerok_account_id" in str(error):
                raise ConnectionConflictError("Этот аккаунт Playerok уже подключён другим пользователем.") from None
            raise
