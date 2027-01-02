"""Общие константы, исключения и хелперы слоя данных.

Вынесено из `database/repository.py` (P1-03) без изменения поведения: раньше эти имена
импортировались из `database.repository`, реэкспорт сохранён.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from ..models import Connection, Deal, License, Plan, Subscription, Task, User


MAX_SETTINGS_BYTES = 64 * 1024
# Настройки, которые у каждого аккаунта Playerok свои (хранятся в settings["accounts"][<connection_id>]).
ACCOUNT_KEYS = ("balance", "sales_sync", "sales_sync_cursor", "sales_sync_scanned", "buyer_crm_sync_at", "stock_auto_pause",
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
class DealCostScopeChanged(Exception): ...  # stale actor/store/deal during local manual costing
class DeliveryBindingChanged(Exception): ...  # исходные права или подключение больше не подтверждены
class DeliveryTemplateChanged(Exception): ...  # шаблон выключен, удалён или изменён до резервирования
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
                bool(r["paid_at_verified"]) and r["paid_at_source"] == "explicit_paid_at"
                if {"paid_at_verified", "paid_at_source"} <= set(r.keys()) else False,
                r["paid_at_source"] if "paid_at_source" in r.keys() else None)


def _task(r: sqlite3.Row) -> Task:
    return Task(r["id"], r["user_id"], r["task_type"], json.loads(r["settings"]), bool(r["enabled"]))
