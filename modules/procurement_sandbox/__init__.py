"""Offline paid-deal decision and fulfillment. All money is synthetic RUB minor units."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from decimal import Decimal, DecimalException
import json
from uuid import uuid4

from core.deal_safety import explicit_payment_time
from database.repositories.procurement_sandbox import SandboxStore
from .contracts import Offer, Result, Rule, SupplierPort, eligible, identifier, money

REVERSALS = frozenset({"ROLLED_BACK", "REFUNDED", "REFUND", "FAILED", "CANCELLED", "CANCELED"})


@dataclass(frozen=True)
class Sale:
    deal: str
    item: str
    chat: str
    paid_at: int
    net: int


def payment(store: SandboxStore, deal: str) -> Sale | None:
    """Read current mock source under the order lock, never use callback prices or titles."""
    row = store.deal(deal)
    if (not row or row["status"] != "PAID" or not identifier(row["owned"])
            or row["currency"] != "RUB" or not money(row["fee_minor"], 0)):
        return None
    paid = explicit_payment_time(dict(row))
    if not paid or paid.timestamp() > store.now:
        return None
    try:
        gross = Decimal(str(row["price"])) * 100
        if not gross.is_finite() or not 0 < gross <= 10**12 or gross != gross.to_integral_value():
            return None
    except (DecimalException, ValueError):
        return None
    net = int(gross) - row["fee_minor"]
    if net <= 0:
        return None
    return Sale(deal, row["item_id"], f"mock-chat-{deal}", int(paid.timestamp()), net)


@dataclass(frozen=True)
class Plan:
    sale: Sale
    rule: Rule
    revision: str
    attempted: tuple[str, ...] = ()
    previous: str | None = None


def prepare(store: SandboxStore, event: dict) -> Plan | str:
    deal = event["id"]
    if not isinstance(event.get("status"), str):
        return "ignored"
    if event.get("status") in REVERSALS:
        order, row = store.order(deal), store.deal(deal)
        if order and row and row["status"] in REVERSALS:
            store.review(order, "buyer_reversed")
            return "buyer_reversed"
        return "ignored"
    if event.get("status") != "PAID" or event.get("quantity") is not None:
        return "ignored"
    if store.seen(deal):
        return "duplicate"
    item = event.get("item_id")
    policy = store.policy(item) if identifier(item) else None
    if not policy:
        return "disabled"
    sale = payment(store, deal)
    if not sale or sale.item != item or sale.chat != event.get("chat_id") or sale.paid_at < policy["consent_at"]:
        # Do not manufacture an order for a missing deal or an untrusted callback.
        row = store.deal(deal)
        if (row and row["status"] == "PAID" and row["owned"] == item
                and event.get("chat_id") == f"mock-chat-{deal}"):
            store.record(deal, item, event["chat_id"], policy["revision"], None, None, {}, 0, "payment_review", 1)
        return "payment_review"
    return Plan(sale, Rule.decode(json.loads(policy["settings"])), policy["revision"])


async def compare(plan: Plan, suppliers: dict[str, SupplierPort]) -> list[tuple[tuple[str, str], Offer]]:
    async def quote(provider, sku):
        try:
            return await asyncio.wait_for(suppliers[provider].quote(sku), timeout=5)
        except Exception:
            return None

    routes = [r for r in plan.rule.routes if r[0] not in plan.attempted]
    offers = await asyncio.gather(*(quote(*route) for route in routes))
    return [(route, offer) for route, offer in zip(routes, offers) if offer is not None]


def reserve(store: SandboxStore, plan: Plan, quotes) -> tuple[str, Offer] | str:
    """The commit before submit is also the durable UNKNOWN crash barrier."""
    sale, rule = plan.sale, plan.rule
    if plan.previous is None:
        if store.seen(sale.deal):
            return "duplicate"
    else:
        last = store.order(sale.deal)
        if (rule.fallback != "NEXT" or not last or last["attempt_id"] != plan.previous
                or last["sequence"] != len(plan.attempted) or last["revision"] != plan.revision
                or last["result"] not in ("DECLINED", "REFUNDED") or last["delivered_at"] is not None
                or last["review"] == "buyer_reversed"):
            return "duplicate"
    policy = store.policy(sale.item)
    if not policy or policy["revision"] != plan.revision or payment(store, sale.deal) != sale:
        return "binding_changed"
    valid = (offer for route, offer in quotes if eligible(rule, route, offer, store.now))
    best = min(valid, key=lambda o: (o.total, o.provider, o.sku), default=None)
    count, used = store.today()
    reason = ""
    if best is None:
        reason = "no_verified_offer"
    elif best.total > min(rule.max_minor, sale.net * rule.net_bps // 10000):
        reason = "price_limit"
    elif used + best.total > rule.daily_minor or count >= rule.daily_count:
        reason = "daily_limit"
    elif store.balance().available < best.total:
        reason = "insufficient_demo_balance"
    attempt = store.record(sale.deal, sale.item, sale.chat, plan.revision, sale.paid_at, sale.net,
                           asdict(best) if best else {}, best.total if best else 0, reason, len(plan.attempted) + 1)
    return reason or (attempt, best)


async def outcome(request) -> str:
    try:
        result = await asyncio.wait_for(request, timeout=10)
    except Exception:
        return "UNKNOWN"
    if type(result) is Result and result.state in ("SUCCESS", "REFUNDED", "DECLINED"):
        return result.state
    return "UNKNOWN"


def settle(store: SandboxStore, deal: str, attempt: str, state: str, deliver) -> str:
    order = store.order(deal)
    if not order or order["attempt_id"] != attempt or order["result"] != "UNKNOWN":
        return "duplicate"
    if state == "UNKNOWN":
        return "UNKNOWN"
    store.settle(order, state)
    if state != "SUCCESS":
        return state
    if order["review"]:
        return order["review"]
    row = store.deal(deal)
    if row and row["status"] in REVERSALS:
        store.review(store.order(deal), "buyer_reversed")
        return "buyer_reversed"
    policy = store.policy(order["item_id"])
    expected = Sale(deal, order["item_id"], order["chat_id"], order["paid_at"], order["net"])
    if not policy or policy["revision"] != order["revision"] or payment(store, deal) != expected:
        store.review(order, "delivery_review")
        return "delivery_review"
    # In this sandbox only, fulfillment and the delivery receipt share SQLite.
    product = json.loads(order["quote"])["product"]
    message = "Демо • Товар выдан."
    if product["fulfillment"] == "code":
        message += " Тестовый код " + uuid4().hex
    deliver(store.c, order["chat_id"], message)
    store.delivered(order)
    return "delivered"
