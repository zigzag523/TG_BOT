"""YuPay v2. One mock account per instance, synthetic data only.

https://api.yupay.uz/merchant/openapi-v2.json
Keep the quote parser independent of transport. No sandbox exists. Production
requires a separately authorized transport and secure delivery workflow.
"""
from dataclasses import asdict, dataclass, replace
import re
import sqlite3
from threading import Lock

import httpx

from .order_contracts import Item, Order, Result, require, token
from .verified_orders import _Attempt, _request, _stamp, _unique, _usd
from .order_journal import OrderJournal, digest


@dataclass(frozen=True)
class ApprovedSKU:
    """Operator-reviewed catalog binding. No implicit mappings from a title.

    The denomination is the exact SKU name. YuPay provides no separate
    Robux amount or voucher face value. Never infer either from price_usd.
    A null region must be reviewed explicitly and does not mean worldwide.
    """
    section: str
    brand: str
    brand_name: str
    region: str | None
    sku_id: str
    denomination: str
    # Sorted tuples of (key, type, required, pattern) from this SKU.
    fields: tuple[tuple[str, str, bool, str | None], ...]


def _field(spec, value):
    require(spec["type"] in ("text", "number") and type(spec["required"]) is bool, "schema")
    if value is None:
        require(not spec["required"], "missing_field")
        return
    require(type(value) is str and 1 <= len(value) <= 64 and value.isprintable()
            and value == value.strip(), "recipient")
    if spec["type"] == "number":
        require(value.isascii() and value.isdigit(), "numeric_field")
    pattern = spec.get("pattern")
    if pattern is not None:
        # Only a bounded numeric subset. Never execute arbitrary catalog regex.
        require(type(pattern) is str and re.fullmatch(
            r"\^?(?:\\d|\[0-9\])(?:[+*]|\{[0-9]{1,2}(?:,[0-9]{0,2})?\})\$?", pattern),
            "unsupported_pattern")
        try:
            require(re.fullmatch(pattern, value, re.ASCII), "pattern")
        except re.error:
            raise ValueError("unsupported_pattern") from None


def quote(detail: dict, section: str, brand: str, region: str | None, order: Order) -> Item:
    """Validate V2BrandDetailOut against a trusted selection and buyer inputs."""
    require(section in ("topups", "vouchers") and token(brand)
            and (region is None or token(region)) and order.provider == "yupay_reseller"
            and order.currency == "USD" and type(order.fields) is dict, "selection")
    try:
        info = detail["brand"]
        require(info["slug"] == brand and info.get("region") == region, "brand_or_region")
        require(type(detail["skus"]) is list, "catalog")
        matches = [s for s in detail["skus"] if s["sku_id"] == order.source_id]
        require(len(matches) == 1, "ambiguous_sku")
        sku = matches[0]
        stock = sku.get("stock")
        require(sku["in_stock"] is True and (stock is None or type(stock) is int and stock > 0),
                "unavailable")
        require(all(row.get("currency", "USD") == "USD" for row in (detail, info, sku)), "currency")
        price = sku["price_usd"]
        require(_usd(price, 2) <= _usd(order.unit_cap, 2), "cap")
        keys = set()
        specs = sku.get("fields")
        if section == "topups":
            require(type(specs) is list and "player_id" in order.fields, "schema")
            for spec in specs:
                key = spec["key"]
                require(key in ("player_id", "server_id") and key not in keys, "unsupported_field")
                keys.add(key)
                _field(spec, order.fields.get(key))
        else:
            require(specs in (None, []), "voucher_fields")
        require(order.fields.keys() <= keys, "extra_field")
        item = Item(order.provider, order.source_id, price, "USD", tuple(sorted(order.fields)), section,
                    product=brand, variant=sku["name"], country=region or "")
        require(type(item.variant) is str and item.variant.strip(), "denomination")
        _request(item, order)
        return item
    except (AttributeError, KeyError, TypeError, IndexError):
        raise ValueError("catalog") from None


class _Declined(ValueError):
    pass


_INVALID = (ValueError, KeyError, TypeError, AttributeError, OverflowError, IndexError)


def _pin(row):
    return row["yupay_order_id"], _usd(row["price_usd"], 2), _stamp(row["created_at"])


def _proof(pin):
    reference, price, created = pin
    return digest([reference, format(price, ".2f"), created.isoformat()])


