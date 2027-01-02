"""Offline Bulk Epin v1. There is deliberately no POST /orders path."""
from decimal import Decimal
from hashlib import sha256
import json
import re
from urllib.parse import urlencode

from .order_contracts import require, token, amount
from .secondary_models import Quote, Result
from .secondary_contracts import _call

_ROOT = "/api/public/v1"
_KEYS = {"topups": ("category_id", "offer_id"), "giftcards": ("category_id", "card_id"),
         "gamekeys": ("game_id", "key_id"), "steam-gift": ("app_id", "sub_id")}
_CODES = ("giftcards", "gamekeys")
# Only public identifiers supported. New recipient types require review.
_PUBLIC = {"player_id", "account_id", "user_id", "uid", "username", "server", "server_id",
           "zone", "zone_id", "region", "character_id", "role_id"}


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _usd(value):
    require(type(value) in (int, Decimal), "invalid_usd")
    return amount(value)


def _read(transport, path, body=None):
    code, data = _call(transport, "GET" if body is None else "POST", _ROOT + path, body)
    require(code == 200 and data.get("ok") is True and data.get("partial", False) is False
            and data.get("currency", "USD") == "USD", "unavailable")
    return data


def _body(item, order):
    kind, selection, fields = item.kind, item.selection, order.fields
    require(item.provider == order.provider == "bulkepin" and kind in _KEYS
            and item.currency == order.currency == "USD" and token(order.operation_id)
            and 8 <= len(order.operation_id) <= 80 and type(order.quantity) is int
            and 1 <= order.quantity <= (10 if kind in _CODES else 1))
    require(amount(item.unit_price) <= amount(order.unit_cap), "above_cap")
    parent, child = _KEYS[kind]
    require(isinstance(selection, dict) and set(selection) == {parent, child, "region"}
            and all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", v)
                    for v in selection.values())
            and item.source_id == order.source_id == selection[parent] + ":" + selection[child])
    require(isinstance(fields, dict) and isinstance(item.required, tuple)
            and len(fields) == len(item.required) <= 20 and set(fields) == set(item.required)
            and all(isinstance(v, str) and v.isprintable() and v == v.strip() and 0 < len(v) <= 200
                    for v in fields.values()), "requirements")
    params = {parent: selection[parent], child: selection[child]}
    if kind == "topups":
        require(fields and fields.keys() <= _PUBLIC
                and fields.get("region", selection["region"]) == selection["region"])
        params["fields"] = dict(fields)
    elif kind == "steam-gift":
        require(set(fields) == {"invite_url"} and re.fullmatch(
            r"https://s\.team/p/[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)?", fields["invite_url"]))
        params.update(region=selection["region"], **fields)
    else:
        require(not fields)
    return dict(kind=kind, product_key=selection[parent], quantity=order.quantity, params=params)


def _identity(data, body):
    require(isinstance(data, dict) and data.get("kind") == body["kind"]
            and data.get("product_key") == body["product_key"]
            and type(data.get("quantity")) is int and data["quantity"] == body["quantity"]
            and data.get("currency", "USD") == "USD" and data.get("partial", False) is False
            and data.get("available", True) is True and data.get("params", body["params"]) == body["params"])


def _fingerprint(item, order, body):
    return _digest([body, item.selection, order.operation_id, order.currency,
                    str(order.unit_cap), str(item.unit_price)])


def quote(item, order, transport):
    body = _body(item, order)
    kind, key = item.kind, body["product_key"]
    parent, child = _KEYS[kind]
    data = _read(transport, "/offers?" + urlencode(dict(kind=kind, id=key)))
    require(data.get("kind") == kind and data.get(parent, key) == key
            and isinstance(data.get("offers"), list))
    matches = [row for row in data["offers"] if isinstance(row, dict)
               and row.get(child) == item.selection[child] and row.get("region") == item.selection["region"]]
    require(len(matches) == 1, "offer_mismatch")
    row = matches[0]
    require(row.get(parent, key) == key and row.get("available", True) is True
            and row.get("currency", "USD") == "USD" and _usd(row.get("price_usd")) == amount(item.unit_price))
    require(data.get("region", item.selection["region"]) == item.selection["region"])
    ui = row.get("ui", {})
    require(isinstance(ui, dict))
    if kind == "topups":
        require(isinstance(ui.get("fields"), list))
        keys = set()
        for field in ui["fields"]:
            require(isinstance(field, dict) and isinstance(field.get("key"), str)
                    and field["key"] in _PUBLIC and field["key"] not in keys
                    and field.get("type") == "text" and type(field.get("required")) is bool
                    and (not field["required"] or field["key"] in order.fields), "requirements")
            keys.add(field["key"])
        require(order.fields.keys() <= keys, "requirements")
    else:
        require(not ui.get("fields"))
    root = data.get("ui", {})
    require(isinstance(root, dict))
    for fields in (root.get("fields", []), data.get("fields", [])):
        require(isinstance(fields, list) and all(
            isinstance(field, dict) and field in ui.get("fields", []) for field in fields
        ), "conflicting_schema")
    result = _read(transport, "/quote", body).get("quote")
    _identity(result, body)
    unit, total = _usd(result.get("unit_price_usd")), _usd(result.get("total_usd"))
    require(not result.get("error") and unit == amount(item.unit_price) <= amount(order.unit_cap)
            and total == unit * order.quantity and result.get("can_pay") is True
            and _usd(result.get("balance")) >= total, "quote_mismatch")
    return Quote("bulkepin", order.source_id, order.operation_id, total, "USD",
                 _fingerprint(item, order, body))


