"""Single-account, single-process order contract harness. Only synthetic data."""
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
import re
from threading import Lock
from time import monotonic
from uuid import UUID

import httpx

from .order_contracts import Item, Order, Result, amount, numeric_id, require, token, _normalize


_UNKNOWN = Result("unknown")
_SHOP = "shop2topup"
_YU = "yupay_reseller"


def _unique(pairs):
    row = dict(pairs)
    require(len(row) == len(pairs))
    return row


def _stamp(value):
    require(isinstance(value, str) and "T" in value)
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(stamp.tzinfo is not None)
    return stamp


def _usd(value, digits, *, zero=False):
    require(isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,%d})?" % digits, value))
    return Decimal(value) if zero else amount(value)


def _request(item, order):
    require(type(item) is Item and type(item.source_id) is str and item.provider == order.provider
            and item.source_id == order.source_id and item.currency == order.currency == "USD"
            and type(order.quantity) is int and order.quantity == 1 and token(order.operation_id))
    require(type(item.required) is tuple
            and len(item.required) == len(order.fields) and set(item.required) == set(order.fields)
            and all(token(k) and type(v) is str and v and v.isprintable() and v.strip() == v
                    for k, v in order.fields.items()), "recipient")
    digits = 6 if item.provider == _SHOP else 2
    require(_usd(item.unit_price, digits) <= _usd(order.unit_cap, digits), "cap")
    if item.provider == _SHOP:
        require(str(UUID(order.operation_id)) == order.operation_id and UUID(order.operation_id).int
                and item.required == ("player_id",) and not item.yupay_kind
                and type(item.variant) is str and item.variant.strip(), "unsupported_shop_pack")
        return "/api/endpoints/v1/orders/create", dict(
            order_id=order.operation_id, sub_category_id=numeric_id(item.source_id),
            quantity=1, requirements=order.fields, expected_unit_price=order.unit_cap)
    require(item.provider == _YU and str(UUID(item.source_id)) == item.source_id
            and UUID(item.source_id).int and item.yupay_kind in ("topups", "vouchers")
            and bool(item.required) == (item.yupay_kind == "topups"))
    body = dict(order_id=order.operation_id, sku_id=item.source_id, max_price=order.unit_cap)
    if item.required:
        body["fields"] = order.fields
    return f"/merchant/v2/{item.yupay_kind}/orders", body


@dataclass
class _Attempt:
    item: Item
    order: Order
    pin: tuple | None = None
    reads: list = field(default_factory=list)
    final: Result | None = None

    def yupay(self, row, creating):
        o = self.order
        require(row["order_id"] == o.operation_id and row["sku_id"] == o.source_id
                and token(row["yupay_order_id"]) and row.get("currency", "USD") == "USD"
                and row.get("fields", o.fields) == o.fields)
        price = _usd(row["price_usd"], 2)
        require(price <= amount(o.unit_cap))
        pin = (row["yupay_order_id"], price, _stamp(row["created_at"]))
        if creating:
            _usd(row["balance_usd"], 2, zero=True)
            require(row["status"] in ("paid", "fulfilling", "delivered", "failed"))
            require(not any(k in row for k in ("delivery", "failure_reason", "refunded_usd")))
            self.pin = pin
            # No receipt or refund proof in V2OrderOut.
            return _normalize(o, row, creating=True)
        require(self.pin == pin and isinstance(row["timeline"], list))
        for event in row["timeline"]:
            require(isinstance(event["event"], str) and _stamp(event["at"]) >= pin[2])
        paid = _stamp(row["paid_at"])
        require(paid >= pin[2] and "failure_reason" in row)
        refund = _usd(row["refunded_usd"], 2, zero=True)
        delivery = row["delivery"]
        if row["status"] == "delivered":
            require(refund == 0 and row["failure_reason"] is None
                    and _stamp(delivery["delivered_at"]) == _stamp(row["delivered_at"]) >= paid)
            if o.fields:
                receipt = delivery["artifact"]
                require(delivery["artifact_kind"] == "topup_receipt"
                        and receipt["status"] == "completed" and receipt.get("fields", o.fields) == o.fields
                        and all(receipt.get(k, v) == v for k, v in o.fields.items()))
                return Result("delivered", o.operation_id)
        else:
            require(delivery is None and row["delivered_at"] is None)
            if row["status"] != "failed":
                require(refund == 0)
        return _normalize(o, row, creating=False)

    def shop(self, envelope, creating):
        o = self.order
        row = envelope
        for _ in range(2 if creating else 1):
            require(row["success"] is True and not row.get("error"))
            row = row["data"]
        require(row["order_id"] == o.operation_id and row["currency"] == "USD"
                and row["player_id"] == o.fields["player_id"] and row["subcategory_name"] == self.item.variant
                and type(row["quantity"]) is int and row["quantity"] == 1
                and row.get("requirements", o.fields) == o.fields and not row.get("error")
                and row.get("success", True) is True)
        if "sub_category_id" in row:
            require(type(row["sub_category_id"]) is int and row["sub_category_id"] == numeric_id(o.source_id))
        price = _usd(row["charged_amount"], 6)
        require(price <= amount(o.unit_cap))
        pin = (price, _stamp(row["created_at"]))
        if creating:
            require(row["status"] in ("pending", "completed", "partial", "refunded"))
            self.pin = pin
        elif self.pin is not None:
            require(self.pin == pin)
        if row["status"] == "completed":
            require(not creating and self.pin == pin and _stamp(row["completed_at"]) >= pin[1])
            child = row["sub_transactions"][0]
            require(_usd(child["amount"], 6) == price and _stamp(child["completed_at"]) >= pin[1])
        # #218 also checks the numeric SKU echo and the single child plus summary.
        return _normalize(o, envelope, creating=creating)


