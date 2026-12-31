"""Operator-supplied TEST quotes. No credentials, recipient data or network clients."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from typing import Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from database.procurement_sandbox import SupplierReceipts


@dataclass(frozen=True)
class Product:
    game: str
    kind: str
    amount: int
    unit: str
    region: str
    platform: str
    fulfillment: str
    variant: str
    terms: str


@dataclass(frozen=True)
class Offer:
    provider: str
    sku: str
    product: Product
    base: int
    fee: int
    markup: int
    currency: str
    available: bool
    confirmed: bool
    orderable: bool
    observed_at: int
    expires_at: int
    version: str

    @property
    def total(self) -> int:
        return self.base + self.fee + self.markup


@dataclass(frozen=True)
class Result:
    state: str


class SupplierPort(Protocol):
    async def quote(self, sku: str) -> Offer | None: ...
    async def submit(self, attempt_id: str, offer: Offer) -> Result: ...
    async def status(self, attempt_id: str) -> Result: ...


class MockSupplier:
    """One shared, in-process test account. A missing attempt is always UNKNOWN."""

    def __init__(self, offers: dict[str, Offer], outcome: str = "SUCCESS", *, defer_confirmation=False):
        self.defer_confirmation = defer_confirmation
        self.offers = dict(offers)
        self.outcome = outcome
        self.orders: dict[str, Result] = {}
        self.receipts: SupplierReceipts | None = None

    async def quote(self, sku: str) -> Offer | None:
        return self.offers.get(sku)

    async def submit(self, attempt_id: str, offer: Offer) -> Result:
        # Exact quote including version and all costs, never an uncapped market order.
        if attempt_id not in self.orders:
            state = self.outcome if self.offers.get(offer.sku) == offer else "DECLINED"
            if state not in ("SUCCESS", "DECLINED", "REFUNDED"):
                state = "UNKNOWN"
            if self.receipts is not None:
                state = await asyncio.to_thread(self.receipts.remember, attempt_id, state)
            self.orders[attempt_id] = Result(state)
        # Deterministic sandbox simulation: a response was lost after acceptance.
        if self.defer_confirmation and self.orders[attempt_id].state == "SUCCESS":
            return Result("UNKNOWN")
        return self.orders[attempt_id]

    async def status(self, attempt_id: str) -> Result:
        if attempt_id not in self.orders and self.receipts is not None:
            return Result(await asyncio.to_thread(self.receipts.lookup, attempt_id))
        return self.orders.get(attempt_id, Result("UNKNOWN"))


def identifier(value: object) -> bool:
    return (type(value) is str and 0 < len(value) <= 128 and value.isprintable()
            and value.strip() == value and value.casefold() not in
            {"unknown", "n/a", "none", "null", "?", "*", "-", "неизвестно"})


def money(value: object, minimum: int = 1) -> bool:
    return type(value) is int and minimum <= value <= 10**12


@dataclass(frozen=True)
class Rule:
    product: Product
    routes: tuple[tuple[str, str], ...]  # operator account -> exact supplier SKU
    max_minor: int
    daily_minor: int
    daily_count: int
    net_bps: int = 8000
    source: str = "SHARED"
    fallback: str = "STOP"

    def validate(self) -> None:
        if (self.source != "SHARED" or self.fallback not in ("STOP", "NEXT")
                or type(self.product) is not Product or not money(self.product.amount)
                or not all(identifier(v) for k, v in asdict(self.product).items() if k != "amount")
                or type(self.routes) is not tuple or not 1 <= len(self.routes) <= 32
                or not all(type(r) is tuple and len(r) == 2 and all(map(identifier, r)) for r in self.routes)
                or len(set(self.routes)) != len(self.routes)
                or not money(self.max_minor) or not money(self.daily_minor)
                or not money(self.daily_count) or self.daily_count > 10000
                or not money(self.net_bps) or self.net_bps > 10000):
            raise ValueError("invalid_sandbox_rule")

    @classmethod
    def decode(cls, raw: dict) -> Rule:
        rule = cls(**{**raw, "product": Product(**raw["product"]),
                      "routes": tuple(tuple(r) for r in raw["routes"])})
        rule.validate()
        return rule


def eligible(rule: Rule, route: tuple[str, str], offer: Offer | None, now: int) -> bool:
    return (type(offer) is Offer and (offer.provider, offer.sku) == route and route in rule.routes
            and type(offer.product) is Product and money(offer.product.amount)
            and offer.product == rule.product and offer.currency == "RUB"
            and offer.available is True and offer.confirmed is True and offer.orderable is True
            and money(offer.base) and money(offer.fee, 0) and money(offer.markup, 0)
            and money(offer.total) and identifier(offer.version)
            and type(offer.observed_at) is int and type(offer.expires_at) is int
            and 0 <= now - offer.observed_at <= 60 and now < offer.expires_at)
