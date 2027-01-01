"""Данные одного пользователя `UserScope`: сделки, покупатели/CRM и периоды отчётов.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

from typing import Any
from collections.abc import Callable
import json

from ..models import Deal
from core.identifiers import normalize_buyer_id
from core.buyer_cohorts import MAX_COHORT_ROWS, observed_buyer_cohorts
from core.deal_safety import explicit_payment_time
from sales_stats import ALLOWED_TRANSITIONS
from sales_stats import classify_status

from .delivery_proof import select_auto_confirm_candidates
from .support import (
    _deal,
    _normalise_event_time,
    iso,
    parse_iso,
)

class ScopeDealsMixin:
    """Сделки, покупатели/CRM и периоды отчётов."""

    def record_deal(self, playerok_deal_id: Any, status: Any, item_name: str = "",
                    price: Any = None, item_id: str | None = None, success_at: Any = None,
                    paid_at: Any = None, refund_at: Any = None, cancel_at: Any = None,
                    historical: bool = False, buyer_id: str | None = None,
                    transaction_fee: Any = None, amount_basis: str | None = None,
                    confirmed_at: Any = None, *, guard: Callable[[], bool] | None = None) -> str:
        """Записывает сделку; historical=True запрещает подменять неизвестные даты временем импорта."""
        category = classify_status(status)
        deal_key = str(playerok_deal_id or "").strip()
        if not deal_key or category is None:
            return "ignored"
        try:
            value = float(price) if price is not None else None
            if value is not None and not (value >= 0 and value != float("inf")):
                value = None
        except (TypeError, ValueError):
            value = None
        try:
            fee = float(transaction_fee) if transaction_fee is not None else None
            if fee is not None and (value is None or not 0 <= fee <= value):
                fee = None
        except (TypeError, ValueError, OverflowError):
            fee = None
        basis = amount_basis if value is not None and amount_basis in ("net", "gross") else None
        if fee is not None:
            basis = "gross"
        name = " ".join(str(item_name or "").split())
        buyer = normalize_buyer_id(buyer_id)
        ts = self._now()
        paid_moment = explicit_payment_time({"paid_at": paid_at}) if category in ("active", "success") else None
        paid_source = iso(paid_moment) if paid_moment is not None else None
        # Без доказанного timestamp оплаты не подставляем время импорта/создания:
        # такой оплата неизвестна и не попадает в дедлайны/доход.
        paid_verified = bool(paid_source)
        success_source = _normalise_event_time(success_at) if category == "success" else None
        success = success_source or (ts if category == "success" and not historical else None)
        refund = _normalise_event_time(refund_at) if category == "refund" else None
        cancel = _normalise_event_time(cancel_at) if category == "cancelled" else None
        if not historical:
            if category == "refund" and refund is None:
                refund = ts
            if category == "cancelled" and cancel is None:
                cancel = ts
        with self._db.tx() as c:
            if guard is not None and not guard():
                return "binding_changed"
            row = c.execute(
                "SELECT id, status, category, item_id, item_name, price, transaction_fee, amount_basis, "
                "paid_at, paid_at_verified, paid_at_source, success_at, refund_at, cancel_at, buyer_id "
                "FROM deals WHERE user_id = ? AND playerok_deal_id = ? AND (? IS NULL OR connection_id = ?)",
                (self.user_id, deal_key, *self._cxp),
            ).fetchone()
            current = row["category"] if row else None
            # A verified API fee is the evidence for replacing the legacy net
            # amount. Never overwrite a verified sale with an incomplete event.
            better_finance = bool(row and fee is not None and (value > 0 or not row["price"]) and (
                row["transaction_fee"] is None or
                (category == "success" and current in {"active", "success"} and
                 (row["price"] != value or row["transaction_fee"] != fee))))
            # Attach evidence only to the exact observed amount. A confirmed
            # credit can supersede a provisional price, never a verified pair.
            better_basis = bool(
                row and basis and fee is None and row["transaction_fee"] is None
                and category in ("active", "success")
                and ((row["amount_basis"] is None and row["price"] in (None, value))
                     or (current == "active" and category == "success"))
            )

            def update_finance():
                if better_finance or better_basis:
                    c.execute("UPDATE deals SET price=?, transaction_fee=?, amount_basis=? WHERE user_id=? AND id=?",
                              (value, fee, basis, self.user_id, row["id"]))
                    if row["price"] != value:
                        c.execute("UPDATE profit_records SET profit=?-cost_price WHERE user_id=? AND deal_id=?",
                                  (value, self.user_id, row["id"]))
            if category == current or (category == "success" and current == "refund"):
                # Историческая синхронизация корректирует время события из API, а не время импорта.
                paid_value = paid_source
                better_paid = bool(paid_value and (not row["paid_at"] or not row["paid_at_verified"] or row["paid_at_source"] != "explicit_paid_at" or paid_value < row["paid_at"]))
                better_success = bool(success_source and success_source != row["success_at"])
                better_name = bool(name and not row["item_name"])
                better_price = (row["price"] is None and value is not None) or better_finance or better_basis
                better_item = not row["item_id"] and bool(item_id)
                better_buyer = not row["buyer_id"] and bool(buyer)
                # PAID -> SENT is a forward-only transition. A delayed historical PAID event
                # must never roll a delivered order back into the 24h reminder queue.
                active_status_rank = {"PAID": 1, "SENT": 2}
                better_status = bool(category == "active" and
                                     active_status_rank.get(str(status).strip().upper(), 0) >
                                     active_status_rank.get(str(row["status"] or "").upper(), 0))
                # История может не содержать дату события. Отсутствие значения
                # не должно стирать timestamp, ранее сохранённый из live-события.
                replace_refund = bool(historical and category == "refund" and refund is not None
                                      and refund != row["refund_at"])
                replace_cancel = bool(historical and category == "cancelled" and cancel is not None
                                      and cancel != row["cancel_at"])
                if any((better_paid, better_success, better_name, better_price, better_item,
                        replace_refund, replace_cancel, better_buyer, better_status)):
                    c.execute(
                        "UPDATE deals SET "
                        "status = CASE WHEN ? THEN ? ELSE status END, "
                        "paid_at = CASE WHEN ? THEN ? ELSE paid_at END, "
                        "paid_at_verified = CASE WHEN ? THEN 1 ELSE paid_at_verified END, "
                        "paid_at_source = CASE WHEN ? THEN 'explicit_paid_at' ELSE paid_at_source END, "
                        "success_at = CASE WHEN ? THEN ? ELSE success_at END, "
                        "refund_at = CASE WHEN ? THEN ? ELSE refund_at END, "
                        "cancel_at = CASE WHEN ? THEN ? ELSE cancel_at END, "
                        "item_name = CASE WHEN ? THEN ? ELSE item_name END, "
                        "price = COALESCE(price, ?), "
                        "item_id = CASE WHEN item_id IS NULL OR item_id = '' THEN ? ELSE item_id END, "
                        "buyer_id = CASE WHEN buyer_id IS NULL OR buyer_id = '' THEN ? ELSE buyer_id END, updated_at = ? "
                        "WHERE user_id = ? AND id = ?",
                        (int(better_status), str(status).strip().upper(), int(better_paid), paid_value,
                         int(better_paid), int(better_paid), int(better_success), success_source,
                         int(replace_refund), refund, int(replace_cancel), cancel,
                         int(better_name), name, value, item_id, buyer, ts, self.user_id, row["id"]),
                    )
                    update_finance()
                    business_update = any((better_paid, better_success, better_name, better_price, better_item,
                                           replace_refund, replace_cancel, better_buyer))
                    # Keep the established event result contract: a same-category PAID/SENT
                    # status refinement is persisted for SLA correctness but remains duplicate.
                    return "updated" if business_update else "duplicate"
                return "duplicate" if category == current else "ignored"
            if category not in ALLOWED_TRANSITIONS.get(current, set()):
                return "ignored"
            raw_status = str(status).strip().upper()
            # Use only the original confirmation time, never the observation clock.
            capture = (raw_status == "CONFIRMED" and not historical and confirmed_at is not None
                       and success_source is not None and _normalise_event_time(confirmed_at) == success_source)
            if row is None:
                inserted = c.execute(
                    "INSERT INTO deals(user_id, playerok_deal_id, item_id, item_name, status, category, price, "
                    "paid_at, success_at, refund_at, cancel_at, created_at, updated_at, connection_id, buyer_id, paid_at_verified, paid_at_source, transaction_fee, amount_basis) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self.user_id, deal_key, item_id, name, raw_status, category, value,
                     paid_source, success, refund, cancel, ts, ts, self.connection_id, buyer, int(paid_verified), "explicit_paid_at" if paid_verified else None, fee, basis))
                if capture:
                    self._capture_sale_cost(c, inserted.lastrowid, item_id, confirmed_at)
                return "new"
            c.execute(
                "UPDATE deals SET status = ?, category = ?, "
                "paid_at = CASE WHEN ? IS NULL THEN paid_at "
                "WHEN paid_at IS NULL OR paid_at_verified = 0 OR paid_at_source IS NULL OR ? < paid_at THEN ? ELSE paid_at END, "
                "paid_at_verified = CASE WHEN ? THEN 1 ELSE paid_at_verified END, "
                "paid_at_source = CASE WHEN ? THEN 'explicit_paid_at' ELSE paid_at_source END, "
                "success_at = COALESCE(?, success_at), refund_at = COALESCE(?, refund_at), "
                "cancel_at = COALESCE(?, cancel_at), item_name = CASE WHEN item_name = '' THEN ? ELSE item_name END, "
                "price = COALESCE(price, ?), "
                "item_id = CASE WHEN item_id IS NULL OR item_id = '' THEN ? ELSE item_id END, "
                "buyer_id = CASE WHEN buyer_id IS NULL OR buyer_id = '' THEN ? ELSE buyer_id END, updated_at = ? "
                "WHERE user_id = ? AND id = ?",
                (raw_status, category, paid_source, paid_source, paid_source, int(paid_verified), int(paid_verified), success, refund, cancel, name, value, item_id, buyer, ts,
                 self.user_id, row["id"]))
            update_finance()
            if capture:
                self._capture_sale_cost(c, row["id"], item_id, confirmed_at)
            return "updated"

    def import_deal(self, playerok_deal_id: str, status: str, category: str, item_name: str,
                    price: float | None, paid_at: str | None, success_at: str | None,
                    refund_at: str | None, cancel_at: str | None) -> bool:
        """Для миграции: добавляет сделку как есть; существующую не трогает. True — добавлена."""
        ts = self._now()
        with self._db.tx() as c:
            return c.execute(
                "INSERT INTO deals(user_id, playerok_deal_id, item_name, status, category, price, "
                "paid_at, success_at, refund_at, cancel_at, created_at, updated_at, connection_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(user_id, COALESCE(connection_id, 0), playerok_deal_id) DO NOTHING",
                (self.user_id, playerok_deal_id, item_name, status, category, price,
                 paid_at, success_at, refund_at, cancel_at, ts, ts, self.connection_id)).rowcount == 1

    def get_deal(self, deal_id: int) -> Deal | None:
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT * FROM deals WHERE user_id = ? AND id = ?", (self.user_id, deal_id)).fetchone()
            return _deal(r) if r else None

    def get_deal_by_playerok_id(self, playerok_deal_id: str) -> Deal | None:
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT * FROM deals WHERE user_id = ? AND playerok_deal_id = ? "
                          "AND (? IS NULL OR connection_id = ?)",
                          (self.user_id, str(playerok_deal_id), *self._cxp)).fetchone()
            return _deal(r) if r else None

    def list_deals(self, category: str | None = None, limit: int = 500) -> list[Deal]:
        with self._db.tx(write=False) as c:
            if category:
                rows = c.execute("SELECT * FROM deals WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND category = ? ORDER BY id LIMIT ?",
                                 (self.user_id, *self._cxp, category, limit))
            else:
                rows = c.execute("SELECT * FROM deals WHERE user_id = ? AND (? IS NULL OR connection_id = ?) ORDER BY id LIMIT ?",
                                 (self.user_id, *self._cxp, limit))
            return [_deal(r) for r in rows]

    def has_recent_deal(self, item_id: str, since: str) -> bool:
        """Есть ли активная/успешная сделка по товару с оплатой не раньше since (без загрузки 500 строк)."""
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT 1 FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?)"
                " AND item_id=? AND category IN ('active','success') AND paid_at IS NOT NULL AND paid_at>=? LIMIT 1",
                (self.user_id, *self._cxp, str(item_id), str(since)),
            ).fetchone()
        return row is not None

    def buyer_reminder_candidates(self, cutoff: str, limit: int = 20) -> list[dict]:
        """SENT-заказы, ожидающие подтверждения дольше интервала; только текущий аккаунт."""
        bounded = max(1, min(int(limit), 50))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT playerok_deal_id,item_id,item_name,status,buyer_id,updated_at "
                "FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND category='active' AND status='SENT' AND buyer_id IS NOT NULL AND buyer_id<>'' "
                "AND updated_at<=? ORDER BY updated_at ASC,id ASC LIMIT ?",
                (self.user_id, *self._cxp, str(cutoff), bounded),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_auto_confirm_candidates(self, limit: int = 20) -> list[Deal]:
        """Только активные сделки текущего пользователя/аккаунта, которые можно сверить на SENT."""
        if self.connection_id is None:
            return []
        bounded = max(1, min(int(limit), 100))
        with self._db.tx(write=False) as c:
            rows = select_auto_confirm_candidates(c, self.user_id, self.connection_id, bounded)
        return [_deal(row) for row in rows]

    def deals_missing_buyer_ids(self, limit: int = 12) -> list[dict]:
        bounded = max(1, min(int(limit), 30))
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT playerok_deal_id,status FROM deals WHERE user_id=? "
                "AND (? IS NULL OR connection_id=?) AND (buyer_id IS NULL OR buyer_id='') "
                "ORDER BY COALESCE(success_at,paid_at,created_at) DESC,id DESC LIMIT ?",
                (self.user_id, *self._cxp, bounded),
            )]

    def set_deal_buyer_id(self, playerok_deal_id: str, buyer_id: str) -> bool:
        buyer = normalize_buyer_id(buyer_id) or ""
        deal = str(playerok_deal_id or "").strip()[:128]
        if not buyer or not deal:
            return False
        with self._db.tx() as c:
            return c.execute(
                "UPDATE deals SET buyer_id=?,updated_at=? WHERE user_id=? "
                "AND (? IS NULL OR connection_id=?) AND playerok_deal_id=? "
                "AND (buyer_id IS NULL OR buyer_id='' OR buyer_id=?)",
                (buyer, self._now(), self.user_id, *self._cxp, deal, buyer),
            ).rowcount == 1

    def buyers_missing_public_profiles(self, checked_before: str, limit: int = 5) -> list[dict]:
        """Возвращает уникальных покупателей с просроченной/отсутствующей проверкой публичного профиля."""
        bounded = max(1, min(int(limit), 10))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT d.buyer_id, MAX(COALESCE(d.success_at,d.paid_at,d.created_at)) AS last_seen_at "
                "FROM deals d LEFT JOIN buyer_profiles p ON p.user_id=d.user_id "
                "AND COALESCE(p.connection_id,0)=COALESCE(d.connection_id,0) AND p.buyer_id=d.buyer_id "
                "WHERE d.user_id=? AND (? IS NULL OR d.connection_id=?) "
                "AND d.buyer_id IS NOT NULL AND d.buyer_id<>'' "
                "AND (p.profile_checked_at IS NULL OR p.profile_checked_at<=?) "
                "GROUP BY d.buyer_id ORDER BY last_seen_at DESC LIMIT ?",
                (self.user_id, *self._cxp, checked_before, bounded),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_buyer_public_profile(self, buyer_id: str, *, username: str | None = None,
                                  display_name: str | None = None) -> bool:
        """Кэширует только публичные имя/username; вызов фиксирует и отсутствие публичного профиля."""
        buyer = normalize_buyer_id(buyer_id) or ""
        if not buyer:
            return False
        clean_username = str(username or "").strip().lstrip("@")[:80] or None
        clean_name = " ".join(str(display_name or "").split())[:160] or None
        now = self._now()
        with self._db.tx() as c:
            return c.execute(
                "INSERT INTO buyer_profiles(user_id,connection_id,buyer_id,username,display_name,profile_checked_at,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT DO UPDATE SET "
                "username=COALESCE(excluded.username,buyer_profiles.username), "
                "display_name=COALESCE(excluded.display_name,buyer_profiles.display_name), "
                "profile_checked_at=excluded.profile_checked_at,updated_at=excluded.updated_at",
                (self.user_id, self.connection_id, buyer, clean_username, clean_name, now, now, now),
            ).rowcount == 1

    @staticmethod
    def _buyer_profile_row(row) -> dict:
        data = dict(row)
        try:
            tags = json.loads(data.pop("tags_json", "[]"))
        except (TypeError, ValueError):
            tags = []
        data["tags"] = [str(tag)[:32] for tag in tags if isinstance(tag, str) and tag.strip()][:10] \
            if isinstance(tags, list) else []
        return data

    def buyer_crm_list(self, limit: int = 100, offset: int = 0, *, sort: str = "spent") -> list[dict]:
        bounded = max(1, min(int(limit), 200))
        start = max(0, min(int(offset), 1_000_000))
        order_key = str(sort or "spent").strip().lower()
        if order_key not in {"spent", "sales", "recent", "average"}:
            raise ValueError("unsupported_buyer_sort")
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT d.buyer_id,COALESCE(p.username,'') AS buyer_username,"
                "COALESCE(p.display_name,'') AS buyer_display_name,"
                "COUNT(*) AS deals_count,"
                "SUM(CASE WHEN d.category='success' THEN 1 ELSE 0 END) AS purchase_count,"
                "SUM(CASE WHEN d.category='success' THEN 1 ELSE 0 END) AS sales_count,"
                "SUM(CASE WHEN d.category='success' THEN COALESCE(d.price,0) ELSE 0 END) AS spent_total,"
                "SUM(CASE WHEN d.category='active' THEN 1 ELSE 0 END) AS active_count,"
                "SUM(CASE WHEN d.category='refund' THEN 1 ELSE 0 END) AS refunds_count,"
                "MIN(COALESCE(d.paid_at,d.created_at)) AS first_seen_at,"
                "MAX(COALESCE(d.success_at,d.paid_at,d.created_at)) AS last_seen_at,"
                "COALESCE(p.segment,'regular') AS segment,COALESCE(p.tags_json,'[]') AS tags_json,"
                "COALESCE(p.note,'') AS note,p.updated_at AS profile_updated_at "
                "FROM deals d LEFT JOIN buyer_profiles p ON p.user_id=d.user_id "
                "AND COALESCE(p.connection_id,0)=COALESCE(d.connection_id,0) AND p.buyer_id=d.buyer_id "
                "WHERE d.user_id=? AND (? IS NULL OR d.connection_id=?) "
                "AND d.buyer_id IS NOT NULL AND d.buyer_id<>'' "
                "GROUP BY d.buyer_id,p.username,p.display_name,p.segment,p.tags_json,p.note,p.updated_at "
                # Режим сортировки передаётся параметром: SQL остаётся литералом без интерполяции,
                # а сортировка по-прежнему выполняется в SQLite до LIMIT/OFFSET.
                "ORDER BY CASE ? WHEN 'spent' THEN spent_total "
                "WHEN 'sales' THEN purchase_count "
                "WHEN 'recent' THEN last_seen_at "
                "ELSE CASE WHEN purchase_count>0 THEN 1.0*spent_total/purchase_count ELSE 0 END END DESC,"
                "purchase_count DESC,spent_total DESC,last_seen_at DESC,d.buyer_id ASC LIMIT ? OFFSET ?",
                (self.user_id, *self._cxp, order_key, bounded, start),
            ).fetchall()
        return [self._buyer_profile_row(row) for row in rows]

    def buyer_crm_coverage(self) -> dict[str, int]:
        """Покрытие Buyer CRM: все сделки, сделки с buyer_id и без него."""
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT COUNT(*) AS deals_total, "
                "SUM(CASE WHEN buyer_id IS NOT NULL AND buyer_id<>'' THEN 1 ELSE 0 END) AS with_buyer, "
                "SUM(CASE WHEN buyer_id IS NULL OR buyer_id='' THEN 1 ELSE 0 END) AS without_buyer "
                "FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?)",
                (self.user_id, *self._cxp),
            ).fetchone()
        return {key: int(row[key] or 0) for key in ("deals_total", "with_buyer", "without_buyer")}

    def buyer_cohort_snapshot(self, account_id: str, now) -> dict:
        """Read exact store, bounded current-confirmed evidence, no external calls."""
        if self.connection_id is None or not account_id:
            raise PermissionError()
        with self._db.tx(write=False) as c:
            if c.execute(
                "SELECT 1 FROM playerok_connections WHERE user_id=? AND id=? "
                "AND connection_status='active' AND playerok_account_id=?",
                (self.user_id, self.connection_id, account_id),
            ).fetchone() is None:
                raise PermissionError()
            rows = [dict(row) for row in c.execute(
                "SELECT buyer_id,paid_at,paid_at_verified,paid_at_source,price,transaction_fee,amount_basis FROM deals "
                "WHERE user_id=? AND connection_id=? AND status='CONFIRMED' AND category='success' "
                "LIMIT ?", (self.user_id, self.connection_id, MAX_COHORT_ROWS + 1),
            )]
        return observed_buyer_cohorts(rows, now)

    def buyer_crm_count(self) -> int:
        """Количество уникальных покупателей в пределах текущего UserScope/аккаунта."""
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT COUNT(DISTINCT buyer_id) AS n FROM deals WHERE user_id=? "
                "AND (? IS NULL OR connection_id=?) AND buyer_id IS NOT NULL AND buyer_id<>''",
                (self.user_id, *self._cxp),
            ).fetchone()
        return int(row["n"] or 0)

    def buyer_recent_sales(self, buyer_id: str) -> list[dict]:
        if self.connection_id is None:
            return []
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT playerok_deal_id,item_name,status,COALESCE(paid_at,created_at) AS occurred_at "
                "FROM deals WHERE user_id=? AND connection_id=? AND buyer_id=? "
                "ORDER BY occurred_at DESC, playerok_deal_id DESC LIMIT 5",
                (self.user_id, self.connection_id, buyer_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def buyer_crm_get(self, buyer_id: str) -> dict | None:
        buyer = normalize_buyer_id(buyer_id) or ""
        if not buyer:
            return None
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT d.buyer_id,COUNT(*) AS deals_count,"
                "SUM(CASE WHEN d.category='success' THEN 1 ELSE 0 END) AS purchase_count,"
                "SUM(CASE WHEN d.category='success' THEN 1 ELSE 0 END) AS sales_count,"
                "SUM(CASE WHEN d.category='success' THEN COALESCE(d.price,0) ELSE 0 END) AS spent_total,"
                "SUM(CASE WHEN d.category='active' THEN 1 ELSE 0 END) AS active_count,"
                "SUM(CASE WHEN d.category='refund' THEN 1 ELSE 0 END) AS refunds_count,"
                "MIN(COALESCE(d.paid_at,d.created_at)) AS first_seen_at,"
                "MAX(COALESCE(d.success_at,d.paid_at,d.created_at)) AS last_seen_at,"
                "COALESCE(p.segment,'regular') AS segment,COALESCE(p.tags_json,'[]') AS tags_json,"
                "COALESCE(p.note,'') AS note,p.updated_at AS profile_updated_at "
                "FROM deals d LEFT JOIN buyer_profiles p ON p.user_id=d.user_id "
                "AND COALESCE(p.connection_id,0)=COALESCE(d.connection_id,0) AND p.buyer_id=d.buyer_id "
                "WHERE d.user_id=? AND (? IS NULL OR d.connection_id=?) AND d.buyer_id=? "
                "GROUP BY d.buyer_id,p.segment,p.tags_json,p.note,p.updated_at LIMIT 1",
                (self.user_id, *self._cxp, buyer),
            ).fetchone()
        return self._buyer_profile_row(row) if row else None

    def buyer_paid_reply(self, buyer_id: str) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT r.text,r.enabled,r.updated_at,r.seller_id FROM buyer_paid_replies r "
                "JOIN playerok_connections pc ON pc.id=r.connection_id AND pc.user_id=r.user_id "
                "AND pc.playerok_account_id=r.seller_id AND pc.connection_status='active' "
                "WHERE r.user_id=? AND r.connection_id=? AND r.buyer_id=?",
                (self.user_id, self.connection_id, buyer_id),
            ).fetchone()
        return dict(row) if row else None

    def save_buyer_paid_reply(self, seller_id: str, buyer_id: str, text: str, enabled: bool) -> None:
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO buyer_paid_replies(user_id,connection_id,seller_id,buyer_id,text,enabled,updated_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(user_id,connection_id,seller_id,buyer_id) "
                "DO UPDATE SET text=excluded.text,enabled=excluded.enabled,updated_at=excluded.updated_at "
                "WHERE buyer_paid_replies.text<>excluded.text OR buyer_paid_replies.enabled<>excluded.enabled",
                (self.user_id, self.connection_id, seller_id, buyer_id, text, enabled,
                 self._repo.clock().isoformat()),
            )

    def buyer_profile_save(self, buyer_id: str, segment: str, tags: list[str], note: str) -> dict | None:
        buyer = normalize_buyer_id(buyer_id) or ""
        segment = str(segment or "regular").strip().lower()
        if segment not in {"regular", "vip", "watch", "blocked"}:
            raise ValueError("Некорректный сегмент покупателя.")
        if not buyer or self.buyer_crm_get(buyer) is None:
            return None
        clean_tags = list(dict.fromkeys(str(tag).strip()[:32] for tag in tags
                                       if isinstance(tag, str) and tag.strip()))[:10]
        clean_note = str(note or "").strip()[:500]
        now = self._now()
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO buyer_profiles(user_id,connection_id,buyer_id,segment,tags_json,note,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET segment=excluded.segment,"
                "tags_json=excluded.tags_json,note=excluded.note,updated_at=excluded.updated_at",
                (self.user_id, self.connection_id, buyer, segment,
                 json.dumps(clean_tags, ensure_ascii=False), clean_note, now, now),
            )
        return self.buyer_crm_get(buyer)

    def sales_daily_series(self, start: str, end: str) -> list[dict]:
        """Подтверждённые продажи по UTC-дням; только сделки текущего UserScope."""
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT substr(success_at,1,10) AS day,COUNT(*) AS sales_count,"
                "COALESCE(SUM(price),0) AS revenue,COUNT(price) AS priced_count,"
                "COUNT(CASE WHEN amount_basis='gross' AND price IS NOT NULL THEN 1 END) AS gross_count "
                "FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND success_at>=? AND success_at<? GROUP BY substr(success_at,1,10) ORDER BY day",
                (self.user_id, *self._cxp, start, end),
            )]

    def observed_deal_worklist(self, *, limit_per_group: int = 30) -> dict:
        """Exact, local PAID/SENT projection: first record, not payment time."""
        if self.connection_id is None or self.connection_id <= 0:
            raise ValueError("connection_required")
        if type(limit_per_group) is not int or not 1 <= limit_per_group <= 30:
            raise ValueError("invalid_worklist_limit")
        as_of = self._now()
        now = parse_iso(as_of)

        def recorded_at(value: object) -> str | None:
            if not isinstance(value, str) or len(value) != 20:
                return None
            try:
                parsed = parse_iso(value)
                return value if iso(parsed) == value and parsed <= now else None
            except (TypeError, ValueError, OverflowError):
                return None

        groups = []
        with self._db.tx(write=False) as c:
            counts = {row["status"]: int(row["n"]) for row in c.execute(
                "SELECT status,COUNT(*) AS n FROM deals WHERE user_id=? AND connection_id=? "
                "AND category='active' AND status IN ('PAID','SENT') GROUP BY status",
                (self.user_id, self.connection_id),
            )}
            for status in ("PAID", "SENT"):
                rows = c.execute(
                    "SELECT playerok_deal_id,item_name,created_at FROM deals WHERE user_id=? AND connection_id=? "
                    "AND category='active' AND status=? ORDER BY id ASC LIMIT ?",
                    (self.user_id, self.connection_id, status, limit_per_group),
                ).fetchall()
                items = [{"deal_id": str(row["playerok_deal_id"] or "")[:128],
                          "item_name": str(row["item_name"] or "")[:160],
                          "first_recorded_at": recorded_at(row["created_at"])} for row in rows]
                total = counts.get(status, 0)
                groups.append({"status": status, "local_count": total, "shown_count": len(items),
                               "truncated": total > len(items), "items": items})
        return {"as_of": as_of, "coverage": "local_history_unknown", "payment_time": "unknown",
                "deadline": "unknown", "order": "local_insert", "groups": groups}

    def deadline_deals(self, limit: int = 100) -> list[dict]:
        """Only verified PAID (not yet SENT) deals in this user/account scope."""
        safe_limit = max(1, min(int(limit), 500))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT playerok_deal_id,item_name,price,paid_at, "
                "CASE WHEN paid_at_source='explicit_paid_at' THEN paid_at_verified ELSE 0 END AS paid_at_verified,status "
                "FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND category='active' AND status='PAID' ORDER BY paid_at ASC,id ASC LIMIT ?",
                (self.user_id, *self._cxp, safe_limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def period_sold_items(self, start: str, end: str, limit: int) -> list[tuple[str, float | None, str]]:
        with self._db.tx(write=False) as c:
            return [(r["item_name"], r["price"], r["success_at"]) for r in c.execute(
                "SELECT item_name, price, success_at FROM deals WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND success_at >= ? "
                "AND success_at < ? ORDER BY success_at LIMIT ?", (self.user_id, *self._cxp, start, end, limit))]

    # Both period report queries below deliberately use literal SQL, including
    # the same receipt-proof CTE. Keep the exact evidence predicates in sync:
    # one immutable (seller, account, deal) receipt, original account binding,
    # exact listing, canonical prior send timestamp and valid RUB minor units.
    def period_profit_summary(self, start: str, end: str) -> dict[str, int | float | None]:
        """Read-only confirmed sales; local receipt cost supersedes estimate for reports only."""
        with self._db.tx(write=False) as c:
            r = c.execute("""
            WITH source AS (
                SELECT d.*, p.cost_price AS manual_cost, p.profit AS manual_profit,
                    CASE WHEN r.currency='RUB' AND typeof(r.unit_cost_minor)='integer'
                        AND r.unit_cost_minor BETWEEN 0 AND 9999999999
                        AND r.item_id=d.item_id AND d.item_id<>'' AND r.attempt>0
                        AND strftime('%Y-%m-%dT%H:%M:%SZ',r.sent_at)=r.sent_at
                        AND r.sent_at<=d.success_at
                        AND EXISTS (SELECT 1 FROM playerok_connections origin
                            WHERE origin.id=r.original_connection_id AND origin.user_id=d.user_id
                            AND origin.playerok_account_id=shop.playerok_account_id
                            AND (origin.id=shop.id OR origin.connection_status='disabled'))
                    THEN r.unit_cost_minor END AS receipt_minor
                FROM deals d LEFT JOIN profit_records p ON p.user_id=d.user_id AND p.deal_id=d.id
                LEFT JOIN playerok_connections shop ON shop.id=d.connection_id AND shop.user_id=d.user_id
                    AND shop.id=? AND shop.connection_status='active' AND trim(shop.playerok_account_id)<>''
                    AND shop.playerok_account_id=trim(shop.playerok_account_id)
                    AND trim(shop.encrypted_credentials_reference)<>''
                LEFT JOIN customer_stock_consumption_receipts r ON r.user_id=d.user_id
                    AND r.account_id=shop.playerok_account_id AND r.playerok_deal_id=d.playerok_deal_id
                WHERE d.user_id=? AND (? IS NULL OR d.connection_id=?) AND d.success_at>=? AND d.success_at<?
            ), priced AS (
                SELECT source.*,
                    CASE WHEN receipt_minor IS NOT NULL THEN receipt_minor/100.0 ELSE manual_cost END AS cost_price,
                    CASE WHEN receipt_minor IS NOT NULL THEN price-receipt_minor/100.0 ELSE manual_profit END AS profit,
                    CASE WHEN receipt_minor IS NOT NULL THEN 'receipt'
                        WHEN manual_cost IS NOT NULL THEN 'estimate' ELSE 'unknown' END AS cost_basis,
                    CASE WHEN status='CONFIRMED' AND category='success'
                        AND refund_at IS NULL AND cancel_at IS NULL THEN 1 ELSE 0 END AS intact_sale
                FROM source
            )
        """
                "SELECT COUNT(*) AS sales_count, "
                "CASE WHEN COUNT(*) = COUNT(CASE WHEN transaction_fee IS NOT NULL OR amount_basis='gross' "
                "THEN price END) THEN COALESCE(SUM(price),0) END AS revenue, "
                "COUNT(cost_price) AS costed_count, COALESCE(SUM(cost_price),0) AS recorded_cost, "
                "CASE WHEN COUNT(profit) = COUNT(CASE WHEN transaction_fee IS NOT NULL OR amount_basis='gross' "
                "THEN profit END) THEN SUM(profit) END AS gross_profit, "
                "COALESCE(SUM(CASE WHEN price IS NOT NULL AND cost_price IS NULL THEN 1 ELSE 0 END),0) AS missing_cost, "
                "COALESCE(SUM(CASE WHEN price IS NULL THEN 1 ELSE 0 END),0) AS missing_price, "
                "COUNT(CASE WHEN cost_basis='receipt' THEN 1 END) AS receipt_cost_count, "
                "COUNT(CASE WHEN cost_basis='estimate' THEN 1 END) AS estimated_cost_count, "
                "COUNT(CASE WHEN intact_sale=0 THEN 1 END) AS nonintact_count "
                "FROM priced",
                (self.connection_id, self.user_id, *self._cxp, start, end),
            ).fetchone()
            return {
                "sales_count": int(r["sales_count"]),
                "revenue": r["revenue"],
                "costed_count": int(r["costed_count"]),
                "recorded_cost": float(r["recorded_cost"]),
                "gross_profit": r["gross_profit"],
                "missing_cost": int(r["missing_cost"]),
                "missing_price": int(r["missing_price"]),
                "receipt_cost_count": int(r["receipt_cost_count"]),
                "estimated_cost_count": int(r["estimated_cost_count"]),
                "nonintact_count": int(r["nonintact_count"]),
            }

    def period_profit_rows(self, start: str, end: str) -> list[dict]:
        """Effective report cost with evidence; recorded historical cost is never overwritten."""
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute("""
            WITH source AS (
                SELECT d.*, p.cost_price AS manual_cost, p.profit AS manual_profit,
                    CASE WHEN r.currency='RUB' AND typeof(r.unit_cost_minor)='integer'
                        AND r.unit_cost_minor BETWEEN 0 AND 9999999999
                        AND r.item_id=d.item_id AND d.item_id<>'' AND r.attempt>0
                        AND strftime('%Y-%m-%dT%H:%M:%SZ',r.sent_at)=r.sent_at
                        AND r.sent_at<=d.success_at
                        AND EXISTS (SELECT 1 FROM playerok_connections origin
                            WHERE origin.id=r.original_connection_id AND origin.user_id=d.user_id
                            AND origin.playerok_account_id=shop.playerok_account_id
                            AND (origin.id=shop.id OR origin.connection_status='disabled'))
                    THEN r.unit_cost_minor END AS receipt_minor
                FROM deals d LEFT JOIN profit_records p ON p.user_id=d.user_id AND p.deal_id=d.id
                LEFT JOIN playerok_connections shop ON shop.id=d.connection_id AND shop.user_id=d.user_id
                    AND shop.id=? AND shop.connection_status='active' AND trim(shop.playerok_account_id)<>''
                    AND shop.playerok_account_id=trim(shop.playerok_account_id)
                    AND trim(shop.encrypted_credentials_reference)<>''
                LEFT JOIN customer_stock_consumption_receipts r ON r.user_id=d.user_id
                    AND r.account_id=shop.playerok_account_id AND r.playerok_deal_id=d.playerok_deal_id
                WHERE d.user_id=? AND (? IS NULL OR d.connection_id=?) AND d.success_at>=? AND d.success_at<?
            ), priced AS (
                SELECT source.*,
                    CASE WHEN receipt_minor IS NOT NULL THEN receipt_minor/100.0 ELSE manual_cost END AS cost_price,
                    CASE WHEN receipt_minor IS NOT NULL THEN price-receipt_minor/100.0 ELSE manual_profit END AS profit,
                    CASE WHEN receipt_minor IS NOT NULL THEN 'receipt'
                        WHEN manual_cost IS NOT NULL THEN 'estimate' ELSE 'unknown' END AS cost_basis,
                    CASE WHEN status='CONFIRMED' AND category='success'
                        AND refund_at IS NULL AND cancel_at IS NULL THEN 1 ELSE 0 END AS intact_sale
                FROM source
            )
        """
                "SELECT item_id,price,cost_price,transaction_fee,amount_basis,cost_basis,receipt_minor,intact_sale "
                "FROM priced WHERE price IS NOT NULL",
                (self.connection_id, self.user_id, *self._cxp, start, end))]

    def list_deal_financial_rows(self, start: str, end: str) -> list[dict]:
        """Все сделки с финансовыми полями, у которых событие попало в период пользователя."""
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT d.playerok_deal_id,d.item_id,d.item_name,d.status,d.category,d.price,"
                "CASE WHEN d.paid_at_verified=1 AND d.paid_at_source='explicit_paid_at' THEN d.paid_at END AS paid_at, "
                "d.success_at,d.refund_at,d.cancel_at,p.cost_price,p.profit,d.transaction_fee,d.amount_basis "
                "FROM deals d LEFT JOIN profit_records p ON p.user_id=d.user_id AND p.deal_id=d.id "
                "WHERE d.user_id=? AND (? IS NULL OR d.connection_id = ?) AND ((d.paid_at_verified=1 AND "
                "d.paid_at_source='explicit_paid_at' AND d.paid_at>=? AND d.paid_at<?) OR (d.success_at>=? AND d.success_at<?) "
                "OR (d.refund_at>=? AND d.refund_at<?) OR (d.cancel_at>=? AND d.cancel_at<?)) "
                "ORDER BY COALESCE(d.success_at,CASE WHEN d.paid_at_verified=1 AND "
                "d.paid_at_source='explicit_paid_at' THEN d.paid_at END,d.refund_at,d.cancel_at),d.id",
                (self.user_id, *self._cxp,start,end,start,end,start,end,start,end)).fetchall()
            return [dict(row) for row in rows]

    def confirmed_sale_times(self, start: str, end: str) -> list[dict]:
        """Минимальная выборка времён подтверждённых продаж для heatmap."""
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT success_at FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND success_at IS NOT NULL AND success_at>=? AND success_at<? ORDER BY success_at",
                (self.user_id, *self._cxp, start, end),
            ).fetchall()
        return [{"success_at": str(row["success_at"])} for row in rows]

    def list_recent_confirmed_sales_for_costing(self, limit: int = 20) -> list[dict]:
        """Последние подтверждённые продажи пользователя с внешним ID и состоянием себестоимости."""
        safe_limit = max(1, min(int(limit), 100))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT d.id AS pk, d.item_id, d.playerok_deal_id, d.item_name, d.price, d.success_at, "
                "p.cost_price, p.profit "
                "FROM deals d LEFT JOIN profit_records p ON p.user_id = d.user_id AND p.deal_id = d.id "
                "WHERE d.user_id = ? AND (? IS NULL OR d.connection_id = ?) AND d.success_at IS NOT NULL "
                "ORDER BY d.success_at DESC, d.id DESC LIMIT ?",
                (self.user_id, *self._cxp, safe_limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def active_summary(self) -> tuple[int, float, int]:
        """Оплачено и ещё не подтверждено — состояние СЕЙЧАС, без привязки к периоду."""
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price), 0) t, COALESCE(SUM(price IS NULL), 0) z FROM deals "
                          "WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND category = 'active'", (self.user_id, *self._cxp)).fetchone()
            return r["n"], float(r["t"]), int(r["z"])

    def get_deal_ref(self, pk: int) -> dict | None:
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT id, playerok_deal_id, item_id, item_name, price FROM deals "
                          "WHERE user_id = ? AND id = ? AND (? IS NULL OR connection_id = ?) AND success_at IS NOT NULL",
                (self.user_id, int(pk), *self._cxp)).fetchone()
            return dict(r) if r else None

    def clear_default_costs(self) -> int:
        """Legacy compatibility: clearing a preference never deletes historical costs."""
        return 0
