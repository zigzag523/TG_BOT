"""Системные операции `Repository`: очереди выдачи: цифровые товары и автовыдача.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

from collections.abc import Callable

from ..models import Plan
from ..fulfillment_fence import procurement_exists_for_connection

from .delivery_proof import BINDING_PROVEN, CLAIMABLE, SOURCE_PROVEN
from .support import (
    DeliveryBindingChanged,
    DeliveryStockEmpty,
    DeliveryTemplateChanged,
    redact,
)


class RepositoryDeliveryMixin:
    """Очереди выдачи: цифровые товары и автовыдача."""

    def begin_customer_delivery(self, user_id: int, deal_id: str, item_id: str, chat_id: str,
                                secret_ref: str, stock_key: str | None = None,
                                connection_id: int | None = None, *, require_current_template: bool = False,
                                guard: Callable[[], bool] | None = None,
                                actor_telegram_id: int | None = None) -> tuple[int, bool]:
        with self.db.tx(durable=True) as c:
            c.create_function("stock_utc", 0, self.now_iso)
            # BEGIN IMMEDIATE prevents changes while the read-only permission
            # service checks the same database and we reserve the exact source.
            if guard is not None and not guard():
                raise DeliveryBindingChanged
            if procurement_exists_for_connection(c,user_id,connection_id,str(deal_id)):
                raise DeliveryBindingChanged
            row = c.execute(
                "SELECT id FROM customer_deliveries WHERE user_id=? AND playerok_deal_id=? "
                "AND (? IS NULL OR connection_id=?)",
                (user_id, str(deal_id), connection_id, connection_id),
            ).fetchone()
            if row:
                return int(row["id"]), False
            now = self.now_iso()
            delivery_key = str(stock_key or item_id)
            stock = c.execute("SELECT stock_left,stock_mode,enabled,secret_ref FROM customer_delivery_items WHERE user_id=? AND item_id=? "
                              "AND (? IS NULL OR connection_id=?)",
                              (user_id, delivery_key, connection_id, connection_id)).fetchone()
            if require_current_template and (stock is None or not stock["enabled"] or stock["secret_ref"] != str(secret_ref)):
                raise DeliveryTemplateChanged(delivery_key)
            requested_expiry = c.execute(
                "SELECT 1 FROM customer_stock_expiry_policy p JOIN playerok_connections a "
                "ON a.user_id=p.user_id AND a.playerok_account_id=p.account_id "
                "WHERE p.user_id=? AND a.id=? AND p.template_item_id=?",
                (user_id, connection_id, item_id),
            ).fetchone()
            if requested_expiry and (delivery_key != str(item_id) or not stock or stock["stock_mode"] != "pool"):
                raise DeliveryStockEmpty(item_id)
            selected_secret_ref = str(secret_ref)
            expiry_controlled = False
            if stock is not None and stock["stock_mode"] == "pool":
                pool_row = c.execute(
                    "SELECT s.id,s.secret_ref,v.policy_version FROM customer_delivery_stock_items s "
                    "JOIN customer_stock_eligibility v ON v.id=s.id AND v.eligible AND v.connection_status='active' "
                    "WHERE s.user_id=? AND s.template_item_id=? AND s.connection_id=? AND s.status='available' "
                    "AND (v.policy_version IS NULL OR (s.template_item_id=? AND ?=?)) "
                    "ORDER BY v.expires_at IS NULL, v.expires_at, s.id LIMIT 1",
                    (user_id, delivery_key, connection_id, item_id, secret_ref, stock["secret_ref"]),
                ).fetchone()
                if pool_row is None:
                    raise DeliveryStockEmpty(delivery_key)
                expiry_controlled = pool_row["policy_version"] is not None
                reserved = c.execute(
                    "UPDATE customer_delivery_stock_items SET status='reserved',variant_writer=1,expiry_writer=1,deal_id=?,updated_at=? "
                    "WHERE id=? AND user_id=? AND status='available' AND (? IS NULL OR connection_id=?)",
                    (str(deal_id), now, int(pool_row["id"]), user_id, connection_id, connection_id),
                ).rowcount
                if reserved != 1:
                    raise DeliveryStockEmpty(delivery_key)
                selected_secret_ref = str(pool_row["secret_ref"])
            elif stock is not None and stock["stock_left"] is not None:
                if stock["stock_left"] <= 0:
                    raise DeliveryStockEmpty(delivery_key)
                c.execute("UPDATE customer_delivery_items SET stock_left=stock_left-1, updated_at=? "
                          "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                          (now, user_id, delivery_key, connection_id, connection_id))
            cur = c.execute(
                "INSERT INTO customer_deliveries(user_id,connection_id,playerok_deal_id,item_id,chat_id,secret_ref,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (user_id, connection_id, str(deal_id), str(item_id), str(chat_id), selected_secret_ref, now, now),
            )
            # Capture only at first insertion, under the same write lock as the guard.
            # Internal owner-only reservations default to the store owner's identity.
            c.execute(
                "INSERT INTO customer_delivery_bindings(delivery_id,user_id,connection_id,playerok_deal_id,"
                "playerok_account_id,credentials_ref,actor_telegram_id) "
                "SELECT ?,p.user_id,p.id,?,p.playerok_account_id,p.encrypted_credentials_reference,"
                "COALESCE(?,u.telegram_id) FROM playerok_connections p JOIN users u ON u.id=p.user_id "
                "WHERE p.user_id=? AND p.id=? AND p.connection_status='active' "
                "AND p.playerok_account_id<>'' AND trim(p.playerok_account_id)=p.playerok_account_id "
                "AND p.encrypted_credentials_reference<>'' "
                "AND trim(p.encrypted_credentials_reference)=p.encrypted_credentials_reference",
                (cur.lastrowid, str(deal_id), actor_telegram_id, user_id, connection_id),
            )
            # Validate the actual reserved source before committing the decrement.
            # A failed check rolls back both the queue insert and the reservation.
            if (require_current_template or expiry_controlled or (stock and stock["stock_left"] is not None)) and not c.execute(
                "SELECT 1 FROM customer_deliveries d WHERE d.id=? AND d.user_id=? AND d.connection_id=? AND "
                + SOURCE_PROVEN, (cur.lastrowid, user_id, connection_id),
            ).fetchone():
                raise DeliveryTemplateChanged(delivery_key)
            return int(cur.lastrowid), True

    def claim_customer_delivery(self, delivery_id: int, user_id: int, max_attempts: int = 5,
                                connection_id: int | None = None, *,
                                guard: Callable[[], bool] | None = None, new_only: bool = False,
                                actor_telegram_id: int | None = None) -> dict | None:
        """Claim only pending or known-unsent failed rows, in the exact queue scope."""
        now = self.now_iso()
        with self.db.tx(durable=True) as c:
            c.create_function("stock_utc", 0, self.now_iso)
            if guard is not None and not guard():
                return None
            if c.execute(
                "UPDATE customer_deliveries AS d SET status='sending',variant_attempt=attempts+1,expiry_attempt=attempts+1,attempts=attempts+1,updated_at=? "
                "WHERE d.id=? AND d.user_id=? AND d.connection_id=? AND d.attempts < ? "
                "AND (? = 0 OR d.status='pending') "
                "AND (? IS NULL OR EXISTS (SELECT 1 FROM customer_delivery_bindings b "
                "WHERE b.delivery_id=d.id AND b.actor_telegram_id=?)) "
                "AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?) AND " + CLAIMABLE,
                (now, delivery_id, user_id, connection_id, max_attempts, int(new_only),
                 actor_telegram_id, actor_telegram_id, now),
            ).rowcount != 1:
                return None
            updated = c.execute(
                "SELECT d.*,p.playerok_account_id AS claim_account, "
                "(SELECT l.expiry_template_ref FROM customer_stock_history h "
                "JOIN customer_stock_lot_units u ON u.history_id=h.id JOIN customer_stock_lots l ON l.id=u.lot_id "
                "WHERE h.user_id=d.user_id AND h.secret_ref=d.secret_ref) AS expiry_pool_ref, "
                "(SELECT v.expires_at FROM customer_stock_eligibility v JOIN customer_delivery_stock_items s "
                "ON s.id=v.id WHERE s.user_id=d.user_id AND s.connection_id=d.connection_id "
                "AND s.secret_ref=d.secret_ref AND s.deal_id=d.playerok_deal_id) AS activation_deadline, "
                "(SELECT t.item_id FROM customer_delivery_items t WHERE t.user_id=d.user_id "
                "AND t.connection_id=d.connection_id AND t.secret_ref=d.secret_ref "
                "AND t.stock_mode='static' AND t.stock_left IS NOT NULL) AS limited_template "
                "FROM customer_deliveries d "
                "JOIN playerok_connections p ON p.user_id=d.user_id AND p.id=d.connection_id "
                "WHERE d.id=? AND d.user_id=? AND d.connection_id=?",
                (delivery_id, user_id, connection_id),
            ).fetchone()
            return dict(updated) if updated else None

    def customer_delivery_claim_current(self, record: dict, *, guard: Callable[[], bool] | None = None) -> bool:
        """Recheck the attempt and its source after awaits, without reading secrets."""
        with self.db.tx(write=guard is not None) as c:
            c.create_function("stock_utc", 0, self.now_iso)
            if guard is not None and not guard():
                return False
            return c.execute(
                "SELECT 1 FROM customer_deliveries d JOIN playerok_connections p "
                "ON p.user_id=d.user_id AND p.id=d.connection_id "
                "WHERE d.id=? AND d.user_id=? AND d.connection_id=? AND p.playerok_account_id=? "
                "AND d.status='sending' AND d.attempts=? AND d.playerok_deal_id=? "
                "AND d.secret_ref=? AND d.item_id=? AND d.chat_id=? AND " + SOURCE_PROVEN,
                (record["id"], record["user_id"], record["connection_id"], record["claim_account"],
                 record["attempts"], record["playerok_deal_id"], record["secret_ref"],
                 record["item_id"], record["chat_id"]),
            ).fetchone() is not None

    def finish_customer_delivery(self, delivery_id: int, user_id: int, status: str, error: str = "",
                                 next_attempt_at: str | None = None, connection_id: int | None = None, *,
                                 expected_attempt: int | None = None, retry_attempt_id: int | None = None) -> bool:
        """Commit queue, reserved stock and retry outcome together for the claimed attempt."""
        if status not in ("sent", "failed", "unknown", "abandoned"):
            raise ValueError("Недопустимый статус выдачи.")
        now = self.now_iso()
        with self.db.tx(durable=True) as c:
            # A delayed worker must never replace a recovery decision or a newer claim.
            updated = c.execute(
                "UPDATE customer_deliveries SET status=?,error=?,next_attempt_at=?,sent_at=?,updated_at=? "
                "WHERE id=? AND user_id=? AND connection_id IS ? "
                "AND status IN ('pending','sending','failed') "
                "AND (? IS NULL OR (status='sending' AND attempts=?))",
                (status, redact(error), next_attempt_at, now if status == "sent" else None,
                 now, delivery_id, user_id, connection_id, expected_attempt, expected_attempt),
            ).rowcount == 1
            if updated and status in {"sent", "unknown", "abandoned"}:
                c.execute(
                    "UPDATE customer_delivery_stock_items SET status=?,updated_at=? WHERE user_id=? "
                    "AND connection_id IS ? AND status='reserved' AND deal_id=("
                    "SELECT playerok_deal_id FROM customer_deliveries WHERE id=? AND user_id=? AND connection_id IS ?)",
                    (status, now, user_id, connection_id, delivery_id, user_id, connection_id),
                )
            if updated and status == "sent" and type(expected_attempt) is int and expected_attempt > 0:
                # Freeze cost only for the just-completed exact claimed send.
                # Existing history without a receipt, unknown outcomes and
                # ambiguous/missing lot evidence are never reconstructed.
                c.execute("""
                    INSERT INTO customer_stock_consumption_receipts(history_id,lot_id,user_id,account_id,
                        original_connection_id,delivery_id,playerok_deal_id,item_id,template_item_id,
                        attempt,sent_at,currency,unit_cost_minor)
                    SELECT h.id,l.id,d.user_id,h.account_id,d.connection_id,d.id,d.playerok_deal_id,d.item_id,
                           s.template_item_id,d.attempts,d.sent_at,l.currency,l.unit_cost_minor
                    FROM customer_deliveries d JOIN customer_delivery_bindings b
                      ON b.delivery_id=d.id AND b.user_id=d.user_id AND b.connection_id=d.connection_id
                      AND b.playerok_deal_id=d.playerok_deal_id
                    JOIN customer_delivery_stock_items s ON s.user_id=d.user_id
                      AND s.connection_id=d.connection_id AND s.deal_id=d.playerok_deal_id AND s.secret_ref=d.secret_ref
                    JOIN customer_stock_history h ON h.id=s.history_id AND h.user_id=d.user_id
                      AND h.account_id=b.playerok_account_id AND h.secret_ref=s.secret_ref
                    JOIN customer_stock_lot_units u ON u.history_id=h.id
                    JOIN customer_stock_lots l ON l.id=u.lot_id AND l.user_id=h.user_id AND l.account_id=h.account_id
                      AND l.template_item_id=s.template_item_id AND l.version=1 AND l.currency='RUB'
                    WHERE d.id=? AND d.user_id=? AND d.connection_id=? AND d.attempts=? AND d.status='sent'
                      AND d.sent_at=? AND s.status='sent' AND s.updated_at=d.sent_at
                      AND 1=(SELECT COUNT(*) FROM customer_delivery_stock_items other WHERE other.user_id=d.user_id
                        AND other.connection_id=d.connection_id AND other.deal_id=d.playerok_deal_id)
                      AND NOT EXISTS (SELECT 1 FROM customer_stock_consumption_receipts r WHERE r.history_id=h.id
                        OR (r.user_id=d.user_id AND r.account_id=h.account_id
                            AND r.playerok_deal_id=d.playerok_deal_id))
                """, (delivery_id, user_id, connection_id, expected_attempt, now))
            if retry_attempt_id is not None:
                succeeded = updated and status == "sent"
                c.execute(
                    "UPDATE operation_attempts SET status=?,error_code=?,finished_at=? "
                    "WHERE id=? AND user_id=? AND connection_key=? AND operation_type='customer_delivery' "
                    "AND operation_key=? AND status='started'",
                    ("succeeded" if succeeded else "unknown", "" if succeeded else "delivery_unknown", now,
                     retry_attempt_id, user_id, connection_id or 0, str(delivery_id)),
                )
            return updated

    def customer_delivery_sent_current(self, user_id: int, connection_id: int, deal_id: str,
                                       item_id: str, chat_id: str, *, guard: Callable[[], bool]) -> bool:
        """Only attribute a historical success to its exact original store and deal."""
        with self.db.tx() as c:
            return guard() and c.execute(
                "SELECT 1 FROM customer_deliveries d WHERE d.user_id=? AND d.connection_id=? "
                "AND d.playerok_deal_id=? AND d.item_id=? AND d.chat_id=? AND d.status='sent' "
                "AND d.sent_at IS NOT NULL AND " + BINDING_PROVEN,
                (user_id, connection_id, deal_id, item_id, chat_id),
            ).fetchone() is not None

    def get_customer_delivery(self, user_id: int, deal_id: str,
                              connection_id: int | None = None) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute(
                "SELECT * FROM customer_deliveries WHERE user_id=? AND playerok_deal_id=? "
                "AND (? IS NULL OR connection_id=?)",
                (user_id, str(deal_id), connection_id, connection_id),
            ).fetchone()
            return dict(row) if row else None

    def recover_stale_customer_sending(self, older_than: str) -> int:
        """Процесс упал во время отправки: исход неизвестен; безопасного автоповтора нет."""
        with self.db.tx() as c:
            return c.execute("UPDATE customer_deliveries SET status='unknown', error='interrupted' "
                             "WHERE status='sending' AND updated_at < ?", (older_than,)).rowcount

    def due_customer_deliveries(self, user_id: int, max_attempts: int = 5,
                                connection_id: int | None = None, *, actor_telegram_id: int | None = None) -> list[int]:
        now = self.now_iso()
        with self.db.tx(write=False) as c:
            c.create_function("stock_utc", 0, self.now_iso)
            rows = c.execute(
                "SELECT d.id FROM customer_deliveries d WHERE d.user_id=? AND d.status='failed' AND d.attempts < ? "
                "AND d.connection_id=? AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?) "
                "AND (? IS NULL OR EXISTS (SELECT 1 FROM customer_delivery_bindings b "
                "WHERE b.delivery_id=d.id AND b.actor_telegram_id=?)) "
                "AND " + CLAIMABLE + " ORDER BY d.id",
                (user_id, max_attempts, connection_id, now, actor_telegram_id, actor_telegram_id),
            ).fetchall()
            return [int(row["id"]) for row in rows]

    def begin_delivery(self, deal_id: str, item_id: str, buyer_id: str | None, chat_id: str, code_hash: str, hint: str,
                       plan: Plan, days: int, code_ref: str) -> tuple[int, bool]:
        """Атомарно создаёт лицензию и запись о выдаче. Повторная сделка -> (id, False) без новой лицензии."""
        with self.db.tx(durable=True) as c:
            # This legacy system-owner journal lacks account scope. A matching
            # immutable exact marketplace purchase must not issue another code.
            if c.execute("SELECT 1 FROM procurement_purchases WHERE deal_id=?",(deal_id,)).fetchone():
                raise DeliveryBindingChanged
            r = c.execute("SELECT id FROM license_deliveries WHERE deal_id = ?", (deal_id,)).fetchone()
            if r:
                return r["id"], False
            now = self.now_iso()
            lic = c.execute("INSERT INTO licenses(code_hash, code_hint, plan, duration_days, created_at) VALUES (?,?,?,?,?)",
                            (code_hash, hint, plan.value, days, now)).lastrowid
            cur = c.execute("INSERT INTO license_deliveries(deal_id, item_id, buyer_id, chat_id, license_id, plan, "
                            "duration_days, code_ref, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (deal_id, item_id, buyer_id, chat_id, lic, plan.value, days, code_ref, now, now))
            return cur.lastrowid, True

    def get_delivery(self, deal_id: str) -> dict | None:
        with self.db.tx(write=False) as c:
            r = c.execute("SELECT * FROM license_deliveries WHERE deal_id = ?", (str(deal_id),)).fetchone()
            return dict(r) if r else None

    def claim_delivery_for_send(self, delivery_id: int, max_attempts: int) -> dict | None:
        """Атомарно захватывает только однозначно повторяемую выдачу; unknown требует сверки."""
        now = self.now_iso()
        with self.db.tx(durable=True) as c:
            if c.execute("UPDATE license_deliveries SET status = 'sending', attempts = attempts + 1, updated_at = ? "
                         "WHERE id = ? AND status IN ('pending', 'failed') AND attempts < ? "
                         "AND (next_attempt_at IS NULL OR next_attempt_at <= ?)",
                         (now, delivery_id, max_attempts, now)).rowcount != 1:
                return None
            return dict(c.execute("SELECT * FROM license_deliveries WHERE id = ?", (delivery_id,)).fetchone())

    def finish_delivery(self, delivery_id: int, status: str, error: str = "", next_attempt_at: str | None = None) -> None:
        now = self.now_iso()
        with self.db.tx(durable=True) as c:
            c.execute("UPDATE license_deliveries SET status = ?, error = ?, next_attempt_at = ?, updated_at = ?, "
                      "sent_at = CASE WHEN ? = 'sent' THEN ? ELSE sent_at END, "
                      "code_ref = CASE WHEN ? = 'sent' THEN NULL ELSE code_ref END WHERE id = ?",
                      (status, error[:200], next_attempt_at, now, status, now, status, delivery_id))

    def due_deliveries(self, max_attempts: int, limit: int = 20) -> list[int]:
        now = self.now_iso()
        with self.db.tx(write=False) as c:
            return [r["id"] for r in c.execute(
                "SELECT id FROM license_deliveries WHERE status IN ('pending', 'failed') AND attempts < ? "
                "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY id LIMIT ?", (max_attempts, now, limit))]

    def recover_stale_sending(self, older_than: str) -> int:
        """Процесс упал во время отправки: исход неизвестен -> 'unknown' (повторим тот же код, нового не выдаём)."""
        with self.db.tx() as c:
            return c.execute("UPDATE license_deliveries SET status = 'unknown', error = 'interrupted' "
                             "WHERE status = 'sending' AND updated_at < ?", (older_than,)).rowcount

    def reset_delivery(self, delivery_id: int, *, allow_unknown: bool = False) -> bool:
        """Разрешает повтор только для известных неуспехов; unknown — лишь после явной сверки владельцем."""
        allowed = ("failed", "abandoned", "unknown") if allow_unknown else ("failed", "abandoned")
        placeholders = ",".join("?" for _ in allowed)
        with self.db.tx() as c:
            return c.execute(
                "UPDATE license_deliveries SET status = 'pending', attempts = 0, next_attempt_at = NULL, "
                "updated_at = ? WHERE id = ? AND status IN (" + placeholders + ") AND code_ref IS NOT NULL",
                (self.now_iso(), delivery_id, *allowed),
            ).rowcount == 1