class OfflineOrders:
    """One instance per mock account. Retain it across calls, including timeouts."""

    def __init__(self, provider, transport, *, clock=monotonic):
        require(provider in (_YU, _SHOP) and type(transport) is httpx.MockTransport, "mock_only")
        self._provider = provider
        self._transport = transport
        self._clock = clock
        self._attempts = {}
        self._lock = Lock()

    def submit(self, item: Item, order: Order) -> Result:
        require(type(order) is Order and type(order.fields) is dict)
        order = replace(order, fields=order.fields.copy())
        path, body = _request(item, order)
        require(item.provider == self._provider)
        with self._lock:
            existing = self._attempts.get(order.operation_id)
            if existing is not None:
                require((item, order) == (existing.item, existing.order), "operation_conflict")
                return self._read(existing)
            attempt = _Attempt(item, order)
            self._attempts[order.operation_id] = attempt
            return self._send(attempt, "POST", path, body)

    def status(self, operation_id: str) -> Result:
        with self._lock:
            attempt = self._attempts.get(operation_id)
            return self._read(attempt) if attempt else _UNKNOWN

    def _read(self, attempt):
        if attempt.final:
            return attempt.final
        if self._provider == _SHOP:
            now = self._clock()
            attempt.reads = [t for t in attempt.reads if now - t < 60]
            if len(attempt.reads) >= 3:
                return _UNKNOWN
            attempt.reads.append(now)
            prefix = "/api/endpoints/v1/orders/"
        else:
            prefix = "/merchant/v2/orders/"
        result = self._send(attempt, "GET", prefix + attempt.order.operation_id)
        if result.state in ("delivered", "refunded"):
            attempt.final = result
        return result

    def _send(self, attempt, method, path, body=None):
        require(type(self._transport) is httpx.MockTransport, "mock_only")
        request = httpx.Request(method, "https://mock.invalid" + path, json=body)
        try:
            response = self._transport.handle_request(request)
            creating = method == "POST"
            if creating and self._provider == _SHOP:
                require(response.status_code in (200, 201))
            else:
                require(response.status_code == (201 if creating else 200))
            data = response.json(object_pairs_hook=_unique, parse_float=Decimal)
            require(isinstance(data, dict) and not data.get("error") and data.get("ok", True) is True
                    and data.get("success", True) is True)
            require(type(data.get("quantity", 1)) is int and data.get("quantity", 1) == 1)
            if self._provider == _YU:
                return attempt.yupay(data, creating)
            return attempt.shop(data, creating)
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            return _UNKNOWN
