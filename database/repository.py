"""Доступ к данным.

Правило изоляции: данные пользователя доступны ТОЛЬКО через UserScope, а каждый его SQL-запрос
содержит условие по user_id (это проверяет тест). Repository содержит лишь системные операции
(пользователи, лицензии, подписки), которые вызываются сервисами core/, а не обработчиками.
"""
from __future__ import annotations

import json
import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from sales_stats import ALLOWED_TRANSITIONS, classify_status
from core.identifiers import is_uuid

from .engine import Database
from .models import DEFAULT_FEATURES_BY_PLAN, Connection, Deal, License, Plan, Subscription, Task, User

MAX_SETTINGS_BYTES = 64 * 1024
# Настройки, которые у каждого аккаунта Playerok свои (хранятся в settings["accounts"][<connection_id>]).
ACCOUNT_KEYS = ("balance", "sales_sync", "sales_sync_cursor", "buyer_crm_sync_at", "stock_auto_pause",
                "seller_review_sync_at", "seller_review_sync_error", "seller_review_sync_cursor",
                "seller_review_sync_partial", "own_items_catalog_synced_at")


def account_label(conn: Connection, index: int) -> str:
    """Короткая подпись аккаунта для кнопок и уведомлений: «Аккаунт 2 (…fcda)»."""
    tail = (conn.playerok_account_id or "")[-4:]
    return f"Аккаунт {index} (…{tail})" if tail else f"Аккаунт {index}"
MAX_LOG_DETAILS = 500
_SECRET_RE = re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}|[A-Za-z0-9_-]{32,}")


class LicenseError(Exception):
    """Базовая ошибка лицензии."""


