"""Manual simulation only. No client, network, registry or credential handling."""
from datetime import datetime, timezone
from decimal import Decimal
import json
import re

import httpx

from .secondary_models import Item, Order, Quote, Result

_ROOT = {"gtd": "/api/v1", "bulkepin": "/api/public/v1"}
_SERVICES = {
    "steam-topup": ({"currency", "amount"}, {"steam_login"}),
    "steam-gifts": ({"app_id", "sub_id", "region"}, {"invite_url"}),
    "game-keys": ({"offer_id"}, set()),
    "telegram-stars": ({"catalog_id", "quantity"}, {"telegram_username"}),
    "telegram-premium": ({"catalog_id", "quantity"}, {"telegram_username"}),
}
_BULK = {"topups", "giftcards", "game_keys", "steam_topup", "steam_gifts",
         "telegram_stars", "telegram_premium", "manual"}


def _require(ok, reason="invalid_order"):
    if not ok:
        raise ValueError(reason)


def _money(value):
    _require(type(value) in (str, int, Decimal)
             and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", str(value))
             and Decimal(value) > 0, "invalid_price")
    return Decimal(value)


def _text(value):
    return isinstance(value, str) and value.strip() and len(value.encode()) <= 500


def _id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value)


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "ambiguous_response")
    return obj


def _call(transport, method, path, body=None):
    _require(type(transport) is httpx.MockTransport, "mock_only")
    request = httpx.Request(method, "https://mock.invalid" + path, json=body)
    try:
        response = transport.handle_request(request)
        data = response.json(parse_float=Decimal, object_pairs_hook=_unique)
        if (response.is_success and isinstance(data, dict) and not data.get("error")
                and data.get("success", True) is True and data.get("ok", True) is True):
            return response.status_code, data
    except (httpx.HTTPError, TimeoutError, ValueError):
        pass
    return 0, {}


def _path(item):
    root = _ROOT[item.provider]
    if item.provider == "gtd" and item.kind in _SERVICES:
        return root + "/services/" + item.kind
    return root


def _body(item, order):
    _require(item.provider in _ROOT and item.provider == order.provider
             and _id(item.source_id) and item.source_id == order.source_id
             and item.currency == order.currency and isinstance(item.currency, str)
             and re.fullmatch("[A-Z]{3,4}", item.currency))
    _require(_id(order.operation_id) and 8 <= len(order.operation_id) <= 80
             and type(order.quantity) is int and order.quantity == 1)
    _require(_money(item.unit_price) <= _money(order.unit_cap), "above_cap")
    fields = order.fields
    _require(isinstance(item.required, tuple) and isinstance(fields, dict)
             and len(fields) == len(item.required) <= 20 and set(fields) == set(item.required)
             and all(_id(k) and _text(v) for k, v in fields.items()), "requirements")
    selection = item.selection
    _require(isinstance(selection, dict) and selection
             and all(_id(k) and (_text(v) or type(v) is int and v > 0)
                     for k, v in selection.items()))
    if item.provider == "gtd":
        _require(item.currency == "USDT", "invalid_currency")
        common = dict(client_ref=order.operation_id, fields=fields)
        if item.kind in ("topups", "giftcards"):
            _require(set(selection) == {"product", "variant"} and all(
                isinstance(v, str) and re.fullmatch(r"[0-9a-f]{24}", v) for v in selection.values())
                     and bool(fields) == (item.kind == "topups"))
            return dict(**common, **selection)
        _require(item.kind in _SERVICES)
        keys, required = _SERVICES[item.kind]
        _require(set(selection) == keys and set(fields) == required)
        for key, value in selection.items():
            if key == "amount":
                _money(value)
            elif key == "currency":
                _require(isinstance(value, str) and re.fullmatch("[A-Z]{3}", value))
            elif key == "region":
                _require(_id(value))
            else:
                _require(type(value) is int)
        return dict(**common, selection=selection)

    _require(item.kind in _BULK and order.currency == "USD")
    _require(not (selection.keys() & (fields.keys() | {"fields", "idempotency_key"})))
    params = dict(selection)
    if item.kind == "topups":
        _require(selection.get("category_id") == order.source_id and _id(selection.get("offer_id")) and fields)
        params["fields"] = fields
    else:
        if item.kind == "telegram_stars":
            count = selection.get("quantity")
            _require(type(count) is int and 50 <= count <= 10000)
        if item.kind not in ("giftcards", "game_keys", "manual"):
            _require(fields)
        params.update(fields)
    return dict(kind=item.kind, product_key=order.source_id, quantity=order.quantity, params=params)