class YuPayV2:
    """Serialize first submission and reconcile repeats by GET only."""

    def __init__(self, transport: httpx.MockTransport, *, journal: OrderJournal | None = None,
                 approved: tuple[ApprovedSKU, ...] = ()):
        require(type(transport) is httpx.MockTransport, "mock_only")
        self._approved = {sku.sku_id: sku for sku in approved}
        require(len(self._approved) == len(approved), "duplicate_binding")
        self._transport = transport
        require(isinstance(journal, OrderJournal) and journal.scope[-1] == "yupay_reseller", "journal")
        self._journal = journal
        self._lock = Lock()

    def _call(self, method, path, body=None, *, expected=200):
        require(type(self._transport) is httpx.MockTransport, "mock_only")
        req = httpx.Request(method, "https://mock.invalid/merchant/v2/" + path, json=body)
        try:
            response = self._transport.handle_request(req)
            row = response.json(object_pairs_hook=_unique)
        except (httpx.HTTPError, OSError, ValueError, RecursionError):
            raise ValueError("unverified_response") from None
        if (expected == 201 and response.status_code == 422 and type(row) is dict
                and row.get("code") == "price_changed" and row.get("status") == 422
                and not {"order_id", "yupay_order_id", "delivery", "paid_at"}.intersection(row)):
            raise _Declined("price_changed")
        require(response.status_code == expected and type(row) is dict
                and not row.get("error") and "code" not in row
                and row.get("ok", True) is True and row.get("success", True) is True
                and type(row.get("quantity", 1)) is int and row.get("quantity", 1) == 1,
                "unverified_response")
        return row

    def submit(self, section: str, brand: str, region: str | None, order: Order) -> Result:
        with self._lock:
            return self._submit(section, brand, region, order)

    def _submit(self, section, brand, region, order):
        require(type(order) is Order and type(order.fields) is dict and token(order.operation_id)
                and type(order.quantity) is int and order.quantity == 1
                and section in ("topups", "vouchers") and token(brand))
        order = replace(order, fields=order.fields.copy())
        selection = section, brand, region
        require(type(order.source_id) is str, "sku")
        binding = self._approved.get(order.source_id)
        require(binding and (binding.section, binding.brand, binding.region) == selection,
                "unapproved_sku")
        fingerprint = digest([asdict(binding), asdict(order)])
        existing = self._journal.get(order.operation_id)
        if existing:
            require(existing.fingerprint == fingerprint, "operation_conflict")
            return self.reconcile(order)
        path = f"{section}/{brand}"
        detail = self._call("GET", path)
        item = quote(detail, *selection, order)
        line = next(row for row in detail["skus"] if row["sku_id"] == item.source_id)
        schema = tuple(sorted((f["key"], f["type"], f["required"], f.get("pattern"))
                              for f in line.get("fields") or ()))
        require(detail["brand"].get("name") == binding.brand_name
                and item.variant == binding.denomination and schema == binding.fields,
                "catalog_changed")
        if section == "topups":
            check = self._call("POST", path + "/check", order.fields)
            require(check.get("status") == "valid" and check.get("reason") is None
                    and not check.get("suggested_brands"), "player_unverified")
        # Tighten even a more generous caller cap to the current quote.
        capped = replace(order, unit_cap=item.unit_price)
        endpoint, body = _request(item, capped)
        entry, won = self._journal.claim(order.operation_id, fingerprint, item.unit_price)
        if not won:
            return self.reconcile(order)
        attempt = _Attempt(item, capped)
        try:
            row = self._call("POST", endpoint.removeprefix("/merchant/v2/"), body, expected=201)
            result = attempt.yupay(row, True)
            saved = self._journal.record(entry, result.state, remote_ref=attempt.pin[0],
                                         evidence=_proof(attempt.pin))
        except _Declined:
            saved = self._journal.record(entry, "declined")
        except _INVALID + (sqlite3.IntegrityError,):
            return Result("unknown", order.operation_id)
        return Result(saved.state, order.operation_id)

    def status(self, operation_id: str) -> Result:
        """Local status. Use reconcile with the original intent for a remote read."""
        entry = self._journal.get(operation_id)
        return Result(entry.state, operation_id) if entry else Result("unknown")

    def _intent(self, order):
        require(type(order) is Order and type(order.fields) is dict)
        order = replace(order, fields=order.fields.copy())
        entry = self._journal.get(order.operation_id)
        binding = self._approved.get(order.source_id)
        require(entry and binding and digest([asdict(binding), asdict(order)]) == entry.fingerprint,
                "operation_conflict")
        return entry, binding, replace(order, unit_cap=entry.price_cap)

    def _read(self, entry, binding, order):
        row = self._call("GET", "orders/" + order.operation_id)
        pin = _pin(row)
        # A lost acknowledgement cannot be reconstructed from an unbound
        # receipt. Never use a GET to silently adopt someone else's order.
        require(entry.remote_ref == pin[0] and entry.evidence == _proof(pin), "unconfirmed")
        item = Item(order.provider, order.source_id, order.unit_cap, "USD",
                    tuple(sorted(order.fields)), binding.section)
        result = _Attempt(item, order, pin=pin).yupay(row, False)
        code = None
        if result.state == "delivered" and binding.section == "vouchers":
            artifact = row["delivery"]["artifact"]
            code = artifact["code"] if "code" in artifact else artifact["codes"][0]
            require(code.isprintable() and code.strip() == code)
        return result, code

    def reconcile(self, order: Order) -> Result:
        entry, binding, capped = self._intent(order)
        if entry.final:
            return Result(entry.state, entry.order_id)
        try:
            result, code = self._read(entry, binding, capped)
        except _INVALID:
            result, code = Result("unknown", entry.order_id), None
        saved = self._journal.record(entry, result.state,
                                     artifact_digest=digest([entry.fingerprint, code]) if code else None)
        return Result(saved.state, entry.order_id)

    def take_code(self, order: Order) -> str | None:
        """Re-read a verified synthetic code. Never persist its plaintext."""
        entry, binding, capped = self._intent(order)
        if entry.claimed or not entry.artifact_digest:
            return None
        try:
            _, code = self._read(entry, binding, capped)
        except _INVALID:
            return None
        if code and self._journal.claim_artifact(entry, digest([entry.fingerprint, code])):
            return code
        return None
