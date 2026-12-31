"""Типы данных. Неизменяемые, без доступа к БД."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Plan(str, Enum):
    START = "START"
    PRO = "PRO"
    ULTRA = "ULTRA"

    @property
    def rank(self) -> int:
        return {"START": 1, "PRO": 2, "ULTRA": 3}[self.value]


@dataclass(frozen=True)
class User:
    id: int
    telegram_id: int
    created_at: str
    status: str


@dataclass(frozen=True)
class License:
    id: int
    code_hint: str
    plan: Plan
    duration_days: int
    status: str
    created_at: str
    activated_by: int | None
    activated_at: str | None


@dataclass(frozen=True)
class Subscription:
    id: int
    user_id: int
    license_id: int | None
    plan: Plan
    starts_at: str
    expires_at: str
    status: str
    enabled_features: tuple[str, ...] = ()


DEFAULT_FEATURES_BY_PLAN: dict[Plan, tuple[str, ...]] = {
    Plan.START: ("items_list", "relist_expired", "sales_stats", "new_sales", "new_messages", "operations_health"),
    Plan.PRO: ("items_list", "relist_expired", "sales_stats", "new_sales", "new_messages",
               "autoreply", "excel_export", "excel_import_listing", "edit_items", "reconcile", "profit",
               "auto_confirm", "operations_health"),
    Plan.ULTRA: ("items_list", "relist_expired", "sales_stats", "new_sales", "new_messages", "autoreply",
                 "excel_export", "excel_import_listing", "edit_items", "reconcile", "profit", "auto_confirm",
                 "bulk_manage", "automation_repeat", "auto_delivery", "recreate_items", "competitor_prices",
                 "operations_health", "plugins"),
}


@dataclass(frozen=True)
class Connection:
    id: int
    user_id: int
    credentials_ref: str | None
    playerok_account_id: str | None
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Deal:
    id: int
    user_id: int
    playerok_deal_id: str
    item_id: str | None
    item_name: str
    status: str
    category: str
    price: float | None
    paid_at: str | None
    success_at: str | None
    refund_at: str | None
    cancel_at: str | None
    buyer_id: str | None = None
    paid_at_verified: bool = False
    paid_at_source: str | None = None


@dataclass(frozen=True)
class Task:
    id: int
    user_id: int
    task_type: str
    settings: dict
    enabled: bool


@dataclass(frozen=True)
class OperationAttempt:
    id: int
    operation_type: str
    operation_key: str
    attempt_no: int
    status: str
    error_code: str
    started_at: str
    finished_at: str | None = None
