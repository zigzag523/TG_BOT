"""Synthetic G2Bulk variable orders only. No client, registry or secret access."""
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
import re
import sqlite3
from uuid import UUID

import httpx

from modules.provider_comparison import _g2bulk_topup_id
from .order_contracts import Order, amount, number, numeric_id, require
from .order_journal import OrderJournal, digest
from .verified_orders import _stamp, _unique


@dataclass(frozen=True)
class Route:
    """Trusted variable SKU snapshot. Fields use G2Bulk catalogue spelling."""
    game_code: str = ""
    catalogue_name: str = ""
    fields: tuple[str, ...] = ()
    product_id: str = ""
    card_value: str = ""
    value_currency: str = ""


@dataclass(frozen=True)
class Evidence:
    state: str = "unknown"
    reference: str = ""
    charged_usd: Decimal | None = None
    refund_reported: bool | None = None
    code_count: int = 0


_FIELDS = {"userid": "player_id", "serverid": "server_id", "charname": "charname"}
_ERRORS = (ValueError, KeyError, TypeError, ArithmeticError, RecursionError, OverflowError)
_UNKNOWN = Evidence()


def _integer(n):
    return type(n) is int and 0 < n < 10**12


def _text(s):
    return type(s) is str and 0 < len(s) <= 1024 and s.strip() == s and s.isprintable()


def _money(n):
    require(type(n) in (Decimal, int))
    return amount(n)


def _prepare(r, o):
    require(type(r) is Route and type(o) is Order and type(o.fields) is dict)
    o = replace(o, fields=o.fields.copy())
    require(o.provider == "g2bulk_public" and o.currency == "USD" and _integer(o.quantity)
            and type(o.operation_id) is str and str(UUID(o.operation_id)) == o.operation_id
            and UUID(o.operation_id).int and type(o.unit_cap) is str)
    cap = amount(o.unit_cap) * o.quantity
    body = dict(quantity=o.quantity)
    params = dict(quantity=o.quantity)
    if r.game_code:
        require(not (r.product_id or r.card_value or r.value_currency)
                and r.game_code not in (".", "..") and _text(r.catalogue_name)
                and o.source_id and o.source_id == _g2bulk_topup_id(r.game_code, r.catalogue_name))
        require(type(r.fields) is tuple and "userid" in r.fields and set(r.fields) <= _FIELDS.keys()
                and len(r.fields) == len(o.fields) and {_FIELDS[k] for k in r.fields} == o.fields.keys()
                and all(map(_text, o.fields.values())), "recipient")
        body.update(o.fields, catalogue_name=r.catalogue_name, remark=o.operation_id)
        params.update(catalogue_name=r.catalogue_name)
        path = f"/v1/games/{r.game_code}"
    else:
        require(not (r.catalogue_name or r.fields or o.fields) and r.product_id == o.source_id
                and re.fullmatch("[A-Z]{3}", r.value_currency))
        path = f"/v1/products/{numeric_id(r.product_id)}"
        params.update(card_value=number(r.card_value))
        body.update(card_value=params["card_value"], description=o.operation_id)
    return o, path, params, body, cap


def _sku(row, r, o):
    require(_integer(row["quantity"]) and row["quantity"] == o.quantity)
    if r.game_code:
        require(row["player_id"] == o.fields["player_id"]
                and row.get("server_id", "") == o.fields.get("server_id", "")
                and row["remark"] == o.operation_id)
        # player_name is not documented as an echo of charname.
        require(row.get("charname") == o.fields.get("charname"))
    else:
        require(type(row["product_id"]) is int and row["product_id"] == int(r.product_id)
                and _money(row["card_value"]) == amount(r.card_value)
                and row["value_currency"] == r.value_currency)


