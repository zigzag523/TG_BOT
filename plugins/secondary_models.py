"""Offline value types compatible with the order port's common fields."""
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True)
class Item:
    provider: str
    source_id: str
    unit_price: str
    currency: str
    required: tuple[str, ...]
    kind: str
    selection: dict[str, str | int]


@dataclass(frozen=True)
class Order:
    provider: str
    source_id: str
    operation_id: str
    unit_cap: str
    currency: str
    fields: dict[str, str] = field(repr=False)
    quantity: int = 1


@dataclass(frozen=True)
class Quote:
    provider: str
    source_id: str
    client_ref: str
    total: Decimal
    currency: str
    request: str = field(repr=False)
    token: str = field(default="", repr=False)
    expires_at: datetime | None = None
    cancellation_policy: str = ""
    auto_allowed: bool = field(default=False, init=False)
    funds_reserved: bool = field(default=False, init=False)
    supplier_cap_proven: bool = field(default=False, init=False)


@dataclass(frozen=True)
class Result:
    state: str
    reference: str = ""
    partial: bool = False
    supplier_reference: str = ""
    wallet_debited: bool | None = None