def _snapshot(item, body):
    return json.dumps([item.kind, body], sort_keys=True, separators=(",", ":"))


def _check(q, order):
    _require((q.provider, q.source_id, q.client_ref, q.currency) ==
             (order.provider, order.source_id, order.operation_id, order.currency)
             and _money(q.total) <= _money(order.unit_cap) * order.quantity, "quote_mismatch")
    if order.provider == "gtd":
        _require(isinstance(q.token, str) and re.fullmatch("[A-Za-z0-9_-]{64}", q.token)
                 and isinstance(q.cancellation_policy, str) and q.cancellation_policy.strip()
                 and isinstance(q.expires_at, datetime) and q.expires_at.tzinfo
                 and q.expires_at > datetime.now(timezone.utc), "invalid_or_expired_quote")


def quote(item: Item, order: Order, transport: httpx.MockTransport) -> Quote:
    body = _body(item, order)
    code, reply = _call(transport, "POST", _path(item) + "/quote", body)
    data = reply.get("data") if item.provider == "gtd" else reply
    _require(code == 200 and isinstance(data, dict) and not data.get("error")
             and data.get("client_ref", order.operation_id) == order.operation_id
             and data.get("available", True) is True, "quote_unavailable")
    extra = {}
    if item.provider == "gtd":
        _require(reply.get("success") is True and isinstance(data.get("expires_at"), str))
        extra = dict(token=data.get("quote"), cancellation_policy=data.get("cancellation_policy"),
                     expires_at=datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")))
    result = Quote(order.provider, order.source_id, order.operation_id, _money(data.get("total")),
                   data.get("currency"), _snapshot(item, body), **extra)
    _check(result, order)
    return result


def _reference(value):
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and re.fullmatch("[A-Za-z0-9_-]{1,128}", value):
        return value
    return ""


def _gtd_paid_total(data):
    label = data.get("total_label")
    match = re.fullmatch(r"([0-9]{1,12}(?:\.[0-9]{1,12})?) USDT", label) if isinstance(label, str) else None
    _require(match, "invalid_total")
    paid = _money(match[1])
    _require("total" not in data or _money(data["total"]) == paid, "invalid_total")
    return paid


def _normalize(order, response, *, reference="", kind="", revealed=False):
    code, reply = response
    creating = not reference
    unknown = Result("unknown", reference)
    gtd = order.provider == "gtd"
    if gtd:
        data = reply.get("data")
        if reply.get("success") is not True or not isinstance(data, dict) or data.get("error"):
            return unknown
        key = _reference(data.get("order_id" if creating else "id"))
        identity = "client_ref"
    else:
        if creating and not ((code == 201 and reply.get("duplicate", False) is False)
                             or (code == 200 and reply.get("duplicate") is True)):
            return unknown
        data = reply
        key = _reference(data.get("id"))
        identity = "idempotency_key"
        if creating and data.get(identity) != order.operation_id:
            return unknown
    if (not key or (reference and key != reference)
            or data.get(identity, order.operation_id) != order.operation_id
            or data.get("product_key", order.source_id) != order.source_id):
        return unknown
    unknown = Result("unknown", key)
    if (data.get("currency", order.currency) != order.currency
            or data.get("partial", False) is not False
            or reply.get("partial", False) is not False
            or data.get("delivery_status") == "partial"
            or type(data.get("quantity", 1)) is not int or data.get("quantity", 1) != 1):
        return unknown
    try:
        if "total" in data and _money(data["total"]) > _money(order.unit_cap) * order.quantity:
            return unknown
    except ValueError:
        return unknown
    status = data.get("status")
    if not isinstance(status, str):
        return unknown
    states = {"processing": "pending", "completed": "delivered", "refunded": "refunded"}
    if gtd:
        debit = data.get("wallet_debited")
        supplier_ref = _reference(data.get("reference"))
        if type(debit) is not bool or not supplier_ref:
            return unknown
        if creating:
            # An accepted confirmation is not evidence of delivery or refund.
            state = "pending" if status in ("processing", "completed", "refund_pending") else "unknown"
        else:
            try:
                if _gtd_paid_total(data) > _money(order.unit_cap):
                    return unknown
            except ValueError:
                return unknown
            if status in ("processing", "refund_pending"):
                state = "pending"
            elif status == "refunded":
                # GTD documents refunded as credited, not just failed.
                state = "refunded" if data.get("delivery_status") != "completed" and not data.get("codes") else "unknown"
            elif status == "completed" and debit and data.get("delivery_status") == "completed":
                if kind in ("giftcards", "game-keys"):
                    codes = data.get("codes")
                    state = "delivered" if (
                        revealed and data.get("can_reveal") is True and isinstance(codes, list)
                        and bool(codes) and all(
                            isinstance(code, dict) and _text(code.get("label")) and _text(code.get("value"))
                            for code in codes
                        )
                    ) else "unknown"
                else:
                    state = "delivered" if kind in ("topups", "steam-topup", "steam-gifts",
                                                     "telegram-stars", "telegram-premium") else "unknown"
            else:
                state = "unknown"
        return Result(state, key, supplier_reference=supplier_ref, wallet_debited=debit)
    states["pending"] = "pending"
    return Result(states.get(status, "unknown"), key)


def create(item: Item, order: Order, transport: httpx.MockTransport, *,
           reviewed: Quote, manual_confirmation: bool = False) -> Result:
    """Only simulate explicit manual acceptance of this quote and its terms."""
    _require(manual_confirmation is True, "manual_only")
    body = _body(item, order)
    _require(reviewed.request == _snapshot(item, body), "quote_mismatch")
    _check(reviewed, order)
    if order.provider == "gtd":
        body = {"quote": reviewed.token, "confirmed": True}
        route = "/order-create"
    else:
        body["idempotency_key"] = order.operation_id
        route = "/orders"
    return _normalize(order, _call(transport, "POST", _path(item) + route, body))


def poll(order: Order, transport: httpx.MockTransport, *, reference: str, kind: str = "") -> Result:
    """For GTD services supply the same service kind used for quote and create."""
    _require(isinstance(reference, str) and _reference(reference) and order.provider in _ROOT)
    root = _ROOT[order.provider]
    if order.provider == "gtd":
        _require(kind in ("", "topups", "giftcards") or kind in _SERVICES)
        if kind in _SERVICES:
            root += "/services/" + kind
        body = {"order_id": int(reference) if reference.isdigit() else reference, "reveal": False}
        response = _call(transport, "POST", root + "/order-status", body)
        result = _normalize(order, response, reference=reference, kind=kind)
        data = response[1].get("data", {})
        # Only a correlated completed code order may be inspected in this local fixture.
        if (kind in ("giftcards", "game-keys") and result.reference == reference
                and result.supplier_reference and isinstance(data, dict)
                and data.get("status") == "completed" and data.get("delivery_status") == "completed"
                and data.get("can_reveal") is True and result.wallet_debited is True):
            body["reveal"] = True
            receipt_response = _call(transport, "POST", root + "/order-status", body)
            revealed = _normalize(order, receipt_response, reference=reference, kind=kind, revealed=True)
            # This is one receipt observation, not a new order or a refund.
            if revealed.state != "delivered" or revealed.supplier_reference != result.supplier_reference:
                return Result("unknown", reference)
            try:
                if _gtd_paid_total(data) != _gtd_paid_total(receipt_response[1]["data"]):
                    return Result("unknown", reference)
            except (ValueError, KeyError, TypeError):
                return Result("unknown", reference)
            return revealed
        return result
    else:
        response = _call(transport, "GET", root + "/orders/" + reference)
    return _normalize(order, response, reference=reference)
