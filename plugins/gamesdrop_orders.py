"""Offline, single-unit GamesDrop text-key order evidence, not a live adapter.

This harness uses only an injected MockTransport. It never exposes a code and
never creates an offer, registers a provider, or persists/uses credentials.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import re
from threading import Lock

import httpx

from .order_contracts import Item, Order, Result, amount, number, numeric_id, require, token

_UNKNOWN = Result("unknown")
_PROFILES = {"FIAT", "USDT", "MIXED"}
_BULK = {"bulkOrder", "batchId", "totalRequested", "completedOrders", "failedOrders", "chargedTotal",
         "orders", "errors", "keys", "keyCount", "subOrders", "suborders"}


def _unique(pairs):
    row = dict(pairs)
    require(len(row) == len(pairs), "duplicate_json_field")
    return row


def _stamp(value):
    require(isinstance(value, str) and "T" in value)
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(value.tzinfo is not None)
    return value


def _positive_id(value):
    return type(value) is int and 0 < value < 10**18


def _single(value):
    return type(value) is int and value == 1


def _signed_exact(value):
    require(isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,12}(?:\.[0-9]{1,12})?", value))
    return Decimal(value)


@dataclass
class _Attempt:
    item: Item
    order: Order
    seller_id: int
    price: Decimal
    order_id: int | None = None
    observed_terminal: str | None = None
    final: Result | None = None
    conflicted: bool = False


class GamesDropOfflineOrders:
    """One synthetic shop, one process; durable persistence is not implemented."""
    def __init__(self, shop_id: int, transport, *, clock=lambda: datetime.now(timezone.utc)):
        require(_positive_id(shop_id) and type(transport) is httpx.MockTransport, "mock_only")
        self.shop_id, self.transport, self.clock = shop_id, transport, clock
        self._attempts = {}
        self._lock = Lock()

    def _send(self, method, path, *, body=None, params=None):
        require(type(self.transport) is httpx.MockTransport, "mock_only")
        try:
            request = httpx.Request(method, "https://mock.invalid" + path, json=body, params=params)
            response = self.transport.handle_request(request)
            data = response.json(parse_float=Decimal, object_pairs_hook=_unique)
            require(response.is_success and isinstance(data, dict) and not data.get("error")
                    and data.get("success", True) is True and data.get("ok", True) is True)
            return data
        except (httpx.HTTPError, OSError, TimeoutError, ValueError, KeyError, TypeError, ArithmeticError):
            return {}

    def _quote(self, item, order):
        wallet = self._send("GET", "/api/v1/offers/balance")
        require(type(wallet.get("shopId")) is int and wallet["shopId"] == self.shop_id
                and wallet.get("isPostpaid") is False and wallet.get("balanceProfile") in _PROFILES
                and isinstance(wallet.get("currency"), dict)
                and wallet["currency"].get("code") == order.currency, "wallet_currency_or_scope")
        body = dict(offerId=numeric_id(item.source_id), quantity=1, countryCode=item.country, keyFormat="text")
        q = self._send("POST", "/api/v1/offers/find-one", body=body)
        require(_single(q.get("quantity")) and _positive_id(q.get("productOfferId"))
                and type(q.get("offerId")) is int and q["offerId"] == body["offerId"]
                and type(q.get("offerGroupId")) is int and q["offerGroupId"] == body["offerId"]
                and q.get("productName") == item.product and q.get("offerName") == item.variant
                and q.get("currency") == order.currency and q.get("selectedKeyFormat") == "text"
                and q.get("balanceProfile") == wallet["balanceProfile"]
                and q.get("settlementMethod") in _PROFILES and q.get("countryCompatibility") == "allowed"
                and q.get("isReturnDataForCustomer") is True and not q.get("accountForm")
                and q.get("isRequiredGameUserId") is False and q.get("isRequiredGameServerId") is False
                and all(q.get(k) is True for k in ("canFulfillQuantity", "isPriceFresh", "isSettlementCompatible")),
                "quote_mismatch")
        excluded = q.get("excludedCountryCodes")
        require(isinstance(excluded, list) and all(isinstance(c, str) and re.fullmatch("[A-Z]{2}", c) for c in excluded)
                and item.country not in excluded, "country_unverified")
        now, checked, expiry = self.clock(), _stamp(q.get("quoteCheckedAt")), _stamp(q.get("quoteExpiresAt"))
        require(checked <= now < expiry and (now - checked).total_seconds() <= 60, "quote_expired")
        price = amount(q.get("unitPrice"))
        require(price == amount(q.get("price")) == amount(q.get("totalPrice"))
                and price <= amount(order.unit_cap) and amount(wallet.get("balance")) >= price, "price_or_balance")
        body.update(price=number(price), productOfferId=q["productOfferId"], transactionId=order.operation_id)
        return body, price, expiry

    def submit(self, item: Item, order: Order) -> Result:
        require(type(item) is Item and type(order) is Order and item.provider == order.provider == "gamesdrop"
                and item.source_id == order.source_id and item.currency == order.currency
                and order.currency in {"USD", "EUR", "RUB", "KZT"}
                and numeric_id(item.source_id) != 999 and token(order.operation_id) and _single(order.quantity)
                and item.required == () and order.fields == {} and isinstance(item.country, str)
                and re.fullmatch("[A-Z]{2}", item.country) and item.product and item.variant
                and amount(item.unit_price) <= amount(order.unit_cap), "unsupported_text_key_order")
        order = replace(order, fields={})
        with self._lock:
            existing = self._attempts.get(order.operation_id)
            if existing is not None:
                require((item, order) == (existing.item, existing.order), "operation_conflict")
                return self._read(existing)
            body, price, expiry = self._quote(item, order)
            require(self.clock() < expiry, "quote_expired")
            attempt = _Attempt(item, order, body["productOfferId"], price)
            self._attempts[order.operation_id] = attempt  # before submit; never submit this ID again
            data = self._send("POST", "/api/v1/offers/create-order", body=body)
            return self._observe(attempt, data, creating=True)

    def status(self, operation_id: str) -> Result:
        with self._lock:
            attempt = self._attempts.get(operation_id)
            return self._read(attempt) if attempt else _UNKNOWN

    def _read(self, attempt):
        if attempt.conflicted:
            return _UNKNOWN
        if attempt.final:
            return attempt.final
        data = self._send("POST", "/api/v1/offers/order-status", body={"transactionId": attempt.order.operation_id})
        return self._observe(attempt, data, creating=False)

    def _observe(self, attempt, data, *, creating):
        try:
            item, order = attempt.item, attempt.order
            require(not _BULK.intersection(data) and _single(data.get("count"))
                    and _positive_id(data.get("orderId")) and data.get("transactionId") == order.operation_id
                    and type(data.get("offerGroupId")) is int and data["offerGroupId"] == numeric_id(item.source_id)
                    and ("offerId" not in data or (type(data["offerId"]) is int and data["offerId"] == data["offerGroupId"]))
                    and type(data.get("productOfferId")) is int and data["productOfferId"] == attempt.seller_id
                    and data.get("productName") == item.product and data.get("offerName") == item.variant
                    and data.get("currency") == order.currency and amount(data.get("price")) == attempt.price
                    and data.get("isReturnDataForCustomer") is True and data.get("selectedKeyFormat") == "text"
                    and not data.get("fulfillmentItems"), "order_mismatch")
            if attempt.order_id is not None and attempt.order_id != data["orderId"]:
                attempt.conflicted = True
                return _UNKNOWN
            attempt.order_id = data["orderId"]
            # A correlated explicit contradiction cannot be cured by a later
            # omission or a matching debit in the history.
            if "paidWithBalance" in data and data["paidWithBalance"] is not True:
                attempt.conflicted = True
                return _UNKNOWN
            if creating and data.get("paidWithBalance") is not True:
                return _UNKNOWN
            status = data.get("status")
            terminal = ("delivered" if status in ("COMPLETED", "DELIVERED") else "refunded" if status == "REFUND" else None)
            if attempt.observed_terminal is not None and terminal != attempt.observed_terminal:
                attempt.conflicted = True
                return _UNKNOWN
            if terminal is not None:
                attempt.observed_terminal = terminal
            if status in ("SUBMITTED", "PROCESSING"):
                return Result("accepted" if status == "SUBMITTED" else "pending", order.operation_id)
            if creating or terminal is None:
                return _UNKNOWN
            _stamp(data.get("createdAt"))
            require((terminal == "delivered" and isinstance(data.get("key"), str) and data["key"].strip())
                    or (terminal == "refunded" and not data.get("key")), "missing_or_contradictory_artifact")
            require(self._ledger(attempt, refund=terminal == "refunded"), "ledger_unverified")
            attempt.final = Result(terminal, order.operation_id)
            return attempt.final
        except (ValueError, KeyError, TypeError, ArithmeticError):
            return _UNKNOWN

    def _ledger(self, attempt, *, refund):
        # History is owner-wide. Only exact order+transaction+shop identifies the debit/refund.
        data = self._send("GET", "/api/v1/balance/transactions", params={"page": 1, "limit": 25,
                          "search": attempt.order.operation_id, "type": "PURCHASE,REFUND"})
        rows = data.get("transactions")
        require(isinstance(rows, list) and type(data.get("total")) is int and data["total"] == len(rows) <= 25
                and type(data.get("page")) is int and data["page"] == 1
                and type(data.get("limit")) is int and data["limit"] == 25)
        observed = {}
        for row in rows:
            require(isinstance(row, dict))
            if row.get("orderId") != str(attempt.order_id) and row.get("orderTransactionId") != attempt.order.operation_id:
                continue
            if row.get("shopId") is not None and row["shopId"] != str(self.shop_id):
                require(row.get("orderId") != str(attempt.order_id), "shop_mismatch")
                continue  # another shop's transaction ID may coincide
            require(row.get("shopId") == str(self.shop_id) and row.get("orderId") == str(attempt.order_id)
                    and row.get("orderTransactionId") == attempt.order.operation_id
                    and row.get("currency") == attempt.order.currency and _positive_id(row.get("id"))
                    and row["id"] not in observed and row.get("type") in ("PURCHASE", "REFUND"))
            exact = _signed_exact(row.get("amountExact"))
            if "amount" in row:
                require(type(row["amount"]) in (int, Decimal) and Decimal(row["amount"]) == exact)
            observed[row["id"]] = (row["type"], exact)
        expected = [("PURCHASE", -attempt.price)]
        if refund:
            expected.append(("REFUND", attempt.price))
        return sorted(observed.values()) == sorted(expected)