def _quote(q, r, o, cap):
    require(q["currency"] == "USD" and q["type"] == "variable")
    if r.game_code:
        require(q["game_code"] == r.game_code and q["catalogue_name"] == r.catalogue_name
                and _integer(q["quantity"]) and q["quantity"] == o.quantity)
        low, high, step = q["min_qty"], q["max_qty"], q["qty_step"]
        require(all(map(_integer, (low, high, step))) and low <= o.quantity <= high
                and (o.quantity - low) % step == 0)
    else:
        _sku(q, r, o)
    price = _money(q["price"])
    require(price == _money(q["unit_price"]) * o.quantity <= cap)
    return price


def _codes(row, o):
    codes = row["delivery_items"]
    require(type(codes) is list and len(codes) == o.quantity and all(map(_text, codes))
            and len(set(codes)) == len(codes))
    return digest(sorted(codes))


def _check(row):
    require(type(row) is dict and not row.get("error") and row.get("success", True) is True
            and row.get("currency", "USD") == "USD" and row.get("ok", True) is True)


def _created(data, r, o, price):
    row = data["order"] if r.game_code else data
    _check(row)
    _sku(row, r, o)
    uid, oid = row["order_uid"], row["order_id"]
    prefix = "TOP" if r.game_code else "ORD"
    require(re.fullmatch(prefix + r"[0-9]{6}[A-Z0-9]{12}", uid) and type(oid) is int and oid > 0
            and row.get("refunded", False) is False and row.get("is_refunded", False) is False)
    require(_money(row["unit_price"]) * o.quantity == price)
    codes = ""
    if r.game_code:
        require(row["catalogue"] == r.catalogue_name and row["status"] == "PENDING"
                and _money(row["price"]) == price and row.get("game_code", r.game_code) == r.game_code)
    else:
        require(row["status"] in ("COMPLETED", "PENDING") and _money(row["total_price"]) == price)
        if row["status"] == "COMPLETED":
            codes = _codes(row, o)
    require(codes or row.get("delivery_items") in (None, []))
    return uid, oid, codes


def _receipt(entry, uid, oid, codes=""):
    return digest([entry.fingerprint, entry.price_cap, uid, oid, codes])