class LicenseNotFound(LicenseError): ...
class LicenseAlreadyUsed(LicenseError): ...
class LicenseRevoked(LicenseError): ...
class UserBlockedError(LicenseError): ...
class ConnectionLimitError(Exception): ...
class ConnectionConflictError(Exception): ...
class DealNotFound(Exception): ...
class DeliveryStockEmpty(Exception): ...   # лимит выдач по шаблону исчерпан; выдача по сделке не создаётся


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _safe_metric_counter(value: Any) -> int | None:
    """Playerok counters are optional external data; malformed values are stored as NULL."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
        if (not number.is_finite() or number < 0 or number != number.to_integral_value()
                or number > 9_223_372_036_854_775_807):
            return None
        return int(number)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None


def _normalise_event_time(value: Any) -> str | None:
    """ISO-время Playerok -> UTC; некорректное/пустое значение не подменяем догадкой."""
    if value is None or value == "":
        return None
    try:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return iso(moment)
    except (TypeError, ValueError, OverflowError):
        return None


def redact(text: Any) -> str:
    """Убирает длинные токеноподобные строки из текста журнала."""
    return _SECRET_RE.sub("[скрыто]", " ".join(str(text or "").split()))[:MAX_LOG_DETAILS]


def _user(r: sqlite3.Row) -> User:
    return User(r["id"], r["telegram_id"], r["created_at"], r["status"])


def _license(r: sqlite3.Row) -> License:
    return License(r["id"], r["code_hint"], Plan(r["plan"]), r["duration_days"], r["status"],
                   r["created_at"], r["activated_by"], r["activated_at"])


def _sub(r: sqlite3.Row) -> Subscription:
    features = tuple(json.loads(r["enabled_features"])) if "enabled_features" in r.keys() else ()
    return Subscription(r["id"], r["user_id"], r["license_id"], Plan(r["plan"]),
                        r["starts_at"], r["expires_at"], r["status"], features)


def _conn(r: sqlite3.Row) -> Connection:
    return Connection(r["id"], r["user_id"], r["encrypted_credentials_reference"],
                      r["playerok_account_id"], r["connection_status"], r["created_at"], r["updated_at"])


def _deal(r: sqlite3.Row) -> Deal:
    return Deal(r["id"], r["user_id"], r["playerok_deal_id"], r["item_id"], r["item_name"],
                r["status"], r["category"], r["price"], r["paid_at"], r["success_at"],
                r["refund_at"], r["cancel_at"], r["buyer_id"] if "buyer_id" in r.keys() else None,
                bool(r["paid_at_verified"]) if "paid_at_verified" in r.keys() else False)


def _task(r: sqlite3.Row) -> Task:
    return Task(r["id"], r["user_id"], r["task_type"], json.loads(r["settings"]), bool(r["enabled"]))


class Repository:
    """Системные операции (не привязаны к одному пользователю)."""

    def __init__(self, db: Database, clock: Callable[[], datetime] = utcnow):
        self.db = db
        self.clock = clock

    def now_iso(self) -> str:
        return iso(self.clock())

    # --- пользователи ---
    def get_or_create_user(self, telegram_id: int) -> User:
        with self.db.tx() as c:
            c.execute("INSERT OR IGNORE INTO users(telegram_id, created_at) VALUES (?, ?)",
                      (int(telegram_id), self.now_iso()))
            return _user(c.execute("SELECT * FROM users WHERE telegram_id = ?", (int(telegram_id),)).fetchone())

    def trial_eligible(self, user_id: int) -> bool:
        """Пробный период возможен: пользователь активен и подписок у него не было вообще."""
        with self.db.tx(write=False) as c:
            u = c.execute("SELECT status FROM users WHERE id = ?", (user_id,)).fetchone()
            return (u is not None and u["status"] == "active"
                    and c.execute("SELECT 1 FROM subscriptions WHERE user_id = ? LIMIT 1", (user_id,)).fetchone() is None)

    def claim_trial(self, user_id: int, account_id: str, days: int) -> Subscription | None:
        """Пробный START: один раз на Playerok-профиль и только пользователю без подписок (атомарно)."""
        account_id = str(account_id or "").strip()
        if days <= 0 or not account_id:
            return None
        with self.db.tx() as c:
            u = c.execute("SELECT status FROM users WHERE id = ?", (user_id,)).fetchone()
            if u is None or u["status"] != "active":
                return None
            if c.execute("SELECT 1 FROM subscriptions WHERE user_id = ? LIMIT 1", (user_id,)).fetchone():
                return None
            c.execute("INSERT OR IGNORE INTO playerok_account_perks(account_id) VALUES (?)", (account_id,))
            if c.execute("UPDATE playerok_account_perks SET trial_user_id = ?, trial_at = ? "
                         "WHERE account_id = ? AND trial_user_id IS NULL",
                         (user_id, self.now_iso(), account_id)).rowcount != 1:
                return None                                    # этот профиль Playerok уже получал пробный период
            sub_id = self._add_subscription(c, user_id, Plan.START, int(days), None)
            c.execute("INSERT INTO operation_logs(user_id, operation, result, details, created_at) VALUES (?,?,?,?,?)",
                      (user_id, "trial_grant", "ok", f"START {int(days)} дн.", self.now_iso()))
            return _sub(c.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone())

    def find_user_by_telegram_id(self, telegram_id: int) -> User | None:
        with self.db.tx(write=False) as c:
            r = c.execute("SELECT * FROM users WHERE telegram_id = ?", (int(telegram_id),)).fetchone()
            return _user(r) if r else None

    def find_team_member_by_telegram_id(self, telegram_id: int) -> dict | None:
        """Resolve an explicitly-added staff identity to its owner; no client-supplied owner ID."""
        with self.db.tx(write=False) as c:
            row = c.execute(
                "SELECT tm.owner_user_id,tm.role,u.status AS owner_status "
                "FROM team_members tm JOIN users u ON u.id=tm.owner_user_id "
                "WHERE tm.member_telegram_id=?",
                (int(telegram_id),),
            ).fetchone()
            return dict(row) if row else None

    def get_user(self, user_id: int) -> User | None:
        with self.db.tx(write=False) as c:
            r = c.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
            return _user(r) if r else None

    def set_user_status(self, user_id: int, status: str) -> bool:
        with self.db.tx() as c:
            return c.execute("UPDATE users SET status = ? WHERE id = ?", (status, user_id)).rowcount == 1

    # --- лицензии ---
    def create_license(self, code_hash: str, hint: str, plan: Plan, duration_days: int) -> License:
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT INTO licenses(code_hash, code_hint, plan, duration_days, created_at) VALUES (?,?,?,?,?)",
                (code_hash, hint, plan.value, int(duration_days), self.now_iso()))
            return _license(c.execute("SELECT * FROM licenses WHERE id = ?", (cur.lastrowid,)).fetchone())

    def _add_subscription(self, c: sqlite3.Connection, user_id: int, plan: Plan, days: int,
                          license_id: int | None) -> int:
        """Добавляет период подписки (внутри открытой транзакции).

        Тот же или более низкий тариф — в очередь после текущего срока. Более высокий тариф включается сразу:
        остаток действующего (более низкого) периода не сгорает, а продолжается после него, очередь сдвигается.
        """
        now = self.now_iso()
        feats = json.dumps(DEFAULT_FEATURES_BY_PLAN[plan], ensure_ascii=False)
        active = c.execute("SELECT * FROM subscriptions WHERE user_id = ? AND status = 'active' "
                           "AND starts_at <= ? AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                           (user_id, now, now)).fetchone()
        if active is not None and plan.rank > Plan(active["plan"]).rank:
            shift = timedelta(days=days)
            new_end = iso(parse_iso(now) + shift)
            remaining = parse_iso(active["expires_at"]) - parse_iso(now)
            for row in c.execute("SELECT id, starts_at, expires_at FROM subscriptions WHERE user_id = ? "
                                 "AND status = 'active' AND starts_at > ? ORDER BY starts_at DESC",
                                 (user_id, now)).fetchall():
                c.execute("UPDATE subscriptions SET starts_at = ?, expires_at = ? WHERE id = ?",
                          (iso(parse_iso(row["starts_at"]) + shift),
                           iso(parse_iso(row["expires_at"]) + shift), row["id"]))
            if active["starts_at"] < now:
                c.execute("UPDATE subscriptions SET expires_at = ? WHERE id = ?", (now, active["id"]))
            else:
                c.execute("UPDATE subscriptions SET status = 'cancelled' WHERE id = ?", (active["id"],))
            cur = c.execute("INSERT INTO subscriptions(user_id, license_id, plan, starts_at, expires_at, enabled_features) "
                            "VALUES (?,?,?,?,?,?)", (user_id, license_id, plan.value, now, new_end, feats))
            new_id = int(cur.lastrowid)
            if remaining.total_seconds() >= 1:
                c.execute("INSERT INTO subscriptions(user_id, license_id, plan, starts_at, expires_at, enabled_features) "
                          "VALUES (?,NULL,?,?,?,?)",
                          (user_id, active["plan"], new_end, iso(parse_iso(new_end) + remaining), active["enabled_features"]))
            return new_id
        latest = c.execute("SELECT MAX(expires_at) AS m FROM subscriptions WHERE user_id = ? AND status = 'active' "
                           "AND expires_at > ?", (user_id, now)).fetchone()["m"]
        start = max(now, latest) if latest else now
        cur = c.execute("INSERT INTO subscriptions(user_id, license_id, plan, starts_at, expires_at, enabled_features) "
                        "VALUES (?,?,?,?,?,?)",
                        (user_id, license_id, plan.value, start, iso(parse_iso(start) + timedelta(days=days)), feats))
        return int(cur.lastrowid)

    def activate_license(self, code_hash: str, user_id: int,
                         first_purchase_bonus: dict[str, int] | None = None) -> tuple[License, Subscription]:
        """Атомарно: лицензия становится 'activated', пользователю добавляется подписка.

        Новая подписка начинается сразу или (если уже есть действующая/запланированная)
        сразу после её окончания — продления складываются в очередь, ничего не теряется.
        """
        with self.db.tx() as c:
            u = c.execute("SELECT status FROM users WHERE id = ?", (user_id,)).fetchone()
            if u is None or u["status"] != "active":
                raise UserBlockedError("Пользователь не найден или заблокирован.")
            lic = c.execute("SELECT * FROM licenses WHERE code_hash = ?", (code_hash,)).fetchone()
            if lic is None:
                raise LicenseNotFound("Код не найден.")
            if lic["status"] == "revoked":
                raise LicenseRevoked("Код отозван.")
            if lic["status"] != "new":
                raise LicenseAlreadyUsed("Код уже использован.")
            now = self.now_iso()
            changed = c.execute(
                "UPDATE licenses SET status = 'activated', activated_by = ?, activated_at = ? "
                "WHERE id = ? AND status = 'new'", (user_id, now, lic["id"])).rowcount
            if changed != 1:
                raise LicenseAlreadyUsed("Код уже использован.")
            bonus = 0
            if first_purchase_bonus:
                # Бонус: первая покупка пользователя И Playerok-профиль, ещё не получавший бонус. Нужен подключённый профиль.
                earlier = c.execute("SELECT COUNT(*) AS n FROM licenses WHERE activated_by = ? AND id != ?",
                                    (user_id, lic["id"])).fetchone()["n"]
                accounts = [r["playerok_account_id"] for r in c.execute(
                    "SELECT playerok_account_id FROM playerok_connections WHERE user_id = ? "
                    "AND connection_status = 'active' AND playerok_account_id IS NOT NULL", (user_id,))]
                if earlier == 0 and accounts:
                    marks = ",".join("?" * len(accounts))
                    used = c.execute(f"SELECT 1 FROM playerok_account_perks WHERE bonus_user_id IS NOT NULL "
                                     f"AND account_id IN ({marks}) LIMIT 1", accounts).fetchone()
                    candidate = max(0, int(first_purchase_bonus.get(lic["plan"], 0)))
                    if not used and candidate > 0:
                        bonus = candidate
                        for account in accounts:
                            c.execute("INSERT OR IGNORE INTO playerok_account_perks(account_id) VALUES (?)", (account,))
                            c.execute("UPDATE playerok_account_perks SET bonus_user_id = ?, bonus_at = ? "
                                      "WHERE account_id = ? AND bonus_user_id IS NULL", (user_id, now, account))
            sub_id = self._add_subscription(c, user_id, Plan(lic["plan"]), int(lic["duration_days"]) + bonus, lic["id"])
            return (_license(c.execute("SELECT * FROM licenses WHERE id = ?", (lic["id"],)).fetchone()),
                    _sub(c.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone()))

    def revoke_license(self, license_id: int) -> License | None:
        """Отзывает код; если он был активирован — отменяет связанную подписку."""
        with self.db.tx() as c:
            if c.execute("UPDATE licenses SET status = 'revoked' WHERE id = ?", (license_id,)).rowcount != 1:
                return None
            c.execute("UPDATE subscriptions SET status = 'cancelled' WHERE license_id = ?", (license_id,))
            return _license(c.execute("SELECT * FROM licenses WHERE id = ?", (license_id,)).fetchone())

    def list_licenses(self, status: str | None = None) -> list[License]:
        with self.db.tx(write=False) as c:
            rows = (c.execute("SELECT * FROM licenses WHERE status = ? ORDER BY id", (status,))
                    if status else c.execute("SELECT * FROM licenses ORDER BY id")).fetchall()
            return [_license(r) for r in rows]

    # --- подписки ---
    def current_subscription(self, user_id: int) -> Subscription | None:
        now = self.now_iso()
        with self.db.tx(write=False) as c:
            r = c.execute(
                "SELECT * FROM subscriptions WHERE user_id = ? AND status = 'active' "
                "AND starts_at <= ? AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                (user_id, now, now)).fetchone()
            return _sub(r) if r else None

    def list_subscriptions(self, user_id: int) -> list[Subscription]:
        with self.db.tx(write=False) as c:
            return [_sub(r) for r in c.execute(
                "SELECT * FROM subscriptions WHERE user_id = ? ORDER BY starts_at", (user_id,))]

    # --- журнал ---
    def log(self, user_id: int, operation: str, result: str, details: str = "") -> None:
        if result not in ("ok", "denied", "fail"):          # CHECK в БД: иначе IntegrityError после уже выполненной операции
            details, result = f"{result};{details}", "fail"
        with self.db.tx() as c:
            c.execute("INSERT INTO operation_logs(user_id, operation, result, details, created_at) VALUES (?,?,?,?,?)",
                      (user_id, operation, result, redact(details), self.now_iso()))

    def count_recent(self, user_id: int, operation: str, result: str, since: datetime) -> int:
        with self.db.tx(write=False) as c:
            return c.execute(
                "SELECT COUNT(*) AS n FROM operation_logs WHERE user_id = ? AND operation = ? "
                "AND result = ? AND created_at >= ?", (user_id, operation, result, iso(since))).fetchone()["n"]

    def list_retryable_connections(self) -> list[tuple[int, int, int]]:
        """(connection_id, user_id, telegram_id) подключений, для которых слушатель нужно запускать при старте."""
        with self.db.tx(write=False) as c:
            return [(r["id"], r["user_id"], r["telegram_id"]) for r in c.execute(
                "SELECT c.id, c.user_id, u.telegram_id FROM playerok_connections c JOIN users u ON u.id = c.user_id "
                "WHERE c.connection_status IN ('active', 'error') AND u.status = 'active' ORDER BY c.id")]

    # --- панель владельца ---
    def grant_subscription(self, user_id: int, plan: Plan, days: int) -> Subscription:
        """Продление: +days к текущему сроку, если подписка активна, иначе новый период с текущего момента."""
        with self.db.tx() as c:
            sub_id = self._add_subscription(c, user_id, plan, days, None)
            return _sub(c.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone())

    def set_subscription_features(self, user_id: int, features: tuple[str, ...] | list[str]) -> bool:
        """Заменяет список функций текущей подписки, не позволяя выдать функцию выше тарифа."""
        safe = tuple(dict.fromkeys(str(value) for value in features))
        with self.db.tx() as c:
            now = self.now_iso()
            row = c.execute("SELECT id, plan FROM subscriptions WHERE user_id = ? AND status = 'active' "
                            "AND starts_at <= ? AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                            (user_id, now, now)).fetchone()
            if row is None:
                return False
            allowed = set(DEFAULT_FEATURES_BY_PLAN[Plan(row["plan"])])
            if not set(safe) <= allowed:
                return False
            c.execute("UPDATE subscriptions SET enabled_features = ? WHERE id = ?",
                      (json.dumps(safe, ensure_ascii=False), row["id"]))
            return True

    def set_current_plan(self, user_id: int, plan: Plan) -> bool:
        """Меняет текущий тариф и синхронно сбрасывает функции к стандартному набору этого тарифа."""
        now = self.now_iso()
        features = json.dumps(DEFAULT_FEATURES_BY_PLAN[plan], ensure_ascii=False)
        with self.db.tx() as c:
            row = c.execute(
                "SELECT id FROM subscriptions WHERE user_id = ? AND status = 'active' "
                "AND starts_at <= ? AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                (user_id, now, now),
            ).fetchone()
            if row is None:
                return False
            c.execute("UPDATE subscriptions SET plan = ?, enabled_features = ? WHERE id = ?",
                      (plan.value, features, row["id"]))
            return True

    def owner_counts(self) -> dict:
        now = self.now_iso()
        with self.db.tx(write=False) as c:
            q = lambda sql, *a: {r[0]: r[1] for r in c.execute(sql, a)}
            return {"users": q("SELECT status, COUNT(*) FROM users GROUP BY status"),
                    "plans": q("SELECT plan, COUNT(DISTINCT user_id) FROM subscriptions WHERE status = 'active' "
                               "AND starts_at <= ? AND expires_at > ? GROUP BY plan", now, now),
                    "licenses": q("SELECT status, COUNT(*) FROM licenses GROUP BY status"),
                    "deliveries": q("SELECT status, COUNT(*) FROM license_deliveries GROUP BY status")}

    def owner_activation_funnel(self, owner_telegram_id: int, limit: int = 20) -> dict:
        """Воронка первого входа и активации; вызывается только после проверки владельца."""
        now = self.now_iso()
        limit = max(1, min(int(limit), 50))
        with self.db.tx(write=False) as c:
            summary = dict(c.execute(
                "SELECT COUNT(*) AS total_users, "
                "SUM(CASE WHEN NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id=u.id "
                "AND s.status='active' AND s.starts_at <= ? AND s.expires_at > ?) THEN 1 ELSE 0 END) AS without_plan, "
                "SUM(CASE WHEN EXISTS (SELECT 1 FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='activation_prompt') THEN 1 ELSE 0 END) AS opened_activation, "
                "SUM(CASE WHEN EXISTS (SELECT 1 FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='license_activate') THEN 1 ELSE 0 END) AS tried_activation, "
                "SUM(CASE WHEN EXISTS (SELECT 1 FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='license_activate' AND l.result='ok') THEN 1 ELSE 0 END) AS activated "
                "FROM users u WHERE u.telegram_id <> ?", (now, now, int(owner_telegram_id))).fetchone())
            rows = [dict(row) for row in c.execute(
                "SELECT u.telegram_id, u.created_at, u.status, "
                "EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id=u.id AND s.status='active' "
                "AND s.starts_at <= ? AND s.expires_at > ?) AS has_plan, "
                "(SELECT MAX(l.created_at) FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='activation_prompt') AS prompt_at, "
                "(SELECT l.created_at FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='license_activate' ORDER BY l.id DESC LIMIT 1) AS attempt_at, "
                "(SELECT l.result FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='license_activate' ORDER BY l.id DESC LIMIT 1) AS attempt_result "
                "FROM users u WHERE u.telegram_id <> ? ORDER BY u.id DESC LIMIT ?",
                (now, now, int(owner_telegram_id), limit))]
        return {key: int(value or 0) for key, value in summary.items()}, rows

    # --- очередь автовыдачи цифровых товаров пользователей ---
    def begin_customer_delivery(self, user_id: int, deal_id: str, item_id: str, chat_id: str,
                                secret_ref: str, stock_key: str | None = None,
                                connection_id: int | None = None) -> tuple[int, bool]:
        with self.db.tx() as c:
            row = c.execute(
                "SELECT id FROM customer_deliveries WHERE user_id=? AND playerok_deal_id=? "
                "AND (? IS NULL OR connection_id=?)",
                (user_id, str(deal_id), connection_id, connection_id),
            ).fetchone()
            if row:
                return int(row["id"]), False
            now = self.now_iso()
            delivery_key = str(stock_key or item_id)
            stock = c.execute("SELECT stock_left,stock_mode FROM customer_delivery_items WHERE user_id=? AND item_id=? "
                              "AND (? IS NULL OR connection_id=?)",
                              (user_id, delivery_key, connection_id, connection_id)).fetchone()
            selected_secret_ref = str(secret_ref)
            if stock is not None and stock["stock_mode"] == "pool":
                pool_row = c.execute(
                    "SELECT id,secret_ref FROM customer_delivery_stock_items WHERE user_id=? AND template_item_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status='available' ORDER BY id LIMIT 1",
                    (user_id, delivery_key, connection_id, connection_id),
                ).fetchone()
                if pool_row is None:
                    raise DeliveryStockEmpty(delivery_key)
                reserved = c.execute(
                    "UPDATE customer_delivery_stock_items SET status='reserved',deal_id=?,updated_at=? "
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
            return int(cur.lastrowid), True

    def claim_customer_delivery(self, delivery_id: int, user_id: int, max_attempts: int = 5,
                                connection_id: int | None = None) -> dict | None:
        with self.db.tx() as c:
            row = c.execute(
                "SELECT * FROM customer_deliveries WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (delivery_id, user_id, connection_id, connection_id),
            ).fetchone()
            if row is None or row["status"] in ("sent", "sending", "abandoned") or row["attempts"] >= max_attempts:
                return None
            c.execute(
                "UPDATE customer_deliveries SET status='sending',attempts=attempts+1,updated_at=? "
                "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (self.now_iso(), delivery_id, user_id, connection_id, connection_id),
            )
            updated = c.execute(
                "SELECT * FROM customer_deliveries WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (delivery_id, user_id, connection_id, connection_id),
            ).fetchone()
            return dict(updated) if updated else None

    def finish_customer_delivery(self, delivery_id: int, user_id: int, status: str, error: str = "",
                                 next_attempt_at: str | None = None, connection_id: int | None = None) -> None:
        if status not in ("sent", "failed", "unknown", "abandoned"):
            raise ValueError("Недопустимый статус выдачи.")
        now = self.now_iso()
        with self.db.tx() as c:
            delivery = c.execute(
                "SELECT playerok_deal_id FROM customer_deliveries WHERE id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?)",
                (delivery_id, user_id, connection_id, connection_id),
            ).fetchone()
            c.execute(
                "UPDATE customer_deliveries SET status=?,error=?,next_attempt_at=?,sent_at=?,updated_at=? "
                "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (status, redact(error), next_attempt_at, now if status == "sent" else None,
                 now, delivery_id, user_id, connection_id, connection_id),
            )
            if delivery is not None and status in {"sent", "unknown", "abandoned"}:
                pool_status = "sent" if status == "sent" else status
                c.execute(
                    "UPDATE customer_delivery_stock_items SET status=?,updated_at=? WHERE user_id=? "
                    "AND deal_id=? AND (? IS NULL OR connection_id=?) AND status IN ('reserved','unknown')",
                    (pool_status, now, user_id, str(delivery["playerok_deal_id"]), connection_id, connection_id),
                )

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
                                connection_id: int | None = None) -> list[int]:
        now = self.now_iso()
        with self.db.tx(write=False) as c:
            rows = c.execute(
                "SELECT id FROM customer_deliveries WHERE user_id=? AND status='failed' AND attempts < ? "
                "AND (? IS NULL OR connection_id=?) AND (next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY id",
                (user_id, max_attempts, connection_id, connection_id, now),
            ).fetchall()
            return [int(row["id"]) for row in rows]

    # --- автовыдача ---
    def begin_delivery(self, deal_id: str, item_id: str, buyer_id: str | None, chat_id: str, code_hash: str, hint: str,
                       plan: Plan, days: int, code_ref: str) -> tuple[int, bool]:
        """Атомарно создаёт лицензию и запись о выдаче. Повторная сделка -> (id, False) без новой лицензии."""
        with self.db.tx() as c:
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
        with self.db.tx() as c:
            if c.execute("UPDATE license_deliveries SET status = 'sending', attempts = attempts + 1, updated_at = ? "
                         "WHERE id = ? AND status IN ('pending', 'failed') AND attempts < ? "
                         "AND (next_attempt_at IS NULL OR next_attempt_at <= ?)",
                         (now, delivery_id, max_attempts, now)).rowcount != 1:
                return None
            return dict(c.execute("SELECT * FROM license_deliveries WHERE id = ?", (delivery_id,)).fetchone())

    def finish_delivery(self, delivery_id: int, status: str, error: str = "", next_attempt_at: str | None = None) -> None:
        now = self.now_iso()
        with self.db.tx() as c:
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

    def scope(self, user_id: int, connection_id: int | None = None) -> "UserScope":
        return UserScope(self, user_id, connection_id)

    def active_connection_id(self, user_id: int) -> int | None:
        """Выбранный пользователем аккаунт; если выбор устарел (отключён/чужой) — первый рабочий."""
        with self.db.tx(write=False) as c:
            ids = [r["id"] for r in c.execute(
                "SELECT id FROM playerok_connections WHERE user_id = ? AND connection_status <> 'disabled' "
                "ORDER BY id", (user_id,))]
            if not ids:
                return None
            r = c.execute("SELECT settings_json FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()
            chosen = json.loads(r["settings_json"]).get("active_connection_id") if r else None
            return chosen if chosen in ids else ids[0]

    def migrate_account_settings(self) -> int:
        """Переносит legacy-настройки и закрепляет старые автоматизации за одним аккаунтом."""
        moved = 0
        with self.db.tx() as c:
            settings_by_user: dict[int, dict] = {}
            for row in c.execute("SELECT user_id, settings_json FROM user_settings").fetchall():
                user_id = int(row["user_id"])
                data = json.loads(row["settings_json"])
                settings_by_user[user_id] = data
                legacy = {key: data[key] for key in ACCOUNT_KEYS if key in data}
                if legacy:
                    connection_id = data.get("active_connection_id")
                    valid = c.execute(
                        "SELECT id FROM playerok_connections WHERE user_id=? AND id=? AND connection_status<>'disabled'",
                        (user_id, connection_id),
                    ).fetchone() if connection_id is not None else None
                    if valid is None:
                        valid = c.execute(
                            "SELECT id FROM playerok_connections WHERE user_id=? AND connection_status<>'disabled' "
                            "ORDER BY id LIMIT 1", (user_id,),
                        ).fetchone()
                    if valid is not None:
                        bucket = data.setdefault("accounts", {}).setdefault(str(valid["id"]), {})
                        for key, value in legacy.items():
                            bucket.setdefault(key, value)
                            data.pop(key, None)
                        c.execute("UPDATE user_settings SET settings_json=? WHERE user_id=?",
                                  (json.dumps(data, ensure_ascii=False), user_id))
                        settings_by_user[user_id] = data
                        moved += 1

            # До мультиаккаунтности automation_tasks были общими для пользователя.
            # Закрепляем старые задачи за выбранным аккаунтом (или первым активным),
            # иначе scheduler мог выполнить одну задачу на каждом магазине.
            task_types = {"relist_expired", "recreate_auto", "auto_discount"}
            for row in c.execute("SELECT id, user_id, task_type, settings FROM automation_tasks").fetchall():
                if row["task_type"] not in task_types:
                    continue
                settings = json.loads(row["settings"] or "{}")
                if settings.get("connection_id") is not None:
                    continue
                user_id = int(row["user_id"])
                data = settings_by_user.get(user_id)
                if data is None:
                    setting_row = c.execute("SELECT settings_json FROM user_settings WHERE user_id=?", (user_id,)).fetchone()
                    data = json.loads(setting_row["settings_json"]) if setting_row else {}
                    settings_by_user[user_id] = data
                connection_id = data.get("active_connection_id")
                valid = c.execute(
                    "SELECT id FROM playerok_connections WHERE user_id=? AND id=? AND connection_status<>'disabled'",
                    (user_id, connection_id),
                ).fetchone() if connection_id is not None else None
                if valid is None:
                    valid = c.execute(
                        "SELECT id FROM playerok_connections WHERE user_id=? AND connection_status<>'disabled' "
                        "ORDER BY id LIMIT 1", (user_id,),
                    ).fetchone()
                if valid is not None:
                    settings["connection_id"] = int(valid["id"])
                    c.execute("UPDATE automation_tasks SET settings=? WHERE user_id=? AND id=?",
                              (json.dumps(settings, ensure_ascii=False), user_id, int(row["id"])))
                    moved += 1
        return moved

    def list_feedback(self, limit: int = 10) -> list[dict]:
        """Системная выборка обращений для панели владельца; вызывать только после require_owner()."""
        limit = max(1, min(int(limit), 50))
        with self.db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT f.id, f.user_id, u.telegram_id, f.kind, f.message, f.status, f.created_at "
                "FROM feedback_messages f JOIN users u ON u.id = f.user_id "
                "ORDER BY f.id DESC LIMIT ?", (limit,))]

    def mark_feedback_read(self, feedback_ids: list[int]) -> int:
        ids = sorted({int(value) for value in feedback_ids if int(value) > 0})
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self.db.tx() as c:
            return c.execute(
                f"UPDATE feedback_messages SET status = 'read' WHERE id IN ({placeholders}) AND status = 'new'",
                ids,
            ).rowcount


    # --- внешние плагины: только метаданные и SecretStore reference ---
    def save_plugin_connection(self, user_id: int, plugin_key: str, secret_ref: str,
                               config_json: str = "{}") -> dict:
        plugin_key = str(plugin_key).strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{2,40}", plugin_key):
            raise ValueError("Некорректный ключ плагина.")
        if not re.fullmatch(r"[0-9a-f]{32}", str(secret_ref)):
            raise ValueError("Некорректная ссылка на секрет.")
        data = json.loads(config_json or "{}")
        if not isinstance(data, dict) or len(config_json.encode("utf-8")) > 4096:
            raise ValueError("Некорректные настройки плагина.")
        now = self.now_iso()
        with self.db.tx() as c:
            c.execute("INSERT INTO plugin_connections(user_id,plugin_key,secret_ref,config_json,status,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?) ON CONFLICT(user_id,plugin_key) DO UPDATE SET "
                      "secret_ref=excluded.secret_ref,config_json=excluded.config_json,status='active',updated_at=excluded.updated_at",
                      (int(user_id), plugin_key, str(secret_ref), json.dumps(data, separators=(",", ":")), "active", now, now))
            row = c.execute("SELECT id,user_id,plugin_key,config_json,status,created_at,updated_at FROM plugin_connections "
                            "WHERE user_id=? AND plugin_key=?", (int(user_id), plugin_key)).fetchone()
            return dict(row)

    def get_plugin_connection(self, user_id: int, plugin_key: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT id,user_id,plugin_key,secret_ref,config_json,status,created_at,updated_at "
                            "FROM plugin_connections WHERE user_id=? AND plugin_key=?", (int(user_id), str(plugin_key))).fetchone()
            return dict(row) if row else None

    def list_plugin_connections(self, user_id: int) -> list[dict]:
        with self.db.tx(write=False) as c:
            rows = c.execute("SELECT id,user_id,plugin_key,config_json,status,created_at,updated_at "
                             "FROM plugin_connections WHERE user_id=? ORDER BY plugin_key", (int(user_id),)).fetchall()
            return [dict(row) for row in rows]

    def delete_plugin_connection(self, user_id: int, plugin_key: str) -> dict | None:
        with self.db.tx() as c:
            row = c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key=?",
                            (int(user_id), str(plugin_key))).fetchone()
            if row is None:
                return None
            c.execute("DELETE FROM plugin_connections WHERE user_id=? AND plugin_key=?", (int(user_id), str(plugin_key)))
            return {"secret_ref": str(row["secret_ref"])}

    def save_kosell_mapping(self, user_id: int, connection_id: int, playerok_item_id: str,
                             kosell_product_id: int, duration_hours: int, currency: str) -> dict:
        item_id = str(playerok_item_id).strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            raise ValueError("Некорректный ID объявления Playerok.")
        if int(kosell_product_id) <= 0 or not 1 <= int(duration_hours) <= 720 or currency not in {"RUB", "USD"}:
            raise ValueError("Некорректные параметры KOSell mapping.")
        now = self.now_iso()
        with self.db.tx() as c:
            owned = c.execute("SELECT id FROM playerok_connections WHERE id=? AND user_id=? AND connection_status<>'disabled'",
                              (int(connection_id), int(user_id))).fetchone()
            if owned is None:
                raise ValueError("Playerok connection does not belong to this user.")
            c.execute("INSERT INTO kosell_listing_mappings(user_id,connection_id,playerok_item_id,kosell_product_id,duration_hours,currency,enabled,created_at,updated_at) " 
                      "VALUES(?,?,?,?,?,?,1,?,?) ON CONFLICT(user_id,connection_id,playerok_item_id) DO UPDATE SET "
                      "kosell_product_id=excluded.kosell_product_id,duration_hours=excluded.duration_hours,currency=excluded.currency,enabled=1,updated_at=excluded.updated_at",
                      (int(user_id), int(connection_id), item_id, int(kosell_product_id), int(duration_hours), currency, now, now))
            row = c.execute("SELECT id,playerok_item_id,kosell_product_id,duration_hours,currency,enabled,created_at,updated_at "
                            "FROM kosell_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                            (int(user_id), int(connection_id), item_id)).fetchone()
            return dict(row)

    def get_kosell_mapping(self, user_id: int, connection_id: int, playerok_item_id: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT id,playerok_item_id,kosell_product_id,duration_hours,currency,enabled,created_at,updated_at "
                            "FROM kosell_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                            (int(user_id), int(connection_id), str(playerok_item_id))).fetchone()
            return dict(row) if row else None

    def list_kosell_mappings(self, user_id: int, connection_id: int) -> list[dict]:
        with self.db.tx(write=False) as c:
            rows = c.execute("SELECT id,playerok_item_id,kosell_product_id,duration_hours,currency,enabled,created_at,updated_at "
                             "FROM kosell_listing_mappings WHERE user_id=? AND connection_id=? ORDER BY id DESC",
                             (int(user_id), int(connection_id))).fetchall()
            return [dict(row) for row in rows]

    def delete_kosell_mapping(self, user_id: int, connection_id: int, playerok_item_id: str) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM kosell_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                             (int(user_id), int(connection_id), str(playerok_item_id))).rowcount == 1

    def begin_kosell_fulfillment(self, user_id: int, connection_id: int, deal_id: str, item_id: str,
                                 chat_id: str, buyer_id: str | None, mapping: dict, operation_key: str) -> tuple[dict, bool]:
        now = self.now_iso()
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM kosell_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            if row:
                return dict(row), False
            c.execute("INSERT INTO kosell_fulfillments(user_id,connection_id,playerok_deal_id,playerok_item_id,chat_id,buyer_id,"
                      "kosell_product_id,duration_hours,currency,operation_key,status,error_code,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,'started','',?,?)",
                      (int(user_id), int(connection_id), str(deal_id), str(item_id), str(chat_id),
                       str(buyer_id) if buyer_id is not None else None, int(mapping["kosell_product_id"]),
                       int(mapping["duration_hours"]), str(mapping["currency"]), str(operation_key), now, now))
            row = c.execute("SELECT * FROM kosell_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            return dict(row), True

    def update_kosell_fulfillment(self, user_id: int, connection_id: int, deal_id: str, status: str,
                                 rental_uid: str | None = None, error_code: str = "") -> bool:
        allowed = {"started", "rented", "waiting", "sending", "sent", "failed", "unknown"}
        if status not in allowed:
            raise ValueError("Некорректный статус KOSell fulfillment.")
        safe_error = re.sub(r"[^A-Za-z0-9_.-]", "_", str(error_code))[:80]
        with self.db.tx() as c:
            return c.execute("UPDATE kosell_fulfillments SET status=?,rental_uid=COALESCE(?,rental_uid),error_code=?,updated_at=? "
                             "WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                             (status, rental_uid, safe_error, self.now_iso(), int(user_id), int(connection_id), str(deal_id))).rowcount == 1

    def claim_kosell_fulfillment_send(self, user_id: int, connection_id: int, deal_id: str,
                                      rental_uid: str) -> bool:
        """Atomically allow only one worker to send credentials for a paid deal."""
        with self.db.tx() as c:
            return c.execute(
                "UPDATE kosell_fulfillments SET status='sending',rental_uid=COALESCE(?,rental_uid),updated_at=? "
                "WHERE user_id=? AND connection_id=? AND playerok_deal_id=? AND status IN ('rented','waiting')",
                (str(rental_uid), self.now_iso(), int(user_id), int(connection_id), str(deal_id)),
            ).rowcount == 1

    def get_kosell_fulfillment(self, user_id: int, connection_id: int, deal_id: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT * FROM kosell_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            return dict(row) if row else None

    def list_kosell_fulfillments(self, user_id: int, connection_id: int, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit), 100))
        with self.db.tx(write=False) as c:
            rows = c.execute("SELECT playerok_deal_id,playerok_item_id,kosell_product_id,duration_hours,currency,rental_uid,status,error_code,created_at,updated_at "
                             "FROM kosell_fulfillments WHERE user_id=? AND connection_id=? ORDER BY id DESC LIMIT ?",
                             (int(user_id), int(connection_id), limit)).fetchall()
            return [dict(row) for row in rows]

    def save_kosell_offline_mapping(self, user_id: int, connection_id: int, playerok_item_id: str,
                                    kosell_product_id: int) -> dict:
        item_id = str(playerok_item_id).strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            raise ValueError("Некорректный ID объявления Playerok.")
        if int(kosell_product_id) <= 0:
            raise ValueError("Некорректный ID игры KOSell Offline.")
        now = self.now_iso()
        with self.db.tx() as c:
            owned = c.execute("SELECT id FROM playerok_connections WHERE id=? AND user_id=? AND connection_status<>'disabled'",
                              (int(connection_id), int(user_id))).fetchone()
            if owned is None:
                raise ValueError("Playerok connection does not belong to this user.")
            c.execute("INSERT INTO kosell_offline_listing_mappings(user_id,connection_id,playerok_item_id,kosell_product_id,enabled,created_at,updated_at) "
                      "VALUES(?,?,?,?,1,?,?) ON CONFLICT(user_id,connection_id,playerok_item_id) DO UPDATE SET "
                      "kosell_product_id=excluded.kosell_product_id,enabled=1,updated_at=excluded.updated_at",
                      (int(user_id), int(connection_id), item_id, int(kosell_product_id), now, now))
            row = c.execute("SELECT id,playerok_item_id,kosell_product_id,enabled,created_at,updated_at "
                            "FROM kosell_offline_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                            (int(user_id), int(connection_id), item_id)).fetchone()
            return dict(row)

    def get_kosell_offline_mapping(self, user_id: int, connection_id: int, playerok_item_id: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT id,playerok_item_id,kosell_product_id,enabled,created_at,updated_at "
                            "FROM kosell_offline_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                            (int(user_id), int(connection_id), str(playerok_item_id))).fetchone()
            return dict(row) if row else None

    def list_kosell_offline_mappings(self, user_id: int, connection_id: int) -> list[dict]:
        with self.db.tx(write=False) as c:
            rows = c.execute("SELECT id,playerok_item_id,kosell_product_id,enabled,created_at,updated_at "
                             "FROM kosell_offline_listing_mappings WHERE user_id=? AND connection_id=? ORDER BY id DESC",
                             (int(user_id), int(connection_id))).fetchall()
            return [dict(row) for row in rows]

    def delete_kosell_offline_mapping(self, user_id: int, connection_id: int, playerok_item_id: str) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM kosell_offline_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                             (int(user_id), int(connection_id), str(playerok_item_id))).rowcount == 1

    def begin_kosell_offline_fulfillment(self, user_id: int, connection_id: int, deal_id: str,
                                         item_id: str, chat_id: str, buyer_ref: str,
                                         mapping: dict, operation_key: str) -> tuple[dict, bool]:
        now = self.now_iso()
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM kosell_offline_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            if row:
                return dict(row), False
            c.execute("INSERT INTO kosell_offline_fulfillments(user_id,connection_id,playerok_deal_id,playerok_item_id,chat_id,buyer_ref,"
                      "kosell_product_id,operation_key,status,error_code,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?, 'started','',?,?)",
                      (int(user_id), int(connection_id), str(deal_id), str(item_id), str(chat_id), str(buyer_ref),
                       int(mapping["kosell_product_id"]), str(operation_key), now, now))
            row = c.execute("SELECT * FROM kosell_offline_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            return dict(row), True

    def update_kosell_offline_fulfillment(self, user_id: int, connection_id: int, deal_id: str, status: str,
                                          issue_id: int | None = None, error_code: str = "") -> bool:
        allowed = {"started", "issued", "waiting", "sending", "sent", "failed", "unknown"}
        if status not in allowed:
            raise ValueError("Некорректный статус KOSell Offline fulfillment.")
        safe_error = re.sub(r"[^A-Za-z0-9_.-]", "_", str(error_code))[:80]
        with self.db.tx() as c:
            return c.execute("UPDATE kosell_offline_fulfillments SET status=?,issue_id=COALESCE(?,issue_id),error_code=?,updated_at=? "
                             "WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                             (status, issue_id, safe_error, self.now_iso(), int(user_id), int(connection_id), str(deal_id))).rowcount == 1

    def claim_kosell_offline_fulfillment_send(self, user_id: int, connection_id: int, deal_id: str,
                                              issue_id: int) -> bool:
        with self.db.tx() as c:
            return c.execute(
                "UPDATE kosell_offline_fulfillments SET status='sending',issue_id=COALESCE(?,issue_id),updated_at=? "
                "WHERE user_id=? AND connection_id=? AND playerok_deal_id=? AND status IN ('issued','waiting')",
                (int(issue_id), self.now_iso(), int(user_id), int(connection_id), str(deal_id)),
            ).rowcount == 1

    def get_kosell_offline_fulfillment(self, user_id: int, connection_id: int, deal_id: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT * FROM kosell_offline_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            return dict(row) if row else None

    def list_kosell_offline_fulfillments(self, user_id: int, connection_id: int, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit), 100))
        with self.db.tx(write=False) as c:
            rows = c.execute("SELECT playerok_deal_id,playerok_item_id,kosell_product_id,buyer_ref,issue_id,status,error_code,created_at,updated_at "
                             "FROM kosell_offline_fulfillments WHERE user_id=? AND connection_id=? ORDER BY id DESC LIMIT ?",
                             (int(user_id), int(connection_id), limit)).fetchall()
            return [dict(row) for row in rows]

    def begin_plugin_operation(self, user_id: int, plugin_key: str, operation_key: str, action: str) -> tuple[dict, bool]:
        if not is_uuid(str(operation_key)):
            raise ValueError("operation_key должен быть UUID.")
        now = self.now_iso()
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM plugin_operations WHERE user_id=? AND plugin_key=? AND operation_key=?",
                            (int(user_id), str(plugin_key), str(operation_key))).fetchone()
            if row:
                if row["action"] != str(action):
                    raise ValueError("Idempotency key уже использован для другого действия.")
                return dict(row), False
            c.execute("INSERT INTO plugin_operations(user_id,plugin_key,operation_key,action,status,result_json,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?)", (int(user_id), str(plugin_key), str(operation_key), str(action),
                                                  "started", "{}", now, now))
            row = c.execute("SELECT * FROM plugin_operations WHERE user_id=? AND plugin_key=? AND operation_key=?",
                            (int(user_id), str(plugin_key), str(operation_key))).fetchone()
            return dict(row), True

    def get_latest_plugin_operation(self, user_id: int, plugin_key: str, action: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT operation_key,action,status,result_json,created_at,updated_at FROM plugin_operations "
                            "WHERE user_id=? AND plugin_key=? AND action=? ORDER BY id DESC LIMIT 1",
                            (int(user_id), str(plugin_key), str(action))).fetchone()
            return dict(row) if row else None

    def get_plugin_operation(self, user_id: int, plugin_key: str, operation_key: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT * FROM plugin_operations WHERE user_id=? AND plugin_key=? AND operation_key=?",
                            (int(user_id), str(plugin_key), str(operation_key))).fetchone()
            return dict(row) if row else None

    def finish_plugin_operation(self, user_id: int, plugin_key: str, operation_key: str,
                                status: str, result: dict | None = None) -> bool:
        if status not in {"succeeded", "failed", "unknown"}:
            raise ValueError("Некорректный статус операции.")
        safe = dict(result or {})
        # Никогда не сохраняем аккаунтные credentials, ключи и секретные payload.
        for key in tuple(safe):
            if any(part in str(key).casefold() for part in ("password", "credential", "api_key", "token", "secret", "guard_code")):
                safe.pop(key, None)
        encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))[:8192]
        with self.db.tx() as c:
            return c.execute("UPDATE plugin_operations SET status=?,result_json=?,updated_at=? "
                             "WHERE user_id=? AND plugin_key=? AND operation_key=?",
                             (status, encoded, self.now_iso(), int(user_id), str(plugin_key), str(operation_key))).rowcount == 1

    def list_plugin_operations(self, user_id: int, plugin_key: str | None = None, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit), 100))
        with self.db.tx(write=False) as c:
            if plugin_key:
                rows = c.execute("SELECT plugin_key,operation_key,action,status,result_json,created_at,updated_at FROM plugin_operations "
                                 "WHERE user_id=? AND plugin_key=? ORDER BY id DESC LIMIT ?",
                                 (int(user_id), str(plugin_key), limit)).fetchall()
            else:
                rows = c.execute("SELECT plugin_key,operation_key,action,status,result_json,created_at,updated_at FROM plugin_operations "
                                 "WHERE user_id=? ORDER BY id DESC LIMIT ?", (int(user_id), limit)).fetchall()
            return [dict(row) for row in rows]



class UserScope:
    """Все данные ОДНОГО пользователя. user_id задаётся при создании и не принимается в методах."""

    def __init__(self, repo: Repository, user_id: int, connection_id: int | None = None):
        self._repo = repo
        self._db = repo.db
        self.user_id = int(user_id)
        self.connection_id = int(connection_id) if connection_id is not None else None

    def bind(self, connection_id: int | None) -> "UserScope":
        """Тот же пользователь, но данные одного аккаунта Playerok (сделки, товары, баланс, история)."""
        return UserScope(self._repo, self.user_id, connection_id)

    @property
    def _cxp(self) -> tuple[int | None, int | None]:
        """Параметры условия `(? IS NULL OR connection_id = ?)`: без аккаунта — все данные пользователя."""
        return (self.connection_id, self.connection_id)

    def account_tag(self) -> str:
        """Подпись аккаунта для уведомлений; пустая, если у пользователя один аккаунт."""
        rows = self.list_connections()
        if len(rows) < 2 or self.connection_id is None:
            return ""
        for index, row in enumerate(rows, 1):
            if row.id == self.connection_id:
                return account_label(row, index)
        return ""

    def set_active_connection(self, connection_id: int) -> bool:
        conn = self.get_connection(connection_id)
        if conn is None or conn.status == "disabled":
            return False
        self.update_settings({"active_connection_id": int(connection_id)})
        return True

    def _now(self) -> str:
        return self._repo.now_iso()

    def now_iso(self) -> str:
        """UTC timestamp for persisted user-scoped scheduling and audit records."""
        return self._repo.now_iso()

    # --- пробный период (по Playerok-профилю) ---
    def trial_eligible(self) -> bool:
        return self._repo.trial_eligible(self.user_id)

    def claim_trial(self, account_id: str, days: int) -> Subscription | None:
        return self._repo.claim_trial(self.user_id, account_id, days)

    # --- настройки ---
    def get_settings(self) -> dict:
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT settings_json FROM user_settings WHERE user_id = ?", (self.user_id,)).fetchone()
            data = json.loads(r["settings_json"]) if r else {}
        if self.connection_id is not None:      # баланс и ход загрузки истории — свои у каждого аккаунта
            bucket = (data.get("accounts") or {}).get(str(self.connection_id)) or {}
            for key in ACCOUNT_KEYS:
                data.pop(key, None)
                if key in bucket:
                    data[key] = bucket[key]
        return data

    def update_settings(self, patch: dict) -> dict:
        """Сливает patch с текущими настройками; значение None удаляет ключ."""
        if not isinstance(patch, dict) or not all(isinstance(k, str) for k in patch):
            raise ValueError("Настройки должны быть словарём со строковыми ключами.")
        with self._db.tx() as c:
            r = c.execute("SELECT settings_json FROM user_settings WHERE user_id = ?", (self.user_id,)).fetchone()
            current = json.loads(r["settings_json"]) if r else {}
            for key, value in patch.items():
                target = current
                if key in ACCOUNT_KEYS and self.connection_id is not None:
                    target = current.setdefault("accounts", {}).setdefault(str(self.connection_id), {})
                if value is None:
                    target.pop(key, None)
                else:
                    target[key] = value
            text = json.dumps(current, ensure_ascii=False)
            if len(text.encode("utf-8")) > MAX_SETTINGS_BYTES:
                raise ValueError("Настройки слишком большие.")
            c.execute(
                "INSERT INTO user_settings(user_id, settings_json) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET settings_json = excluded.settings_json",
                (self.user_id, text))
        return self.get_settings() if self.connection_id is not None else current

    # --- командный доступ: все участники привязаны к владельцу этого scope ---
    def team_members_list(self) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT id,member_telegram_id,role,created_at,updated_at FROM team_members "
                "WHERE owner_user_id=? ORDER BY created_at DESC,id DESC", (self.user_id,)
            )]

    def team_member_add(self, member_telegram_id: int, role: str) -> dict | None:
        if isinstance(member_telegram_id, bool) or int(member_telegram_id) <= 0:
            raise ValueError("Некорректный Telegram ID сотрудника.")
        if role not in {"operator", "analyst"}:
            raise ValueError("Недопустимая роль сотрудника.")
        now = self._now()
        with self._db.tx() as c:
            owner = c.execute("SELECT telegram_id, id AS user_id FROM users WHERE id=?", (self.user_id,)).fetchone()
            if owner is None or int(owner["telegram_id"]) == int(member_telegram_id):
                raise ValueError("Нельзя добавить владельца как сотрудника.")
            try:
                c.execute(
                    "INSERT INTO team_members(owner_user_id,member_telegram_id,role,created_at,updated_at) "
                    "VALUES (?,?,?,?,?) ON CONFLICT(member_telegram_id) DO UPDATE SET "
                    "role=excluded.role,updated_at=excluded.updated_at "
                    "WHERE team_members.owner_user_id=excluded.owner_user_id",
                    (self.user_id, int(member_telegram_id), role, now, now),
                )
            except sqlite3.IntegrityError:
                return None
            row = c.execute(
                "SELECT id,member_telegram_id,role,created_at,updated_at FROM team_members "
                "WHERE owner_user_id=? AND member_telegram_id=?",
                (self.user_id, int(member_telegram_id)),
            ).fetchone()
            return dict(row) if row else None

    def team_member_remove(self, member_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute("DELETE FROM team_members WHERE id=? AND owner_user_id=?",
                             (int(member_id), self.user_id)).rowcount == 1

    # --- persistent review sync: unique by seller owner + Playerok connection + review ID ---
    def upsert_seller_reviews(self, rows: list[dict]) -> int:
        now, inserted = self._now(), 0
        with self._db.tx() as c:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                review_id = str(row.get("id") or "").strip()[:128]
                if not review_id or self.connection_id is None:
                    continue
                rating = row.get("rating")
                try:
                    rating_value = float(rating) if rating is not None and not isinstance(rating, bool) else None
                    if rating_value is not None and not 1 <= rating_value <= 5:
                        rating_value = None
                except (TypeError, ValueError, OverflowError):
                    rating_value = None
                values = (
                    self.user_id, self.connection_id, review_id,
                    str(row.get("deal_id") or "")[:128] or None,
                    str(row.get("item_name") or "")[:180] or None, rating_value,
                    str(row.get("text") or "")[:1200], str(row.get("status") or "")[:40],
                    str(row.get("buyer_username") or "")[:80] or None,
                    str(row.get("created_at") or "")[:40] or None,
                    str(row.get("updated_at") or "")[:40] or None, now,
                )
                cursor = c.execute(
                    "INSERT OR IGNORE INTO seller_reviews(user_id,connection_id,review_id,deal_id,item_name,rating,"
                    "review_text,status,buyer_username,created_at,updated_at,synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    values,
                )
                inserted += int(cursor.rowcount == 1)
                if cursor.rowcount == 0:
                    c.execute(
                        "UPDATE seller_reviews SET deal_id=COALESCE(?,deal_id),item_name=COALESCE(?,item_name),"
                        "rating=COALESCE(?,rating),review_text=?,status=?,buyer_username=COALESCE(?,buyer_username),"
                        "created_at=COALESCE(?,created_at),updated_at=COALESCE(?,updated_at),synced_at=? "
                        "WHERE user_id=? AND connection_id=? AND review_id=?",
                        (*values[3:11], now, self.user_id, self.connection_id, review_id),
                    )
        return inserted

    def list_seller_reviews(self, limit: int = 20, offset: int = 0) -> list[dict]:
        bounded = max(1, min(int(limit), 100))
        start = max(0, min(int(offset), 1_000_000))
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT review_id AS id,deal_id,item_name,rating,review_text AS text,status,buyer_username,"
                "created_at,updated_at,synced_at FROM seller_reviews "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "ORDER BY COALESCE(created_at,'') DESC,review_id DESC LIMIT ? OFFSET ?",
                (self.user_id, *self._cxp, bounded, start),
            )]

    def seller_review_count(self) -> int:
        with self._db.tx(write=False) as c:
            row = c.execute("SELECT COUNT(*) AS n FROM seller_reviews WHERE user_id=? AND (? IS NULL OR connection_id=?)",
                            (self.user_id, *self._cxp)).fetchone()
            return int(row["n"] or 0)

    def seller_review_sync_status(self) -> dict:
        settings = self.get_settings()
        return {"synced_at": settings.get("seller_review_sync_at"),
                "error": settings.get("seller_review_sync_error"),
                "partial": settings.get("seller_review_sync_partial") is True}

    # --- сделки ---
    def record_deal(self, playerok_deal_id: Any, status: Any, item_name: str = "",
                    price: Any = None, item_id: str | None = None, success_at: Any = None,
                    paid_at: Any = None, refund_at: Any = None, cancel_at: Any = None,
                    historical: bool = False, buyer_id: str | None = None) -> str:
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
        name = " ".join(str(item_name or "").split())
        buyer = str(buyer_id or "").strip()[:128] or None
        ts = self._now()
        paid_source = _normalise_event_time(paid_at) if category in ("active", "success") else None
        paid = paid_source or (ts if category in ("active", "success") and not historical else None)
        paid_verified = bool(paid_source)
        success = _normalise_event_time(success_at) if category == "success" else None
        if category == "success" and not historical and success is None:
            success = ts
        refund = _normalise_event_time(refund_at) if category == "refund" else None
        cancel = _normalise_event_time(cancel_at) if category == "cancelled" else None
        if not historical:
            if category == "refund" and refund is None:
                refund = ts
            if category == "cancelled" and cancel is None:
                cancel = ts
        with self._db.tx() as c:
            row = c.execute(
                "SELECT id, status, category, item_id, item_name, price, paid_at, paid_at_verified, success_at, refund_at, cancel_at, buyer_id "
                "FROM deals WHERE user_id = ? AND playerok_deal_id = ? AND (? IS NULL OR connection_id = ?)",
                (self.user_id, deal_key, *self._cxp),
            ).fetchone()
            current = row["category"] if row else None
            if category == current or (category == "success" and current == "refund"):
                # Историческая синхронизация корректирует время события из API, а не время импорта.
                paid_value = paid_source
                success_value = _normalise_event_time(success_at) if category == "success" else None
                better_paid = bool(paid_value and (not row["paid_at"] or not row["paid_at_verified"] or paid_value < row["paid_at"]))
                better_success = bool(success_value and success_value != row["success_at"])
                better_name = bool(name and not row["item_name"])
                better_price = row["price"] is None and value is not None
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
                        "success_at = CASE WHEN ? THEN ? ELSE success_at END, "
                        "refund_at = CASE WHEN ? THEN ? ELSE refund_at END, "
                        "cancel_at = CASE WHEN ? THEN ? ELSE cancel_at END, "
                        "item_name = CASE WHEN ? THEN ? ELSE item_name END, "
                        "price = COALESCE(price, ?), "
                        "item_id = CASE WHEN item_id IS NULL OR item_id = '' THEN ? ELSE item_id END, "
                        "buyer_id = CASE WHEN buyer_id IS NULL OR buyer_id = '' THEN ? ELSE buyer_id END, updated_at = ? "
                        "WHERE user_id = ? AND id = ?",
                        (int(better_status), str(status).strip().upper(), int(better_paid), paid_value,
                         int(better_paid), int(better_success), success_value,
                         int(replace_refund), refund, int(replace_cancel), cancel,
                         int(better_name), name, value, item_id, buyer, ts, self.user_id, row["id"]),
                    )
                    business_update = any((better_paid, better_success, better_name, better_price, better_item,
                                           replace_refund, replace_cancel, better_buyer))
                    # Keep the established event result contract: a same-category PAID/SENT
                    # status refinement is persisted for SLA correctness but remains duplicate.
                    return "updated" if business_update else "duplicate"
                return "duplicate" if category == current else "ignored"
            if category not in ALLOWED_TRANSITIONS.get(current, set()):
                return "ignored"
            raw_status = str(status).strip().upper()
            if row is None:
                c.execute(
                    "INSERT INTO deals(user_id, playerok_deal_id, item_id, item_name, status, category, price, "
                    "paid_at, success_at, refund_at, cancel_at, created_at, updated_at, connection_id, buyer_id, paid_at_verified) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self.user_id, deal_key, item_id, name, raw_status, category, value,
                     paid, success, refund, cancel, ts, ts, self.connection_id, buyer, int(paid_verified)))
                return "new"
            c.execute(
                "UPDATE deals SET status = ?, category = ?, "
                "paid_at = CASE WHEN ? IS NULL THEN paid_at "
                "WHEN paid_at IS NULL OR paid_at_verified = 0 OR ? < paid_at THEN ? ELSE paid_at END, "
                "paid_at_verified = CASE WHEN ? THEN 1 ELSE paid_at_verified END, "
                "success_at = COALESCE(?, success_at), refund_at = COALESCE(?, refund_at), "
                "cancel_at = COALESCE(?, cancel_at), item_name = CASE WHEN item_name = '' THEN ? ELSE item_name END, "
                "price = COALESCE(price, ?), "
                "item_id = CASE WHEN item_id IS NULL OR item_id = '' THEN ? ELSE item_id END, "
                "buyer_id = CASE WHEN buyer_id IS NULL OR buyer_id = '' THEN ? ELSE buyer_id END, updated_at = ? "
                "WHERE user_id = ? AND id = ?",
                (raw_status, category, paid_source, paid_source, paid_source, int(paid_verified), success, refund, cancel, name, value, item_id, buyer, ts,
                 self.user_id, row["id"]))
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
        bounded = max(1, min(int(limit), 100))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT * FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND category='active' AND (status='SENT' OR (status='PAID' AND ("
                "EXISTS (SELECT 1 FROM customer_deliveries cd WHERE cd.user_id=deals.user_id "
                "AND cd.connection_id IS deals.connection_id AND cd.playerok_deal_id=deals.playerok_deal_id "
                "AND cd.status='sent') OR EXISTS (SELECT 1 FROM processed_events pe "
                "WHERE pe.user_id=deals.user_id AND pe.event_type='auto_confirm_delivery_verified' "
                "AND pe.event_id=CASE WHEN deals.connection_id IS NULL THEN deals.playerok_deal_id "
                "ELSE CAST(deals.connection_id AS TEXT)||':'||deals.playerok_deal_id END)))) "
                "ORDER BY updated_at DESC,id DESC LIMIT ?",
                (self.user_id, *self._cxp, bounded),
            ).fetchall()
        return [_deal(row) for row in rows]

    # --- Buyer CRM: покупатели выводятся только из реальных исходящих сделок аккаунта ---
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
        buyer = str(buyer_id or "").strip()[:128]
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
        buyer = str(buyer_id or "").strip()[:128]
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
                "SUM(CASE WHEN d.category IN ('success','active') THEN 1 ELSE 0 END) AS purchase_count,"
                "SUM(CASE WHEN d.category='success' THEN 1 ELSE 0 END) AS sales_count,"
                "SUM(CASE WHEN d.category IN ('success','active') THEN COALESCE(d.price,0) ELSE 0 END) AS spent_total,"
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

    def buyer_crm_count(self) -> int:
        """Количество уникальных покупателей в пределах текущего UserScope/аккаунта."""
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT COUNT(DISTINCT buyer_id) AS n FROM deals WHERE user_id=? "
                "AND (? IS NULL OR connection_id=?) AND buyer_id IS NOT NULL AND buyer_id<>''",
                (self.user_id, *self._cxp),
            ).fetchone()
        return int(row["n"] or 0)

    def buyer_crm_get(self, buyer_id: str) -> dict | None:
        buyer = str(buyer_id or "").strip()[:128]
        if not buyer:
            return None
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT d.buyer_id,COUNT(*) AS deals_count,"
                "SUM(CASE WHEN d.category IN ('success','active') THEN 1 ELSE 0 END) AS purchase_count,"
                "SUM(CASE WHEN d.category='success' THEN 1 ELSE 0 END) AS sales_count,"
                "SUM(CASE WHEN d.category IN ('success','active') THEN COALESCE(d.price,0) ELSE 0 END) AS spent_total,"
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

    def buyer_profile_save(self, buyer_id: str, segment: str, tags: list[str], note: str) -> dict | None:
        buyer = str(buyer_id or "").strip()[:128]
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
                "COALESCE(SUM(price),0) AS revenue,COUNT(price) AS priced_count "
                "FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND success_at>=? AND success_at<? GROUP BY substr(success_at,1,10) ORDER BY day",
                (self.user_id, *self._cxp, start, end),
            )]

    def deadline_deals(self, limit: int = 100) -> list[dict]:
        """Only verified PAID (not yet SENT) deals in this user/account scope."""
        safe_limit = max(1, min(int(limit), 500))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT playerok_deal_id,item_name,price,paid_at,paid_at_verified,status "
                "FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND category='active' AND status='PAID' ORDER BY paid_at ASC,id ASC LIMIT ?",
                (self.user_id, *self._cxp, safe_limit),
            ).fetchall()
            return [dict(row) for row in rows]

    # --- периоды для отчётов: (кол-во, сумма цен, сделок без цены) ---
    def period_summary(self, column: str, start: str, end: str) -> tuple[int, float, int]:
        with self._db.tx(write=False) as c:
            if column == "success_at":
                r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price), 0) t, COALESCE(SUM(price IS NULL), 0) z FROM deals "
                              "WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND success_at >= ? AND success_at < ?", (self.user_id, *self._cxp, start, end)).fetchone()
            elif column == "paid_at":     # только ещё не подтверждённые
                r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price), 0) t, COALESCE(SUM(price IS NULL), 0) z FROM deals "
                              "WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND category = 'active' AND paid_at >= ? AND paid_at < ?",
                              (self.user_id, *self._cxp, start, end)).fetchone()
            elif column == "refund_at":
                r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price), 0) t, COALESCE(SUM(price IS NULL), 0) z FROM deals "
                              "WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND refund_at >= ? AND refund_at < ?", (self.user_id, *self._cxp, start, end)).fetchone()
            elif column == "cancel_at":
                r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price), 0) t, COALESCE(SUM(price IS NULL), 0) z FROM deals "
                              "WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND cancel_at >= ? AND cancel_at < ?", (self.user_id, *self._cxp, start, end)).fetchone()
            else:
                raise ValueError("Недопустимое поле периода.")
            return r["n"], float(r["t"]), int(r["z"])

    def category_summary(self, category: str) -> tuple[int, float, int, int]:
        """All-time category totals, including events whose API timestamp is unknown.

        Returns (count, amount, missing_price_count, missing_event_time_count).
        """
        if category not in {"active", "success", "refund", "cancelled"}:
            raise ValueError("Недопустимая категория сделки.")
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(price),0) AS total, "
                "COALESCE(SUM(price IS NULL),0) AS missing_price, "
                "COALESCE(SUM(CASE WHEN category='refund' THEN refund_at IS NULL "
                "WHEN category='cancelled' THEN cancel_at IS NULL ELSE 0 END),0) AS missing_time "
                "FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) AND category=?",
                (self.user_id, *self._cxp, category),
            ).fetchone()
        return (int(row["n"] or 0), float(row["total"] or 0),
                int(row["missing_price"] or 0), int(row["missing_time"] or 0))

    def period_sold_items(self, start: str, end: str, limit: int) -> list[tuple[str, float | None, str]]:
        with self._db.tx(write=False) as c:
            return [(r["item_name"], r["price"], r["success_at"]) for r in c.execute(
                "SELECT item_name, price, success_at FROM deals WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND success_at >= ? "
                "AND success_at < ? ORDER BY success_at LIMIT ?", (self.user_id, *self._cxp, start, end, limit))]

    def period_profit_summary(self, start: str, end: str) -> dict[str, int | float]:
        """Финансовая сводка подтверждённых продаж в [start, end), только текущего пользователя.

        Прибыль рассчитывается только там, где пользователь указал себестоимость.
        Возвраты не маскируются: их сумма/количество берутся отдельно через period_summary().
        """
        with self._db.tx(write=False) as c:
            r = c.execute(
                "SELECT COUNT(*) AS sales_count, "
                "COALESCE(SUM(d.price), 0) AS revenue, "
                "COUNT(p.deal_id) AS costed_count, "
                "COALESCE(SUM(p.cost_price), 0) AS recorded_cost, "
                "COALESCE(SUM(p.profit), 0) AS gross_profit, "
                "COALESCE(SUM(CASE WHEN d.price IS NOT NULL AND p.deal_id IS NULL THEN 1 ELSE 0 END), 0) AS missing_cost, "
                "COALESCE(SUM(CASE WHEN d.price IS NULL THEN 1 ELSE 0 END), 0) AS missing_price "
                "FROM deals d LEFT JOIN profit_records p ON p.user_id = d.user_id AND p.deal_id = d.id "
                "WHERE d.user_id = ? AND (? IS NULL OR d.connection_id = ?) AND d.success_at >= ? AND d.success_at < ?",
                (self.user_id, *self._cxp, start, end),
            ).fetchone()
            return {
                "sales_count": int(r["sales_count"]),
                "revenue": float(r["revenue"]),
                "costed_count": int(r["costed_count"]),
                "recorded_cost": float(r["recorded_cost"]),
                "gross_profit": float(r["gross_profit"]),
                "missing_cost": int(r["missing_cost"]),
                "missing_price": int(r["missing_price"]),
            }

    def period_profit_rows(self, start: str, end: str) -> list[dict]:
        """Подтверждённые продажи периода с известной ценой: item_id, price, cost_price (None, если не указана)."""
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT d.item_id, d.price, p.cost_price "
                "FROM deals d LEFT JOIN profit_records p ON p.user_id = d.user_id AND p.deal_id = d.id "
                "WHERE d.user_id = ? AND (? IS NULL OR d.connection_id = ?) AND d.success_at >= ? AND d.success_at < ? AND d.price IS NOT NULL",
                (self.user_id, *self._cxp, start, end))]

    def list_deal_financial_rows(self, start: str, end: str) -> list[dict]:
        """Все сделки с финансовыми полями, у которых событие попало в период пользователя."""
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT d.playerok_deal_id,d.item_id,d.item_name,d.status,d.category,d.price,"
                "d.paid_at,d.success_at,d.refund_at,d.cancel_at,p.cost_price,p.profit "
                "FROM deals d LEFT JOIN profit_records p ON p.user_id=d.user_id AND p.deal_id=d.id "
                "WHERE d.user_id=? AND (? IS NULL OR d.connection_id = ?) AND ((d.paid_at>=? AND d.paid_at<?) OR (d.success_at>=? AND d.success_at<?) "
                "OR (d.refund_at>=? AND d.refund_at<?) OR (d.cancel_at>=? AND d.cancel_at<?)) "
                "ORDER BY COALESCE(d.success_at,d.paid_at,d.refund_at,d.cancel_at),d.id",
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
                          "WHERE user_id = ? AND id = ? AND success_at IS NOT NULL", (self.user_id, int(pk))).fetchone()
            return dict(r) if r else None

    def apply_item_costs(self, costs: dict, default: float | None = None) -> int:
        """Себестоимость в подтверждённые продажи с известной ценой.

        Порядок приоритета: ручная запись по сделке > себестоимость товара > общая (default).
        Записи, подставленные общей настройкой (is_default=1), перекрываются себестоимостью товара и
        пересчитываются при смене общей; ручные записи не трогаются."""
        valid = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e12
        default = float(default) if valid(default) else None
        effective_costs = dict(costs or {})
        effective_costs.update(self.catalog_item_cost_defaults())
        if not effective_costs and default is None:
            return 0
        done = 0
        with self._db.tx() as c:
            rows = c.execute(
                "SELECT d.id, d.item_id, d.price, p.deal_id AS rec, p.is_default AS isdef, p.cost_price AS old "
                "FROM deals d LEFT JOIN profit_records p ON p.user_id = d.user_id AND p.deal_id = d.id "
                "WHERE d.user_id = ? AND (? IS NULL OR d.connection_id = ?) "
                "AND d.success_at IS NOT NULL AND d.price IS NOT NULL "
                "AND (p.deal_id IS NULL OR p.is_default = 1)", (self.user_id, *self._cxp)).fetchall()
            for r in rows:
                item_cost = effective_costs.get(str(r["item_id"])) if r["item_id"] is not None else None
                if valid(item_cost):
                    cost, is_def = float(item_cost), 0
                elif default is not None:
                    cost, is_def = default, 1
                else:
                    continue
                if r["rec"] is not None and r["isdef"] == is_def and float(r["old"]) == cost:
                    continue                                                  # уже актуально
                c.execute("INSERT INTO profit_records(user_id, deal_id, cost_price, profit, is_default) VALUES (?,?,?,?,?) "
                          "ON CONFLICT(deal_id) DO UPDATE SET cost_price=excluded.cost_price, profit=excluded.profit, "
                          "is_default=excluded.is_default WHERE profit_records.user_id = excluded.user_id "
                          "AND profit_records.is_default = 1",
                          (self.user_id, r["id"], cost, r["price"] - cost, is_def))
                done += 1
        return done

    def clear_default_costs(self) -> int:
        """Убирает только автоматические себестоимости текущего подключения."""
        with self._db.tx() as c:
            return c.execute(
                "DELETE FROM profit_records WHERE user_id=? AND is_default=1 AND (? IS NULL OR deal_id IN "
                "(SELECT id FROM deals WHERE user_id=? AND connection_id=?))",
                (self.user_id, self.connection_id, self.user_id, self.connection_id),
            ).rowcount

    # --- события (защита от дублей) ---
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

    # --- прибыль: только при известной себестоимости и известной цене ---
    def set_profit(self, deal_id: int, cost_price: float) -> float:
        cost = float(cost_price)
        if not cost >= 0 or cost == float("inf"):
            raise ValueError("Себестоимость должна быть неотрицательным числом.")
        with self._db.tx() as c:
            r = c.execute("SELECT price FROM deals WHERE user_id = ? AND id = ? AND (? IS NULL OR connection_id = ?)",
                          (self.user_id, deal_id, *self._cxp)).fetchone()
            if r is None:
                raise DealNotFound("Сделка не найдена.")
            if r["price"] is None:
                raise ValueError("У сделки неизвестна цена — прибыль не считается.")
            profit = r["price"] - cost
            c.execute(
                "INSERT INTO profit_records(user_id, deal_id, cost_price, profit) VALUES (?,?,?,?) "
                "ON CONFLICT(deal_id) DO UPDATE SET cost_price = excluded.cost_price, profit = excluded.profit, "
                "is_default = 0 WHERE profit_records.user_id = excluded.user_id",
                (self.user_id, deal_id, cost, profit))
            return profit

    def get_profit(self, deal_id: int) -> dict | None:
        with self._db.tx(write=False) as c:
            r = c.execute(
                "SELECT p.deal_id,p.cost_price,p.profit FROM profit_records p JOIN deals d "
                "ON d.id=p.deal_id AND d.user_id=p.user_id WHERE p.user_id=? AND p.deal_id=? "
                "AND (? IS NULL OR d.connection_id=?)",
                (self.user_id, deal_id, *self._cxp),
            ).fetchone()
            return dict(r) if r else None

    def list_profit(self) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT p.deal_id,p.cost_price,p.profit FROM profit_records p JOIN deals d "
                "ON d.id=p.deal_id AND d.user_id=p.user_id WHERE p.user_id=? "
                "AND (? IS NULL OR d.connection_id=?) ORDER BY p.deal_id",
                (self.user_id, *self._cxp))]

    def set_catalog_item_cost_default(self, item_id: str, cost_price_rub: float,
                                      source_amount: float, source_currency: str,
                                      fx_rate: float | None = None) -> None:
        """Запоминает себестоимость новой карточки в рамках конкретного подключения."""
        item = str(item_id).strip()
        currency = str(source_currency).upper()
        values = (float(cost_price_rub), float(source_amount))
        if self.connection_id is None or not item or len(item) > 128 or currency not in {"RUB", "USDT"}:
            raise ValueError("Некорректная себестоимость товара.")
        if any(not (v >= 0 and v < 1e12) for v in values):
            raise ValueError("Себестоимость должна быть неотрицательной.")
        rate = float(fx_rate) if fx_rate is not None else None
        if rate is not None and not (0 < rate < 1e9):
            raise ValueError("Некорректный курс пересчёта.")
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO playerok_item_cost_defaults(user_id,connection_id,item_id,cost_price_rub,source_amount,source_currency,fx_rate,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(user_id,connection_id,item_id) DO UPDATE SET "
                "cost_price_rub=excluded.cost_price_rub,source_amount=excluded.source_amount,"
                "source_currency=excluded.source_currency,fx_rate=excluded.fx_rate,updated_at=excluded.updated_at",
                (self.user_id, self.connection_id, item, values[0], values[1], currency, rate, self._now()),
            )

    def catalog_item_cost_defaults(self) -> dict[str, float]:
        if self.connection_id is None:
            return {}
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id,cost_price_rub FROM playerok_item_cost_defaults WHERE user_id=? AND connection_id=?",
                (self.user_id, self.connection_id),
            ).fetchall()
        return {str(row["item_id"]): float(row["cost_price_rub"]) for row in rows}

    def clear_catalog_item_cost_default(self, item_id: str) -> bool:
        """Удаляет себестоимость карточки только в текущем подключении Playerok."""
        item = str(item_id or "").strip()
        if self.connection_id is None or not item or len(item) > 128:
            return False
        with self._db.tx() as c:
            cur = c.execute(
                "DELETE FROM playerok_item_cost_defaults WHERE user_id=? AND connection_id=? AND item_id=?",
                (self.user_id, self.connection_id, item),
            )
        return cur.rowcount > 0

    def catalog_item_cost(self, item_id: str) -> dict | None:
        if self.connection_id is None:
            return None
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT item_id,cost_price_rub,source_amount,source_currency,fx_rate,updated_at "
                "FROM playerok_item_cost_defaults WHERE user_id=? AND connection_id=? AND item_id=?",
                (self.user_id, self.connection_id, str(item_id)),
            ).fetchone()
        return dict(row) if row else None

    def catalog_usage_record(self, *, game_id: str, game_name: str, category_id: str,
                             category_name: str, obtaining_type_id: str, obtaining_name: str,
                             options: list[dict] | None = None) -> None:
        """Учитывает созданную карточку для персонального списка популярных позиций."""
        if self.connection_id is None:
            return
        values = [str(value).strip() for value in
                  (game_id, game_name, category_id, category_name, obtaining_type_id, obtaining_name)]
        if any(not value or len(value) > 160 for value in values):
            return
        game_id, game_name, category_id, category_name, obtaining_type_id, obtaining_name = values
        safe_options = []
        for option in options or []:
            if not isinstance(option, dict):
                continue
            safe = {key: str(option.get(key) or "")[:160] for key in ("id", "field", "value", "group", "label", "type")}
            if safe["id"]:
                safe_options.append(safe)
        safe_options.sort(key=lambda row: (row["field"], row["id"], row["value"]))
        options_json = json.dumps(safe_options, ensure_ascii=False, separators=(",", ":"))
        variant = json.dumps(
            [(row["field"], row["id"], row["value"]) for row in safe_options],
            ensure_ascii=False, separators=(",", ":"),
        )
        catalog_key = hashlib.sha256(
            "|".join((game_id, category_id, obtaining_type_id, variant)).encode("utf-8")
        ).hexdigest()
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO playerok_catalog_usage(user_id,connection_id,catalog_key,game_id,game_name,"
                "category_id,category_name,obtaining_type_id,obtaining_name,options_json,selected_count,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,1,?) ON CONFLICT(user_id,connection_id,catalog_key) DO UPDATE SET "
                "game_name=excluded.game_name,category_name=excluded.category_name,"
                "obtaining_name=excluded.obtaining_name,options_json=excluded.options_json,"
                "selected_count=playerok_catalog_usage.selected_count+1,updated_at=excluded.updated_at",
                (self.user_id, self.connection_id, catalog_key, game_id, game_name, category_id,
                 category_name, obtaining_type_id, obtaining_name, options_json, self._now()),
            )

    def catalog_usage_popular(self, limit: int = 12) -> list[dict]:
        if self.connection_id is None:
            return []
        safe_limit = max(1, min(int(limit), 30))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT game_id,game_name,category_id,category_name,obtaining_type_id,obtaining_name,"
                "options_json,selected_count,updated_at FROM playerok_catalog_usage WHERE user_id=? AND connection_id=? "
                "ORDER BY selected_count DESC,updated_at DESC LIMIT ?",
                (self.user_id, self.connection_id, safe_limit),
            ).fetchall()
        return [dict(row) for row in rows]

    # --- публичный каталог Playerok (кеш по активному подключению) ---
    def catalog_cache_get(self, cache_key: str, ttl_seconds: int = 900) -> dict | None:
        if self.connection_id is None:
            return None
        safe_ttl = max(30, min(int(ttl_seconds), 86400))
        try:
            cutoff = iso(datetime.fromisoformat(self._now().replace("Z", "+00:00")) - timedelta(seconds=safe_ttl))
        except (TypeError, ValueError):
            cutoff = iso(utcnow() - timedelta(seconds=safe_ttl))
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT payload_json FROM playerok_catalog_cache WHERE user_id=? AND connection_id=? "
                "AND cache_key=? AND cached_at>=?",
                (self.user_id, self.connection_id, str(cache_key)[:240], cutoff),
            ).fetchone()
        if row is None:
            return None
        try:
            value = json.loads(row["payload_json"])
            return value if isinstance(value, dict) else None
        except (TypeError, json.JSONDecodeError):
            return None

    def catalog_cache_put(self, cache_key: str, payload: dict) -> None:
        if self.connection_id is None or not isinstance(payload, dict):
            return
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(raw.encode("utf-8")) > 400_000:
            return
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO playerok_catalog_cache(user_id,connection_id,cache_key,payload_json,cached_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(user_id,connection_id,cache_key) DO UPDATE SET "
                "payload_json=excluded.payload_json,cached_at=excluded.cached_at",
                (self.user_id, self.connection_id, str(cache_key)[:240], raw, self._now()),
            )
            try:
                prune_before = iso(datetime.fromisoformat(self._now().replace("Z", "+00:00")) - timedelta(days=7))
            except (TypeError, ValueError):
                prune_before = iso(utcnow() - timedelta(days=7))
            c.execute(
                "DELETE FROM playerok_catalog_cache WHERE user_id=? AND connection_id=? AND cached_at<?",
                (self.user_id, self.connection_id, prune_before),
            )

    # --- кэш товаров (items_cache) ---
    def items_cache_clock(self) -> str:
        return self._now()

    def items_cache_known(self) -> dict[str, str | None]:
        with self._db.tx(write=False) as c:
            return {r["item_id"]: r["approval_date"] for r in c.execute(
                "SELECT item_id, approval_date FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id = ?)", (self.user_id, *self._cxp))}

    def items_cache_names(self, item_ids: list[str]) -> dict[str, str]:
        """Returns cached own-item names for this connection; no external IDs are accepted as scope."""
        ids = list(dict.fromkeys(str(value).strip()[:128] for value in item_ids if str(value).strip()))[:200]
        if not ids:
            return {}
        requested = set(ids)
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id,name FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id=?)",
                (self.user_id, *self._cxp),
            ).fetchall()
        return {str(row["item_id"]): str(row["name"] or "")
                for row in rows if str(row["item_id"]) in requested}

    def items_cache_search(self, query: str, limit: int = 20) -> list[dict]:
        """Search own cached listings by Unicode casefolded title, scoped to the active connection."""
        needle = " ".join(str(query or "").split()).casefold()
        if len(needle) < 2:
            return []
        bounded = max(1, min(int(limit), 50))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id AS id,name,price,status FROM items_cache "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) ORDER BY name COLLATE NOCASE,item_id",
                (self.user_id, *self._cxp),
            ).fetchall()
        matches = []
        for row in rows:
            value = dict(row)
            if needle in str(value.get("name") or "").casefold():
                matches.append(value)
                if len(matches) >= bounded:
                    break
        return matches

    def items_cache_upsert(self, rows: list[dict]) -> None:
        if not rows:
            return
        now = self._now()
        with self._db.tx() as c:
            c.executemany(
                "INSERT INTO items_cache(user_id,item_id,name,price,status,approval_date,synced_at,connection_id,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(user_id, COALESCE(connection_id, 0), item_id) DO UPDATE SET name=excluded.name, "
                "price=excluded.price, status=excluded.status, "
                "approval_date=COALESCE(excluded.approval_date, items_cache.approval_date), "
                "created_at=COALESCE(excluded.created_at, items_cache.created_at), "
                "synced_at=excluded.synced_at",
                [(self.user_id, str(r["id"]), str(r.get("name") or "Без названия"),
                  r.get("price"), str(r.get("status") or ""), r.get("approval_date"), now, self.connection_id,
                  r.get("created_at")) for r in rows])

    def items_cache_prune(self, status: str, before_iso: str) -> int:
        with self._db.tx() as c:
            return c.execute("DELETE FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id = ?) AND status=? AND synced_at<?",
                             (self.user_id, *self._cxp, status, before_iso)).rowcount

    def items_cache_old(self, status: str, cutoff_iso: str, limit: int) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT item_id AS id, name, approval_date FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id = ?) AND status=? "
                "AND approval_date IS NOT NULL AND approval_date<=? ORDER BY approval_date LIMIT ?",
                (self.user_id, *self._cxp, status, cutoff_iso, limit))]

    def items_cache_count(self, status: str | None = None) -> int:
        with self._db.tx(write=False) as c:
            if status:
                return c.execute("SELECT COUNT(*) FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id = ?) AND status=?",
                                 (self.user_id, *self._cxp, status)).fetchone()[0]
            return c.execute("SELECT COUNT(*) FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id = ?)", (self.user_id, *self._cxp)).fetchone()[0]

    def items_cache_list(self) -> list[dict]:
        """Полный локальный каталог текущего аккаунта для быстрой аналитики."""
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id AS id,name,price,status,approval_date,created_at "
                "FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "ORDER BY item_id",
                (self.user_id, *self._cxp),
            ).fetchall()
        return [dict(row) for row in rows]

    # --- пользовательская CRM-разметка собственных карточек ---
    @staticmethod
    def _organization_row(row) -> dict | None:
        if row is None:
            return None
        item = dict(row)
        try:
            tags = json.loads(item.pop("tags_json", "[]"))
        except (TypeError, ValueError):
            tags = []
        item["tags"] = [str(tag)[:32] for tag in tags if isinstance(tag, str)][:12] if isinstance(tags, list) else []
        item["favorite"] = bool(item.get("favorite"))
        return item

    def item_organization_map(self, item_ids: list[str]) -> dict[str, dict]:
        ids = list(dict.fromkeys(str(value)[:128] for value in item_ids if value))[:100]
        if not ids:
            return {}
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id,name,folder,tags_json,favorite,note FROM item_organization "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND item_id IN (SELECT CAST(value AS TEXT) FROM json_each(?))",
                (self.user_id, *self._cxp, json.dumps(ids, ensure_ascii=False)),
            ).fetchall()
        return {str(row["item_id"]): self._organization_row(row) for row in rows}

    def item_organization_get(self, item_id: str) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT item_id,name,folder,tags_json,favorite,note,created_at,updated_at FROM item_organization "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) AND item_id=? LIMIT 1",
                (self.user_id, *self._cxp, str(item_id)[:128]),
            ).fetchone()
        return self._organization_row(row)

    def item_organization_save(self, item_id: str, name: str, folder: str, tags: list[str], note: str,
                               favorite: bool | None = None) -> dict:
        item_id = str(item_id).strip()[:128]
        if not item_id:
            raise ValueError("Не указан ID карточки.")
        existing = self.item_organization_get(item_id)
        is_favorite = bool(existing.get("favorite")) if existing and favorite is None else bool(favorite)
        now = self._now()
        safe_tags = list(dict.fromkeys(str(tag).strip()[:32] for tag in tags if str(tag).strip()))[:12]
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO item_organization(user_id,connection_id,item_id,name,folder,tags_json,favorite,note,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET name=excluded.name,folder=excluded.folder, "
                "tags_json=excluded.tags_json,favorite=excluded.favorite,note=excluded.note,updated_at=excluded.updated_at",
                (self.user_id, self.connection_id, item_id, str(name or "")[:140], str(folder or "")[:40],
                 json.dumps(safe_tags, ensure_ascii=False), int(is_favorite), str(note or "")[:300], now, now),
            )
        return self.item_organization_get(item_id) or {}

    def item_organization_toggle_favorite(self, item_id: str, name: str = "") -> bool:
        existing = self.item_organization_get(item_id)
        new_value = not bool(existing and existing.get("favorite"))
        self.item_organization_save(
            item_id, name or (existing or {}).get("name", ""),
            (existing or {}).get("folder", ""), (existing or {}).get("tags", []),
            (existing or {}).get("note", ""), favorite=new_value,
        )
        return new_value

    def item_organization_list(self, *, favorites_only: bool = False, folder: str | None = None,
                               limit: int = 40) -> list[dict]:
        selected_folder = str(folder)[:40] if folder is not None else None
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT o.item_id,COALESCE(NULLIF(o.name,''),i.name,'') AS name,o.folder,o.tags_json,o.favorite,o.note,o.updated_at, "
                "i.price,i.status,i.created_at,i.approval_date FROM item_organization o "
                "LEFT JOIN items_cache i ON i.user_id=o.user_id AND i.item_id=o.item_id "
                "AND COALESCE(i.connection_id,0)=COALESCE(o.connection_id,0) "
                "WHERE o.user_id=? AND (? IS NULL OR o.connection_id=?) "
                "AND (?=0 OR o.favorite=1) AND (? IS NULL OR o.folder=?) "
                "ORDER BY o.favorite DESC,o.folder,o.updated_at DESC LIMIT ?",
                (self.user_id, *self._cxp, int(favorites_only), selected_folder, selected_folder,
                 max(1, min(int(limit), 100))),
            ).fetchall()
        return [self._organization_row(row) for row in rows]

    def item_organization_folders(self) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT folder,COUNT(*) AS count,SUM(favorite) AS favorites FROM item_organization "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) AND folder<>'' "
                "GROUP BY folder ORDER BY folder LIMIT 40",
                (self.user_id, *self._cxp),
            )]

    # --- автовыдача товаров пользователя ---
    def set_customer_delivery_item(self, item_id: str, secret_ref: str) -> dict:
        now = self._now()
        with self._db.tx() as c:
            c.execute("INSERT INTO customer_delivery_items(user_id,connection_id,item_id,secret_ref,enabled,created_at,updated_at) "
                      "VALUES (?,?,?, ?,1,?,?) "
                      "ON CONFLICT(user_id, COALESCE(connection_id, 0), item_id) DO UPDATE SET "
                      "secret_ref=excluded.secret_ref,enabled=1,updated_at=excluded.updated_at",
                      (self.user_id, self.connection_id, str(item_id), str(secret_ref), now, now))
            row = c.execute("SELECT item_id,secret_ref,enabled,stock_left,stock_mode,created_at,updated_at FROM customer_delivery_items "
                            "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                            (self.user_id, str(item_id), *self._cxp)).fetchone()
            return dict(row)

    def get_customer_delivery_item(self, item_id: str) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute("SELECT item_id,secret_ref,enabled,stock_left,stock_mode,created_at,updated_at FROM customer_delivery_items "
                            "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                            (self.user_id, str(item_id), *self._cxp)).fetchone()
            return dict(row) if row else None

    def list_customer_delivery_items(self) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute("SELECT item_id,enabled,stock_left,stock_mode,created_at,updated_at "
                    "FROM customer_delivery_items WHERE user_id=? AND (? IS NULL OR connection_id=?) ORDER BY item_id",
                    (self.user_id, *self._cxp))]

    def customer_delivery_stock_add(self, item_id: str, secret_refs: list[str]) -> int:
        """Adds encrypted one-time entries and switches a template to pool mode atomically."""
        refs = [str(ref) for ref in secret_refs if ref]
        if not refs:
            return 0
        now = self._now()
        with self._db.tx() as c:
            template = c.execute(
                "SELECT stock_left,stock_mode FROM customer_delivery_items WHERE user_id=? AND item_id=? "
                "AND (? IS NULL OR connection_id=?)",
                (self.user_id, str(item_id), *self._cxp),
            ).fetchone()
            if template is None:
                raise ValueError("Шаблон автовыдачи не найден.")
            if template["stock_left"] is not None:
                raise ValueError("Сначала снимите старый лимит выдач, затем используйте одноразовый склад.")
            c.execute(
                "UPDATE customer_delivery_items SET stock_mode='pool',updated_at=? WHERE user_id=? AND item_id=? "
                "AND (? IS NULL OR connection_id=?)",
                (now, self.user_id, str(item_id), *self._cxp),
            )
            c.executemany(
                "INSERT INTO customer_delivery_stock_items(user_id,connection_id,template_item_id,secret_ref,status,created_at,updated_at) "
                "VALUES (?,?,?,?,'available',?,?)",
                [(self.user_id, self.connection_id, str(item_id), ref, now, now) for ref in refs],
            )
        return len(refs)

    def customer_delivery_stock_summary(self) -> list[dict]:
        """Only counts and states; never returns SecretStore references or payloads."""
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT template_item_id, status, COUNT(*) AS amount FROM customer_delivery_stock_items "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) GROUP BY template_item_id,status",
                (self.user_id, *self._cxp),
            ).fetchall()
        grouped: dict[str, dict[str, int]] = {}
        for row in rows:
            grouped.setdefault(str(row["template_item_id"]), {})[str(row["status"])] = int(row["amount"])
        return [{"item_id": key, **{name: values.get(name, 0) for name in
                ("available", "reserved", "sent", "unknown", "abandoned")}}
                for key, values in sorted(grouped.items())]

    def customer_delivery_stock_available_ids(self, item_id: str, limit: int = 100) -> list[dict]:
        """IDs and timestamps for unused inventory only; never returns encrypted refs or payloads."""
        bounded = max(1, min(int(limit), 200))
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT id,status,created_at,updated_at FROM customer_delivery_stock_items "
                "WHERE user_id=? AND template_item_id=? AND (? IS NULL OR connection_id=?) "
                "AND status='available' ORDER BY id DESC LIMIT ?",
                (self.user_id, str(item_id), *self._cxp, bounded),
            )]

    def customer_delivery_stock_remove(self, stock_id: int) -> str | None:
        """Only unused stock can be removed. Reserved/unknown/sent entries are immutable."""
        with self._db.tx() as c:
            row = c.execute(
                "SELECT secret_ref FROM customer_delivery_stock_items WHERE id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?) AND status='available'",
                (int(stock_id), self.user_id, *self._cxp),
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "DELETE FROM customer_delivery_stock_items WHERE id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?) AND status='available'",
                (int(stock_id), self.user_id, *self._cxp),
            )
            return str(row["secret_ref"])

    def customer_delivery_stock_clear_available(self, item_id: str) -> list[str]:
        """Deletes only unused encrypted stock; in-flight entries remain bound to their deals."""
        with self._db.tx() as c:
            rows = c.execute(
                "SELECT id,secret_ref FROM customer_delivery_stock_items WHERE user_id=? AND template_item_id=? "
                "AND (? IS NULL OR connection_id=?) AND status='available'",
                (self.user_id, str(item_id), *self._cxp),
            ).fetchall()
            if rows:
                c.execute(
                    "DELETE FROM customer_delivery_stock_items WHERE user_id=? AND template_item_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status='available'",
                    (self.user_id, str(item_id), *self._cxp),
                )
            return [str(row["secret_ref"]) for row in rows]

    def set_customer_delivery_stock(self, item_id: str, left: int | None) -> bool:
        """Лимит выдач по шаблону: None — без лимита. Не меняет секрет и признак enabled."""
        if left is not None and (not isinstance(left, int) or left < 0):
            raise ValueError("Лимит должен быть целым числом не меньше 0.")
        with self._db.tx() as c:
            row = c.execute("SELECT stock_mode FROM customer_delivery_items WHERE user_id=? AND item_id=? "
                            "AND (? IS NULL OR connection_id=?)",
                            (self.user_id, str(item_id), *self._cxp)).fetchone()
            if row is None:
                return False
            if row["stock_mode"] == "pool" and left is not None:
                raise ValueError("Для одноразового склада используйте импорт позиций, а не лимит выдач.")
            return c.execute("UPDATE customer_delivery_items SET stock_left=?,updated_at=? WHERE user_id=? AND item_id=? "
                             "AND (? IS NULL OR connection_id=?)",
                             (left, self._now(), self.user_id, str(item_id), *self._cxp)).rowcount == 1

    def delete_customer_delivery_item(self, item_id: str) -> str | None:
        with self._db.tx() as c:
            row = c.execute("SELECT secret_ref FROM customer_delivery_items WHERE user_id=? AND item_id=? "
                            "AND (? IS NULL OR connection_id=?)",
                            (self.user_id, str(item_id), *self._cxp)).fetchone()
            if row is None:
                return None
            c.execute("DELETE FROM customer_delivery_items WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                      (self.user_id, str(item_id), *self._cxp))
            return str(row["secret_ref"])

    def toggle_customer_delivery_item(self, item_id: str, enabled: bool) -> bool:
        with self._db.tx() as c:
            return c.execute("UPDATE customer_delivery_items SET enabled=?,updated_at=? "
                             "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                             (int(bool(enabled)), self._now(), self.user_id, str(item_id), *self._cxp)).rowcount == 1

    # --- задачи автоматизации ---
    def create_task(self, task_type: str, settings: dict | None = None, enabled: bool = True) -> Task:
        if not task_type or not isinstance(task_type, str):
            raise ValueError("Не указан тип задачи.")
        with self._db.tx() as c:
            cur = c.execute("INSERT INTO automation_tasks(user_id, task_type, settings, enabled) VALUES (?,?,?,?)",
                            (self.user_id, task_type, json.dumps(settings or {}, ensure_ascii=False), int(bool(enabled))))
            return _task(c.execute("SELECT * FROM automation_tasks WHERE user_id = ? AND id = ?",
                                   (self.user_id, cur.lastrowid)).fetchone())

    def get_task(self, task_id: int) -> Task | None:
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT * FROM automation_tasks WHERE user_id = ? AND id = ?",
                          (self.user_id, task_id)).fetchone()
            return _task(r) if r else None

    def list_tasks(self) -> list[Task]:
        with self._db.tx(write=False) as c:
            return [_task(r) for r in c.execute(
                "SELECT * FROM automation_tasks WHERE user_id = ? ORDER BY id", (self.user_id,))]

    def bind_legacy_task_to_active_connection(self, task_id: int) -> bool:
        """Закрепляет старую задачу без connection_id только за выбранным аккаунтом.

        Если на момент миграции у пользователя не было подключений, задача могла остаться
        без привязки. При первом запуске после подключения она должна быть назначена лишь
        активному аккаунту, а не выполняться всеми listener/scheduler экземплярами.
        """
        if self.connection_id is None:
            return False
        with self._db.tx() as c:
            selected = c.execute("SELECT settings_json FROM user_settings WHERE user_id=?",
                                 (self.user_id,)).fetchone()
            selected_id = json.loads(selected["settings_json"]).get("active_connection_id") if selected else None
            ids = [int(row["id"]) for row in c.execute(
                "SELECT id FROM playerok_connections WHERE user_id=? AND connection_status<>'disabled' ORDER BY id",
                (self.user_id,)).fetchall()]
            active_id = int(selected_id) if selected_id in ids else (ids[0] if ids else None)
            if active_id != self.connection_id:
                return False
            row = c.execute("SELECT settings FROM automation_tasks WHERE user_id=? AND id=?",
                            (self.user_id, int(task_id))).fetchone()
            if row is None:
                return False
            settings = json.loads(row["settings"] or "{}")
            saved_id = settings.get("connection_id")
            if saved_id is not None:
                try:
                    return int(saved_id) == self.connection_id
                except (TypeError, ValueError):
                    return False
            settings["connection_id"] = self.connection_id
            encoded = json.dumps(settings, ensure_ascii=False)
            if len(encoded.encode("utf-8")) > MAX_SETTINGS_BYTES:
                return False
            return c.execute("UPDATE automation_tasks SET settings=? WHERE user_id=? AND id=?",
                             (encoded, self.user_id, int(task_id))).rowcount == 1

    def update_task_settings(self, task_id: int, settings: dict) -> bool:
        if not isinstance(settings, dict):
            raise TypeError("Настройки задачи должны быть объектом.")
        encoded = json.dumps(settings, ensure_ascii=False)
        if len(encoded.encode("utf-8")) > MAX_SETTINGS_BYTES:
            raise ValueError("Настройки задачи слишком большие.")
        with self._db.tx() as c:
            return c.execute("UPDATE automation_tasks SET settings = ? WHERE user_id = ? AND id = ?",
                             (encoded, self.user_id, task_id)).rowcount == 1

    def set_task_enabled(self, task_id: int, enabled: bool) -> bool:
        with self._db.tx() as c:
            return c.execute("UPDATE automation_tasks SET enabled = ? WHERE user_id = ? AND id = ?",
                             (int(bool(enabled)), self.user_id, task_id)).rowcount == 1

    def delete_task(self, task_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute("DELETE FROM automation_tasks WHERE user_id = ? AND id = ?",
                             (self.user_id, task_id)).rowcount == 1

    # --- подключения Playerok ---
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
        self, connection_id: int, expected_ref: str, new_ref: str
    ) -> bool:
        """Атомарно обновляет ссылку на зашифрованную сессию только своего подключения."""
        if not expected_ref or not new_ref or expected_ref == new_ref:
            return False
        with self._db.tx() as c:
            return c.execute(
                "UPDATE playerok_connections SET encrypted_credentials_reference = ?, updated_at = ? "
                "WHERE user_id = ? AND id = ? AND encrypted_credentials_reference = ? "
                "AND connection_status <> 'disabled'",
                (new_ref, self._now(), self.user_id, int(connection_id), expected_ref),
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
                        "WHERE user_id=? AND NOT EXISTS (SELECT 1 FROM playerok_connections pc "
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
                            c.execute("UPDATE items_cache SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute("UPDATE excel_import_rows SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute("UPDATE relist_operations SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute("UPDATE recreate_operations SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute("UPDATE listing_drafts SET connection_id=? WHERE user_id=? AND connection_id=?", params)
                            c.execute("UPDATE item_metric_snapshots SET connection_id=? WHERE user_id=? AND connection_id=?", params)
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

    # --- перевыставление EXPIRED: учёт операций, чтобы не повторять без проверки результата ---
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

    # --- пересоздание карточек: резервная копия и состояние операции ---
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

    # --- очередь изменения цен ---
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

    # --- подключения поставщиков и безопасные снимки каталогов ---
    def get_plugin_connection(self, plugin_key: str) -> dict | None:
        return self._repo.get_plugin_connection(self.user_id, plugin_key)

    def list_plugin_connections(self) -> list[dict]:
        return self._repo.list_plugin_connections(self.user_id)

    def save_plugin_connection(self, plugin_key: str, secret_ref: str, config_json: str = "{}") -> dict:
        return self._repo.save_plugin_connection(self.user_id, plugin_key, secret_ref, config_json)

    def delete_plugin_connection(self, plugin_key: str) -> dict | None:
        return self._repo.delete_plugin_connection(self.user_id, plugin_key)

    def get_provider_catalog_cache(self, provider_key: str) -> dict | None:
        provider_key = str(provider_key).strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{2,40}", provider_key):
            raise ValueError("Некорректный ключ поставщика.")
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT payload_json,sync_status,last_attempt_at,last_success_at,last_error_code "
                "FROM provider_catalog_cache WHERE user_id=? AND provider_key=?",
                (self.user_id, provider_key),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return {
            "payload": payload,
            "sync_status": row["sync_status"],
            "last_attempt_at": row["last_attempt_at"],
            "last_success_at": row["last_success_at"],
            "last_error_code": row["last_error_code"],
        }

    def save_provider_catalog_cache(self, provider_key: str, payload: dict) -> dict:
        provider_key = str(provider_key).strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{2,40}", provider_key) or not isinstance(payload, dict):
            raise ValueError("Некорректный снимок каталога.")
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 20 * 1024 * 1024:
            raise ValueError("Каталог поставщика превышает допустимый размер.")
        now = self._now()
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO provider_catalog_cache(user_id,provider_key,payload_json,sync_status,last_attempt_at,"
                "last_success_at,last_error_code,updated_at) VALUES(?,?,?,'ok',?,?,NULL,?) "
                "ON CONFLICT(user_id,provider_key) DO UPDATE SET payload_json=excluded.payload_json,"
                "sync_status='ok',last_attempt_at=excluded.last_attempt_at,last_success_at=excluded.last_success_at,"
                "last_error_code=NULL,updated_at=excluded.updated_at",
                (self.user_id, provider_key, encoded, now, now, now),
            )
        return self.get_provider_catalog_cache(provider_key) or {}

    def mark_provider_catalog_sync_error(self, provider_key: str, error_code: str) -> dict:
        provider_key = str(provider_key).strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{2,40}", provider_key):
            raise ValueError("Некорректный ключ поставщика.")
        safe_code = re.sub(r"[^A-Za-z0-9_.-]", "_", str(error_code or "upstream_error"))[:80] or "upstream_error"
        now = self._now()
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO provider_catalog_cache(user_id,provider_key,payload_json,sync_status,last_attempt_at,"
                "last_success_at,last_error_code,updated_at) VALUES(?,?, '{}','error',?,NULL,?,?) "
                "ON CONFLICT(user_id,provider_key) DO UPDATE SET sync_status='error',"
                "last_attempt_at=excluded.last_attempt_at,last_error_code=excluded.last_error_code,"
                "updated_at=excluded.updated_at",
                (self.user_id, provider_key, now, safe_code, now),
            )
        return self.get_provider_catalog_cache(provider_key) or {}

    # --- подписка и журнал пользователя ---
    def current_subscription(self) -> Subscription | None:
        return self._repo.current_subscription(self.user_id)

    def list_subscriptions(self) -> list[Subscription]:
        return self._repo.list_subscriptions(self.user_id)

    def log(self, operation: str, result: str, details: str = "") -> None:
        self._repo.log(self.user_id, operation, result, details)

    def submit_feedback(self, kind: str, message: str) -> int:
        """Сохраняет обращение строго в рамках UserScope текущего пользователя."""
        kind = str(kind or "").strip().lower()
        message = str(message or "").strip()
        if kind not in {"complaint", "suggestion", "other"}:
            raise ValueError("Некорректный тип обращения.")
        if not message or len(message) > 2000:
            raise ValueError("Текст обращения должен содержать от 1 до 2000 символов.")
        with self._db.tx() as c:
            cur = c.execute(
                "INSERT INTO feedback_messages(user_id, kind, message, created_at) VALUES (?,?,?,?)",
                (self.user_id, kind, message, self._now()),
            )
            return int(cur.lastrowid)

    def operations_health_counts(self, since: str) -> dict[str, int]:
        """Агрегаты для панели состояния; секреты, ID сделок и тексты ошибок не возвращаются."""
        params = (self.user_id, *self._cxp)
        with self._db.tx(write=False) as c:
            return {
                "relist_attention": int(c.execute(
                    "SELECT COUNT(*) AS n FROM relist_operations WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status IN ('started','unknown')", params
                ).fetchone()["n"]),
                "recreate_attention": int(c.execute(
                    "SELECT COUNT(*) AS n FROM recreate_operations WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) "
                    "AND status IN ('started','unknown','created','published','approved')", params
                ).fetchone()["n"]),
                "price_pending": int(c.execute(
                    "SELECT COUNT(*) AS n FROM price_changes WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status IN ('queued','applying')", params
                ).fetchone()["n"]),
                "price_failed": int(c.execute(
                    "SELECT COUNT(*) AS n FROM price_changes WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status='failed' AND updated_at>=?",
                    (*params, since),
                ).fetchone()["n"]),
                "delivery_attention": int(c.execute(
                    "SELECT COUNT(*) AS n FROM customer_deliveries WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status IN ('failed','unknown','abandoned')", params
                ).fetchone()["n"]),
                "listing_attention": int(c.execute(
                    "SELECT COUNT(*) AS n FROM listing_drafts WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND (status='unknown' OR publish_state='unknown')", params
                ).fetchone()["n"]),
                "competitor_watches": int(c.execute(
                    "SELECT COUNT(*) AS n FROM competitor_price_watches WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND enabled=1", params
                ).fetchone()["n"]),
                # Журнал не разбит по аккаунтам; считаем только количество и не выдаём details.
                "failures_24h": int(c.execute(
                    "SELECT COUNT(*) AS n FROM operation_logs WHERE user_id=? AND result='fail' AND created_at>=?",
                    (self.user_id, since),
                ).fetchone()["n"]),
            }

    def sync_seller_radar_incidents(self, candidates: list[dict]) -> list[dict]:
        """Обновляет активные инциденты текущего UserScope; повторный скан не создаёт дубли."""
        now = self._now()
        connection_key = self.connection_id or 0
        clean: dict[str, dict] = {}
        allowed_severity = {"critical", "high", "medium", "info"}
        for item in candidates:
            key = str(item.get("incident_key") or "").strip()[:80]
            if not key:
                continue
            severity = str(item.get("severity") or "info")
            if severity not in allowed_severity:
                severity = "info"
            clean[key] = {
                "severity": severity,
                "title": str(item.get("title") or "Проблема")[:120],
                "description": str(item.get("description") or "")[:300],
                "item_count": max(0, int(item.get("item_count") or 0)),
            }
        with self._db.tx() as c:
            c.execute(
                "UPDATE seller_radar_incidents SET status='resolved', resolved_at=? "
                "WHERE user_id=? AND connection_key=? AND status='active'",
                (now, self.user_id, connection_key),
            )
            for key, item in clean.items():
                c.execute(
                    "INSERT INTO seller_radar_incidents "
                    "(user_id,connection_key,incident_key,severity,title,description,item_count,status,first_seen_at,last_seen_at) "
                    "VALUES (?,?,?,?,?,?,?,'active',?,?) "
                    "ON CONFLICT(user_id,connection_key,incident_key) DO UPDATE SET "
                    "severity=excluded.severity,title=excluded.title,description=excluded.description, "
                    "item_count=excluded.item_count,notified_at=CASE WHEN seller_radar_incidents.status='resolved' "
                    "THEN NULL ELSE seller_radar_incidents.notified_at END,"
                "status='active',last_seen_at=excluded.last_seen_at,resolved_at=NULL",
                    (self.user_id, connection_key, key, item["severity"], item["title"],
                     item["description"], item["item_count"], now, now),
                )
            rows = c.execute(
                "SELECT incident_key,severity,title,description,item_count,status,first_seen_at,last_seen_at,resolved_at "
                "FROM seller_radar_incidents WHERE user_id=? AND connection_key=? "
                "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
                "WHEN 'medium' THEN 2 ELSE 3 END, last_seen_at DESC LIMIT 30",
                (self.user_id, connection_key),
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_seller_radar_notifications(self, limit: int = 20) -> list[dict]:
        """Активные инциденты, о которых ещё не удалось уведомить пользователя."""
        bounded = min(50, max(1, int(limit)))
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT incident_key,severity,title,item_count FROM seller_radar_incidents "
                "WHERE user_id=? AND connection_key=? AND status='active' AND notified_at IS NULL "
                "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
                "WHEN 'medium' THEN 2 ELSE 3 END, first_seen_at LIMIT ?",
                (self.user_id, self.connection_id or 0, bounded),
            )]

    def mark_seller_radar_notified(self, incident_keys: list[str]) -> int:
        """Отмечает доставленные уведомления; вызывается только после успешной отправки Telegram."""
        keys = list(dict.fromkeys(str(key)[:80] for key in incident_keys if key))[:50]
        if not keys:
            return 0
        with self._db.tx() as c:
            changed = 0
            for key in keys:
                cur = c.execute(
                    "UPDATE seller_radar_incidents SET notified_at=? WHERE user_id=? AND connection_key=? "
                    "AND status='active' AND notified_at IS NULL AND incident_key=?",
                    (self._now(), self.user_id, self.connection_id or 0, key),
                )
                changed += int(cur.rowcount)
            return changed

    def failed_price_changes_since(self, since: str) -> int:
        with self._db.tx(write=False) as c:
            return c.execute("SELECT COUNT(*) AS n FROM price_changes WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                             "AND status='failed' AND updated_at>=?",
                             (self.user_id, *self._cxp, since)).fetchone()["n"]

    def customer_deliveries_needing_attention(self) -> list[dict]:
        """Выдачи клиентам, застрявшие в failed/unknown/abandoned (содержимое не возвращается)."""
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT playerok_deal_id, item_id, status, updated_at FROM customer_deliveries WHERE user_id = ? "
                "AND (? IS NULL OR connection_id = ?) AND status IN ('failed','unknown','abandoned') "
                "ORDER BY updated_at DESC LIMIT 20", (self.user_id, *self._cxp))]

    def operation_failure_breakdown(self, since: str, limit: int = 8) -> list[dict]:
        """Безопасная группировка неуспешных записей по типу операции, без details."""
        bounded = max(1, min(int(limit), 20))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT operation,COUNT(*) AS count FROM operation_logs "
                "WHERE user_id=? AND result='fail' AND created_at>=? "
                "GROUP BY operation ORDER BY count DESC,operation ASC LIMIT ?",
                (self.user_id, since, bounded),
            ).fetchall()
        return [{"operation": str(row["operation"] or "operation")[:64],
                 "count": int(row["count"] or 0)} for row in rows]

    def recent_operation_summaries(self, limit: int = 15) -> list[dict]:
        """Последние события без чтения details: в них могут находиться ID и внутренние данные."""
        bounded = min(30, max(1, int(limit)))
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT operation, result, created_at FROM operation_logs "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?", (self.user_id, bounded))]

    def list_logs(self, limit: int = 100) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT operation, result, details, created_at FROM operation_logs "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?", (self.user_id, limit))]

    # --- создание и автосохранение карточек ---
    def listing_draft_create(self, connection_id: int, source_item_id: str, secret_ref: str) -> int:
        now = self._now()
        with self._db.tx() as c:
            cur = c.execute(
                "INSERT INTO listing_drafts(user_id,connection_id,source_item_id,secret_ref,status,created_at,updated_at) "
                "VALUES (?,?,?,?,'draft',?,?)",
                (self.user_id, int(connection_id), str(source_item_id or "")[:128], str(secret_ref), now, now),
            )
            return int(cur.lastrowid)

    def listing_draft_get(self, draft_id: int) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT id,connection_id,source_item_id,secret_ref,fingerprint,status,playerok_item_id,safe_error,"
                "publish_state,published_at,created_at,updated_at "
                "FROM listing_drafts WHERE user_id=? AND id=? AND (? IS NULL OR connection_id=?)",
                (self.user_id, int(draft_id), *self._cxp),
            ).fetchone()
            return dict(row) if row else None

    def listing_draft_latest(self, statuses: tuple[str, ...] = ("draft",)) -> dict | None:
        safe = tuple(s for s in statuses if s in {"draft", "creating", "created", "unknown", "cancelled"})
        if not safe:
            return None
        padded = (*safe, *([""] * (5 - len(safe))))
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT id,connection_id,source_item_id,secret_ref,fingerprint,status,playerok_item_id,safe_error,"
                "publish_state,published_at,created_at,updated_at "
                "FROM listing_drafts WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND status IN (?,?,?,?,?) ORDER BY updated_at DESC LIMIT 1",
                (self.user_id, *self._cxp, *padded),
            ).fetchone()
            return dict(row) if row else None

    def listing_draft_update(self, draft_id: int, *, source_item_id: str | None = None,
                             secret_ref: str | None = None, fingerprint: str | None = None,
                             status: str | None = None, playerok_item_id: str | None = None,
                             safe_error: str | None = None, publish_state: str | None = None,
                             published_at: str | None = None, expected_status: str | None = None) -> bool:
        allowed = {"draft", "creating", "created", "unknown", "cancelled"}
        if status is not None and status not in allowed:
            raise ValueError("Некорректный статус черновика.")
        with self._db.tx() as c:
            return c.execute(
                "UPDATE listing_drafts SET source_item_id=COALESCE(?,source_item_id), "
                "secret_ref=COALESCE(?,secret_ref), fingerprint=COALESCE(?,fingerprint), "
                "status=COALESCE(?,status), playerok_item_id=COALESCE(?,playerok_item_id), "
                "safe_error=COALESCE(?,safe_error), publish_state=COALESCE(?,publish_state), "
                "published_at=COALESCE(?,published_at), updated_at=? "
                "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?) AND (? IS NULL OR status=?)",
                (source_item_id, secret_ref, fingerprint, status, playerok_item_id,
                 str(safe_error)[:500] if safe_error is not None else None, publish_state,
                 published_at, self._now(), int(draft_id), self.user_id, *self._cxp,
                 expected_status, expected_status),
            ).rowcount == 1

    def listing_draft_cancel(self, draft_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute(
                "UPDATE listing_drafts SET status='cancelled',updated_at=? WHERE user_id=? AND id=? "
                "AND (? IS NULL OR connection_id=?) AND status='draft'",
                (self._now(), self.user_id, int(draft_id), *self._cxp),
            ).rowcount == 1

    def listing_recent_duplicate(self, fingerprint: str, since: str, exclude_id: int) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT id,status,playerok_item_id,updated_at FROM listing_drafts "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) AND fingerprint=? AND id<>? AND updated_at>=? "
                "AND status IN ('creating','created','unknown') ORDER BY updated_at DESC LIMIT 1",
                (self.user_id, *self._cxp, str(fingerprint), int(exclude_id), str(since)),
            ).fetchone()
            return dict(row) if row else None

    # --- мониторинг публичных цен ---
    def competitor_watch_add(self, item_id: str, label: str, price: float, threshold_percent: float = 5.0) -> int | None:
        now = self._now()
        try:
            with self._db.tx() as c:
                cur = c.execute(
                    "INSERT INTO competitor_price_watches(user_id,connection_id,item_id,label,threshold_percent,baseline_price,last_price,last_alert_price,last_checked_at,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (self.user_id, self.connection_id, str(item_id), str(label or "")[:140], float(threshold_percent), float(price),
                     float(price), float(price), now, now, now),
                )
                watch_id = int(cur.lastrowid)
                c.execute(
                    "INSERT INTO competitor_price_history(watch_id,user_id,connection_id,price,recorded_at) "
                    "VALUES (?,?,?,?,?)",
                    (watch_id, self.user_id, self.connection_id, float(price), now),
                )
                return watch_id
        except sqlite3.IntegrityError:
            return None

    def competitor_price_snapshot(self, watch_id: int, price: float, recorded_at: str | None = None) -> bool:
        """Сохраняет только изменение цены; ограничивает историю последними 120 точками."""
        value = float(price)
        if value <= 0:
            return False
        at = str(recorded_at or self._now())
        with self._db.tx() as c:
            watch = c.execute(
                "SELECT id FROM competitor_price_watches WHERE id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            if watch is None:
                return False
            last = c.execute(
                "SELECT price FROM competitor_price_history WHERE watch_id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?) ORDER BY id DESC LIMIT 1",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            if last is not None and float(last["price"]) == value:
                return False
            c.execute(
                "INSERT INTO competitor_price_history(watch_id,user_id,connection_id,price,recorded_at) "
                "VALUES (?,?,?,?,?)",
                (int(watch_id), self.user_id, self.connection_id, value, at),
            )
            c.execute(
                "DELETE FROM competitor_price_history WHERE watch_id=? AND user_id=? AND id NOT IN "
                "(SELECT id FROM competitor_price_history WHERE watch_id=? AND user_id=? ORDER BY id DESC LIMIT 120)",
                (int(watch_id), self.user_id, int(watch_id), self.user_id),
            )
            return True

    def competitor_watch_history(self, watch_id: int, limit: int = 30) -> dict | None:
        """Возвращает историю только для наблюдения текущего пользователя/подключения."""
        with self._db.tx(write=False) as c:
            watch = c.execute(
                "SELECT id,item_id,label,baseline_price,last_price FROM competitor_price_watches "
                "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            if watch is None:
                return None
            rows = [dict(r) for r in c.execute(
                "SELECT price,recorded_at FROM competitor_price_history WHERE watch_id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?) ORDER BY id DESC LIMIT ?",
                (int(watch_id), self.user_id, *self._cxp, max(1, min(int(limit), 120))),
            )]
            return {"watch": dict(watch), "points": list(reversed(rows))}

    def competitor_watches(self, limit: int = 50) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT id,item_id,label,threshold_percent,baseline_price,last_price,last_alert_price,last_auto_price,last_checked_at,enabled "
                "FROM competitor_price_watches WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "ORDER BY enabled DESC,updated_at DESC LIMIT ?",
                (self.user_id, *self._cxp, int(limit)),
            )]

    def competitor_watch_update(self, watch_id: int, *, price: float | None = None,
                                checked_at: str | None = None, alert_price: float | None = None,
                                auto_price: float | None = None, enabled: bool | None = None) -> bool:
        with self._db.tx() as c:
            return c.execute(
                "UPDATE competitor_price_watches SET last_price=COALESCE(?,last_price), "
                "last_checked_at=COALESCE(?,last_checked_at), "
                "last_alert_price=COALESCE(?,last_alert_price), enabled=COALESCE(?,enabled), updated_at=? "
                ",last_auto_price=COALESCE(?,last_auto_price) "
                "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (float(price) if price is not None else None, str(checked_at) if checked_at is not None else None,
                 float(alert_price) if alert_price is not None else None,
                 (1 if enabled else 0) if enabled is not None else None, self._now(),
                 float(auto_price) if auto_price is not None else None,
                 int(watch_id), self.user_id, *self._cxp),
            ).rowcount == 1

    def competitor_watch_remove(self, watch_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute("DELETE FROM competitor_price_watches WHERE id=? AND user_id=? "
                             "AND (? IS NULL OR connection_id=?)",
                             (int(watch_id), self.user_id, *self._cxp)).rowcount == 1

    def competitor_price_rules(self) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT r.id,r.watch_id,r.own_item_id,r.strategy,r.adjustment,r.min_price,r.target_profit, "
                "r.auto_apply,r.max_drop_percent,r.max_daily_drop_percent,r.cooldown_minutes, "
                "r.updated_at FROM competitor_price_rules r JOIN competitor_price_watches w ON w.id=r.watch_id "
                "WHERE r.user_id=? AND (? IS NULL OR r.connection_id=?) AND w.user_id=? "
                "AND (? IS NULL OR w.connection_id=?) ORDER BY r.updated_at DESC LIMIT 100",
                (self.user_id, *self._cxp, self.user_id, *self._cxp),
            )]

    def competitor_price_rule_get(self, watch_id: int) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT id,watch_id,own_item_id,strategy,adjustment,min_price,target_profit,"
                "auto_apply,max_drop_percent,max_daily_drop_percent,cooldown_minutes,updated_at "
                "FROM competitor_price_rules WHERE watch_id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            return dict(row) if row else None

    def competitor_price_rule_save(self, watch_id: int, own_item_id: str, strategy: str,
                                   adjustment: int, min_price: int, target_profit: int | None,
                                   auto_apply: bool = False, max_drop_percent: int = 10,
                                   max_daily_drop_percent: int = 10, cooldown_minutes: int = 60) -> bool:
        if strategy not in {"undercut", "match"}:
            raise ValueError("Недопустимая стратегия цены.")
        if not 0 <= int(adjustment) <= 100000 or int(min_price) < 1:
            raise ValueError("Некорректные параметры цены.")
        if target_profit is not None and int(target_profit) < 0:
            raise ValueError("Целевая прибыль не может быть отрицательной.")
        if (not isinstance(auto_apply, bool)
                or any(isinstance(value, bool) or not isinstance(value, int) for value in
                       (max_drop_percent, max_daily_drop_percent, cooldown_minutes))
                or not 1 <= max_drop_percent <= 25
                or not 1 <= max_daily_drop_percent <= 25
                or not 15 <= cooldown_minutes <= 1440):
            raise ValueError("Некорректные параметры авторепрайсинга.")
        now = self._now()
        with self._db.tx() as c:
            watch = c.execute(
                "SELECT id FROM competitor_price_watches WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            if watch is None:
                return False
            c.execute(
                "INSERT INTO competitor_price_rules(user_id,connection_id,watch_id,own_item_id,strategy,adjustment,min_price,target_profit,auto_apply,max_drop_percent,max_daily_drop_percent,cooldown_minutes,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(watch_id) DO UPDATE SET "
                "own_item_id=excluded.own_item_id,strategy=excluded.strategy,adjustment=excluded.adjustment, "
                "min_price=excluded.min_price,target_profit=excluded.target_profit,"
                "auto_apply=excluded.auto_apply,max_drop_percent=excluded.max_drop_percent,"
                "max_daily_drop_percent=excluded.max_daily_drop_percent,cooldown_minutes=excluded.cooldown_minutes,"
                "updated_at=excluded.updated_at "
                "WHERE competitor_price_rules.user_id=excluded.user_id "
                "AND COALESCE(competitor_price_rules.connection_id,0)=COALESCE(excluded.connection_id,0)",
                (self.user_id, self.connection_id, int(watch_id), str(own_item_id)[:128], strategy,
                 int(adjustment), int(min_price), int(target_profit) if target_profit is not None else None,
                 int(auto_apply), int(max_drop_percent), int(max_daily_drop_percent), int(cooldown_minutes), now, now),
            )
            saved = c.execute(
                "SELECT 1 FROM competitor_price_rules WHERE watch_id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            return saved is not None

    def competitor_auto_reprice_history(self, item_id: str, since: str) -> list[dict]:
        """Applied auto-reprice rows only; used for rolling 24h budget and cooldown guards."""
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT old_price,new_price,created_at,updated_at FROM price_changes "
                "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?) "
                "AND reason='competitor_auto_reprice' AND status='applied' AND updated_at>=? "
                "ORDER BY updated_at ASC,id ASC LIMIT 100",
                (self.user_id, str(item_id)[:128], *self._cxp, str(since)),
            )]

    def competitor_price_rule_remove(self, watch_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute(
                "DELETE FROM competitor_price_rules WHERE watch_id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).rowcount == 1

    # --- контрольные точки аналитики карточек ---
    def save_item_metric_snapshots(self, items: list[dict]) -> int:
        now = self._now()
        values = []
        for item in items:
            item_id = str(item.get("id") or "")[:128]
            if not item_id:
                continue
            raw_price = item.get("price")
            try:
                price = float(raw_price) if raw_price is not None and not isinstance(raw_price, bool) else None
                if price is not None and (price != price or price in (float("inf"), float("-inf"))):
                    price = None
            except (TypeError, ValueError, OverflowError):
                price = None
            values.append((self.user_id, self.connection_id, item_id, str(item.get("name") or "")[:140],
                           price, str(item.get("status") or "")[:40],
                           _safe_metric_counter(item.get("views_counter")),
                           _safe_metric_counter(item.get("deals_counter")), now))
        if not values:
            return 0
        with self._db.tx() as c:
            c.executemany(
                "INSERT INTO item_metric_snapshots(user_id,connection_id,item_id,name,price,status,views,deals,collected_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                values,
            )
        return len(values)

    def item_metric_history(self, limit: int = 500) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT item_id,views,deals,collected_at FROM item_metric_snapshots "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) ORDER BY collected_at DESC LIMIT ?",
                (self.user_id, *self._cxp, int(limit))) ]

    def latest_item_metric_snapshot(self) -> dict:
        """Возвращает только последнюю полную партию снимков с общей меткой времени."""
        with self._db.tx(write=False) as c:
            latest = c.execute(
                "SELECT MAX(collected_at) AS collected_at FROM item_metric_snapshots "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?)",
                (self.user_id, *self._cxp),
            ).fetchone()
            collected_at = str(latest["collected_at"] or "") if latest else ""
            if not collected_at:
                return {"collected_at": None, "items": []}
            rows = c.execute(
                "SELECT item_id AS id,views AS views_counter,deals AS deals_counter "
                "FROM item_metric_snapshots WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND collected_at=? ORDER BY item_id",
                (self.user_id, *self._cxp, collected_at),
            ).fetchall()
        return {"collected_at": collected_at, "items": [dict(row) for row in rows]}

    def item_success_counts(self) -> dict[str, int]:
        """Количество локально синхронизированных подтверждённых продаж по карточкам."""
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id,COUNT(*) AS sales_count FROM deals "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND category='success' AND item_id IS NOT NULL AND item_id<>'' "
                "GROUP BY item_id",
                (self.user_id, *self._cxp),
            ).fetchall()
        return {str(row["item_id"]): int(row["sales_count"] or 0) for row in rows}

    def item_metric_summary(self) -> dict[str, int | None]:
        """Последние известные метрики каждой карточки текущего аккаунта."""
        with self._db.tx(write=False) as c:
            row = c.execute(
                "WITH ranked AS ("
                " SELECT item_id,views,deals,status,"
                " ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY collected_at DESC,id DESC) AS rn"
                " FROM item_metric_snapshots WHERE user_id=? AND (? IS NULL OR connection_id=?)"
                ") SELECT COUNT(*) AS items_count,"
                " SUM(views IS NOT NULL) AS views_known_count,"
                " SUM(deals IS NOT NULL) AS deals_known_count,"
                " SUM(views) AS views_sum,SUM(deals) AS deals_sum,"
                " SUM(CASE WHEN views>=30 AND deals=0 THEN 1 ELSE 0 END) AS high_views_no_deals_count,"
                " SUM(CASE WHEN UPPER(status)='EXPIRED' THEN 1 ELSE 0 END) AS expired_count"
                " FROM ranked WHERE rn=1",
                (self.user_id, *self._cxp),
            ).fetchone()
        return {
            "items_count": int(row["items_count"] or 0),
            "views_known_count": int(row["views_known_count"] or 0),
            "deals_known_count": int(row["deals_known_count"] or 0),
            "views_sum": int(row["views_sum"]) if row["views_sum"] is not None else None,
            "deals_sum": int(row["deals_sum"]) if row["deals_sum"] is not None else None,
            "high_views_no_deals_count": int(row["high_views_no_deals_count"] or 0),
            "expired_count": int(row["expired_count"] or 0),
        }

    # --- безопасное восстановление операций ---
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