def bind_existing(item, order, journal, *, archived_body, http_status, receipt):
    """Import trusted server archives of a prior attempt. Never accept buyer-provided IDs.

    Only the first claim may bind a new 201. A lost reply or duplicate leaves
    the operation permanently unknown (no equality guarantee for duplicates).
    """
    body = _body(item, order)
    require(journal.scope[-1] == "bulkepin" and isinstance(archived_body, dict)
            and type(archived_body.get("quantity")) is int
            and archived_body == dict(body, idempotency_key=order.operation_id))
    fingerprint = _fingerprint(item, order, body)
    entry, won = journal.claim(order.operation_id, fingerprint, str(order.unit_cap))
    if not won or http_status != 201 or not isinstance(receipt, dict):
        return entry
    remote = receipt.get("order")
    if (receipt.get("ok") is not True or receipt.get("duplicate") is not False
            or receipt.get("partial", False) is not False or receipt.get("currency", "USD") != "USD"
            or receipt.get("idempotency_key", order.operation_id) != order.operation_id
            or receipt.get("error") or not isinstance(remote, dict) or not token(remote.get("id"))
            or remote.get("params", body["params"]) != body["params"]
            or remote.get("status") not in ("pending", "processing", "completed")
            or remote.get("error") or remote.get("kind") != item.kind or remote.get("product_key", body["product_key"]) != body["product_key"]
            or type(remote.get("quantity")) is not int or remote["quantity"] != order.quantity
            or remote.get("currency", "USD") != "USD" or remote.get("partial", False) is not False
            or remote.get("idempotency_key", order.operation_id) != order.operation_id):
        return entry
    try:
        if _usd(remote.get("total_usd")) != amount(item.unit_price) * order.quantity:
            return entry
    except ValueError:
        return entry
    return journal.record(entry, "accepted", remote_ref=remote["id"])


def _wallet(transport, ref, total, refunded):
    # Require a complete snapshot. No inference across shifting pages.
    page = _read(transport, "/transactions?limit=100&offset=0")
    rows = page.get("transactions")
    require(isinstance(rows, list) and type(page.get("offset")) is int and page["offset"] == 0 and type(page.get("total")) is int
            and page["total"] == len(rows) <= 100)
    expected = {"purchase": -total}
    if refunded:
        expected["refund"] = total
    evidence = {}
    for row in rows:
        require(isinstance(row, dict) and "order_id" in row and (row["order_id"] is None or token(row["order_id"])))
        if row["order_id"] != ref:
            continue
        kind = row.get("kind")
        require(isinstance(kind, str) and kind in expected and kind not in evidence
                and token(row.get("id")) and row["id"] not in evidence.values()
                and type(row.get("amount_usd")) in (int, Decimal) and row["amount_usd"] == expected[kind]
                and row.get("currency", "USD") == "USD")
        evidence[kind] = row["id"]
    require(evidence.keys() == expected.keys())
    return evidence


def _observe(body, order, transport, ref, total):
    data = _read(transport, "/orders/" + ref).get("order")
    _identity(data, body)
    require(data.get("id") == ref and data.get("params") == body["params"]
            and data.get("idempotency_key", order.operation_id) == order.operation_id
            and _usd(data.get("total_usd")) == total and "delivery" in data and "error" in data)
    status, codes = data.get("status"), data.get("codes")
    require(isinstance(codes, list) and data["delivery"] in (None, {}, []))
    if status in ("processing", "pending"):
        require(not codes and not data.get("error"))
        return "pending", None, ()
    if status == "refunded":
        require(not codes and data.get("delivery_status") in (None, "refunded"))
    else:
        require(status == "completed" and not data.get("error")
                and data.get("delivery_status", "completed") == "completed"
                and token(data.get("provider_order_id")))
        if body["kind"] in _CODES:
            require(len(codes) == order.quantity and all(
                isinstance(c, str) and c.isprintable() and c.strip() == c and 0 < len(c) <= 500
                for c in codes) and len(set(codes)) == len(codes))
        else:
            require(not codes)
    wallet = _wallet(transport, ref, total, status == "refunded")
    return ("refunded" if status == "refunded" else "delivered",
            _digest([ref, data.get("provider_order_id"), wallet, str(total)]), tuple(codes))


def reconcile(item, order, transport, journal, *, reference, release=False):
    """Return (Result, codes). Release is explicit, atomic and at most once."""
    body = _body(item, order)
    unknown = Result("unknown"), ()
    require(journal.scope[-1] == "bulkepin" and token(reference))
    entry = journal.get(order.operation_id)
    if not entry or entry.remote_ref != reference or entry.fingerprint != _fingerprint(item, order, body):
        return unknown
    if entry.final and (release is not True or entry.claimed or not entry.artifact_digest):
        return Result(entry.state, reference), ()
    try:
        state, evidence, codes = _observe(body, order, transport, reference, amount(item.unit_price) * order.quantity)
    except ValueError:
        return unknown
    artifact = _digest(codes) if codes else None
    saved = journal.record(entry, state, evidence=evidence, artifact_digest=artifact)
    if (saved.state, saved.evidence, saved.artifact_digest) != (state, evidence, artifact):
        return unknown
    if codes and release is True and journal.claim_artifact(saved, artifact):
        return Result(state, reference), codes
    return Result(state, reference), ()