class G2BulkOfflineOrders:
    def __init__(self, journal: OrderJournal, transport):
        require(type(transport) is httpx.MockTransport, "mock_only")
        require(isinstance(journal, OrderJournal) and journal.scope[-1] == "g2bulk_public", "journal")
        self.journal, self.transport = journal, transport

    def _send(self, path, *, params=None, body=None, key=None):
        require(type(self.transport) is httpx.MockTransport, "mock_only")
        request = httpx.Request("POST" if body else "GET", "https://mock.invalid" + path,
                                params=params, json=body, headers={"X-Idempotency-Key": key} if key else {})
        response = self.transport.handle_request(request)
        require(response.status_code == 200 and len(response.content) <= 262144)
        data = response.json(parse_float=Decimal, object_pairs_hook=_unique, parse_constant=lambda _: require(False))
        _check(data)
        require(data["success"] is True)
        if "order" in data:
            require(not any(k in data for k in ("order_uid", "order_id", "status", "refunded",
                                                 "is_refunded", "delivery_items", "price", "total_price")))
        return data

    def submit(self, route, order):
        o, path, params, body, cap = _prepare(route, order)
        op = o.operation_id
        fingerprint = digest([asdict(route), asdict(o)])
        if self.journal.get(op):
            return self.status(route, o)
        try:
            price = _quote(self._send(path + "/quote", params=params)["quote"], route, o, cap)
            # Never authorize more than the exact quote we can reconcile.
            body["max_price"] = number(price)
        except _ERRORS + (httpx.HTTPError, OSError):
            return _UNKNOWN
        claim, won = self.journal.claim(op, fingerprint, str(price))
        if not won:
            return _UNKNOWN
        # A crash or timeout leaves the committed claim unknown forever.
        try:
            suffix = "/order" if route.game_code else "/purchase"
            data = self._send(path + suffix, body=body, key=op)
            uid, oid, codes = _created(data, route, o, price)
        except _ERRORS + (httpx.HTTPError, OSError):
            return _UNKNOWN
        try:
            saved = self.journal.record(claim, "accepted", remote_ref=uid,
                                        evidence=_receipt(claim, uid, oid, codes))
        except sqlite3.IntegrityError:
            # Another operation already owns this provider reference.
            return _UNKNOWN
        return Evidence("pending", uid) if saved.state == "accepted" and saved.remote_ref == uid else _UNKNOWN

    def status(self, route, order):
        o, *_ = _prepare(route, order)
        a = self.journal.get(o.operation_id)
        require(a and a.fingerprint == digest([asdict(route), asdict(o)]), "operation_conflict")
        if not a.remote_ref or not a.evidence:
            return _UNKNOWN
        if a.state == "delivered":
            return Evidence("delivered", a.remote_ref, Decimal(a.price_cap), False,
                            0 if route.game_code else o.quantity)
        if a.state not in ("accepted", "pending"):
            return _UNKNOWN
        try:
            proof, artifact = self._read(route, o, a)
        except _ERRORS + (httpx.HTTPError, OSError):
            return _UNKNOWN
        saved = self.journal.record(a, proof.state, artifact_digest=artifact)
        if saved.state != proof.state or saved.artifact_digest != artifact:
            return _UNKNOWN
        return proof

    def _read(self, r, o, a):
        uid, price = a.remote_ref, Decimal(a.price_cap)
        path = ("/v1/games/orders/" if r.game_code else "/v1/orders/") + uid
        row = self._send(path)["order"]
        _check(row)
        _sku(row, r, o)
        oid = row["order_id" if r.game_code else "id"]
        require(type(oid) is int and oid > 0 and row["order_uid" if r.game_code else "uid"] == uid)
        plain = a.evidence == _receipt(a, uid, oid)
        if r.game_code:
            require(plain and row.get("catalogue", r.catalogue_name) == r.catalogue_name
                    and row["game_code"] == r.game_code and row["denom_id"] == r.catalogue_name
                    and _money(row["price"]) == price == _money(row["unit_price"]) * o.quantity)
        else:
            require(row["description"] == o.operation_id and type(row["total_price"]) is str
                    and amount(row["total_price"]) == price)
        state, refunded = row["status"], row["is_refunded"]
        finished = row.get("completed_at" if r.game_code else "delivered_at")
        require(type(refunded) is bool and row.get("refunded", refunded) is refunded)
        if state != "COMPLETED":
            require(plain and finished is None and not row.get("delivery_items"))
            if state in ("PENDING", "PROCESSING"):
                require(not refunded and row.get("state", "in_progress") == "in_progress")
                return Evidence("pending", uid), None
            require(state == "FAILED" or (not r.game_code and state in ("REFUNDED", "CANCELLED")))
            require(row.get("state", "failed") in ("failed", "cancelled") and (state != "REFUNDED" or refunded))
            # The provider flag does not establish an exact wallet credit.
            return Evidence("unknown", uid, refund_reported=refunded), None
        require(not refunded and row.get("state", "completed") == "completed"
                and _stamp(finished) >= _stamp(row["created_at"]))
        require(not row.get("delivery_items"))
        artifact = None
        if not r.game_code:
            d = self._send(path + "/delivery")
            require(d["order_uid"] == uid and type(d["order_id"]) is int and d["order_id"] == oid
                    and type(d["product_id"]) is int and d["product_id"] == int(r.product_id)
                    and _integer(d["quantity"]) and d["quantity"] == o.quantity
                    and d["status"] == "COMPLETED" and d.get("refunded", False) is False
                    and d.get("is_refunded", False) is False)
            if "card_value" in d or "value_currency" in d:
                _sku(d, r, o)
            codes = _codes(d, o)
            require(plain or a.evidence == _receipt(a, uid, oid, codes))
            artifact = digest([a.fingerprint, codes])
        return Evidence("delivered", uid, price, False, 0 if r.game_code else o.quantity), artifact
