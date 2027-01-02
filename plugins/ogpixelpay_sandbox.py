"""OGPixelPay wholesale sandbox contract. Only synthetic, in-process HTTP fixtures.

See docs/OGPIXELPAY_SANDBOX.md. No registry, credentials store, ledger or retries.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import re
from threading import Lock
import time
from typing import Callable

import httpx

from .order_contracts import Item, Order, Result, amount, number, require, token


BASE = "https://ogpixelpay.com/api/v1/wholesale"
FIXTURE_KEY = "ogpp_test_fixture_only"
WINDOW = 7 * 86400
QUOTE_TTL = 60
_TEST_CODE = re.compile(r"TEST-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}")


@dataclass(frozen=True)
class Quote:
    operation_id: str
    source_id: str
    region: str
    unit_rub: Decimal
    observed_at: float
    expires_at: float
    recipient: tuple[tuple[str, str], ...] = field(repr=False)


@dataclass
class _Attempt:
    quote: Quote
    reference: str = ""
    submitted: bool = False


def _rub(value) -> Decimal:
    require(type(value) in (int, Decimal), "invalid_price")
    price = amount(value)
    require(price == price.quantize(Decimal("0.01")), "invalid_price")
    return price


def _text(value):
    return (type(value) is str and 0 < len(value) <= 128 and value.isprintable()
            and value.strip() == value and value.casefold() not in {"unknown", "null", "none", "n/a", "*", "?"})


def _unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "ambiguous_response")
    return obj


class OGPixelPaySandbox:
    """One offline account session. Keep this instance for all calls on the same attempt."""

    def __init__(self, transport: httpx.MockTransport, *, base_url: str, key: str,
                 mode: str, clock: Callable[[], float] = time.time):
        require(type(transport) is httpx.MockTransport, "mock_only")
        require(base_url == BASE and mode == "sandbox" and key == FIXTURE_KEY, "sandbox_only")
        self._transport = transport
        self._now = clock
        self._attempts: dict[str, _Attempt] = {}
        self._lock = Lock()

    def _request(self, method, path, *, body=None, operation_id=None):
        # No HTTP client, redirect handling, environment credentials or network fallback.
        require(type(self._transport) is httpx.MockTransport, "mock_only")
        headers = {"Authorization": "Bearer " + FIXTURE_KEY}
        if operation_id:
            headers["Idempotency-Key"] = operation_id
        request = httpx.Request(method, BASE + path, headers=headers, json=body)
        try:
            response = self._transport.handle_request(request)
            data = response.json(parse_float=Decimal, object_pairs_hook=_unique_object)
        except Exception:
            # Do not expose transport messages, malformed JSON, credentials or codes.
            raise ValueError("transport_or_json") from None
        require(type(data) is dict, "invalid_response")
        require(data.get("mode", "sandbox") == "sandbox" and data.get("sandbox", True) is True,
                "mode_mismatch")
        if response.status_code == 409 and data.get("code") == "price_changed" and "order" not in data:
            raise _PriceChanged("price_changed")
        if response.status_code in (401, 403, 429):
            raise ValueError(f"http_{response.status_code}")
        require(response.status_code == 200 and not data.get("error")
                and data.get("ok", True) is True and data.get("success", True) is True,
                "unverified_response")
        return data

    def _prove_mode(self):
        me = self._request("GET", "/me")
        require(me.get("mode") == "sandbox" and me.get("sandbox") is True, "unverified_mode")

    def _check(self, source_id, region, recipient, expected):
        self._prove_mode()
        slug, package = source_id.split(":")
        catalog = self._request("GET", "/catalog?slug=" + slug)
        rows = catalog.get("items")
        require(catalog.get("mode") == "sandbox" and catalog.get("sandbox") is True
                and catalog.get("hasMore", False) is False and isinstance(rows, list)
                and all(isinstance(row, dict) for row in rows), "unverified_catalog")
        matches = [row for row in rows if row.get("slug") == slug and row.get("pkgId") == package]
        require(len(matches) == 1 and matches[0].get("inStock") is True
                and matches[0].get("region") == region, "unavailable_sku")
        price = _rub(matches[0].get("priceRub"))
        require(price == expected, "price_mismatch")
        fields = dict(recipient)
        check = dict(gameSlug=slug, pkgId=package, playerId=fields["playerId"])
        if "zone" in fields:
            check["zoneId"] = fields["zone"]
        validation = self._request("POST", "/validate", body=check)
        require(all(validation.get(k) is True for k in ("ok", "supported", "valid"))
                and validation.get("region") == region
                and validation.get("server") == fields.get("server"), "player_unverified")
        return price

    def quote(self, item: Item, order: Order, *, created_at: int) -> Quote:
        """Bind a trusted, single-unit top-up and its original local attempt timestamp."""
        require(item.provider == order.provider == "ogpixelpay" and item.currency == order.currency == "RUB"
                and item.source_id == order.source_id and isinstance(item.source_id, str)
                and _text(item.country) and type(order.quantity) is int and order.quantity == 1)
        slug, _, package = item.source_id.partition(":")
        key = order.operation_id
        require(token(slug) and token(package) and token(key) and len(key) <= 80)
        require(type(item.required) is tuple and type(order.fields) is dict
                and "playerId" in item.required and len(item.required) == len(order.fields)
                and set(item.required) == set(order.fields) <= {"playerId", "server", "zone"}
                and all(_text(v) for v in order.fields.values()), "requirements")
        recipient = tuple(sorted(order.fields.items()))
        expected = amount(item.unit_price)
        require(expected <= amount(order.unit_cap), "above_cap")
        observed = self._now()
        require(type(created_at) is int and 0 <= created_at <= observed < created_at + WINDOW,
                "expired_attempt")
        expires = min(observed + QUOTE_TTL, created_at + WINDOW)
        with self._lock:
            require(key not in self._attempts, "duplicate_attempt")
        price = self._check(item.source_id, item.country, recipient, expected)
        require(price == expected, "price_mismatch")
        require(observed <= self._now() < expires, "expired_quote")
        quote = Quote(key, item.source_id, item.country, price, observed, expires, recipient)
        with self._lock:
            require(key not in self._attempts, "duplicate_attempt")
            self._attempts[key] = _Attempt(quote)
        return quote

    def submit(self, quote: Quote) -> Result:
        """Consume once, even on timeout, malformed reply or conflict. Only status may follow."""
        with self._lock:
            attempt = self._attempts.get(quote.operation_id)
            if not attempt or attempt.quote is not quote or attempt.submitted:
                return Result("unknown")
            attempt.submitted = True
        if not quote.observed_at <= self._now() < quote.expires_at:
            return Result("unknown")
        try:
            price = self._check(quote.source_id, quote.region, quote.recipient, quote.unit_rub)
            if price != quote.unit_rub or not quote.observed_at <= self._now() < quote.expires_at:
                return Result("unknown")
            slug, package = quote.source_id.split(":")
            body = dict(gameSlug=slug, pkgId=package, qty=1, maxPriceRub=number(price),
                        **dict(quote.recipient))
            try:
                data = self._request("POST", "/orders", body=body, operation_id=quote.operation_id)
            except _PriceChanged:
                return Result("declined")
            # An unexpected replay could belong to an earlier binding. Never adopt it.
            require(data.get("idempotent", False) is False)
            order = self._order(data, quote)
            attempt.reference = order["id"]
            if order.get("status") in ("new", "processing", "done", "completed", "delivered"):
                return Result("accepted", attempt.reference)
        except ValueError:
            pass
        return Result("unknown", attempt.reference)

    @staticmethod
    def _order(data, quote):
        order = data.get("order")
        require(type(order) is dict and token(order.get("id")) and order["id"].startswith("sbx_")
                and len(order["id"]) > 4 and order.get("sandbox") is True
                and order.get("mode", "sandbox") == "sandbox" and not order.get("error")
                and type(order.get("qty")) is int and order["qty"] == 1
                and _rub(order.get("total")) == quote.unit_rub)
        # The public response schema does not guarantee recipient or SKU echoes.
        slug, package = quote.source_id.split(":")
        expected = dict(gameSlug=slug, pkgId=package, region=quote.region, currency="RUB",
                        **dict(quote.recipient))
        require(all(order[k] == expected.get(k) for k in expected.keys() | {"server", "zone"} if k in order))
        if "priceRub" in order:
            require(_rub(order["priceRub"]) == quote.unit_rub)
        return order

    def status(self, operation_id: str) -> Result:
        """Read only the mapped sandbox ID. Neither cancellation nor failure proves refund."""
        attempt = self._attempts.get(operation_id)
        if not attempt or not attempt.reference:
            return Result("unknown")
        ref = attempt.reference
        try:
            self._prove_mode()
            data = self._request("GET", "/orders/" + ref)
            order = self._order(data, attempt.quote)
            require(order["id"] == ref)
            status = order.get("status")
            if status in ("new", "processing"):
                return Result("pending", ref)
            require(status in ("delivered", "done", "completed"))
            codes = order.get("codes", [order.get("code")])
            require(isinstance(codes, list) and len(codes) == 1 and isinstance(codes[0], str)
                    and _TEST_CODE.fullmatch(codes[0]) and order.get("code", codes[0]) == codes[0])
            return Result("delivered", ref)
        except ValueError:
            return Result("unknown", ref)


class _PriceChanged(ValueError):
    """Documented 409 price_changed only."""
