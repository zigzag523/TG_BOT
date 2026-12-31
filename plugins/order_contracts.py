"""Offline order contracts. No registry, credentials, HTTP client or automatic retries."""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import re
from uuid import UUID

import httpx


@dataclass(frozen=True)
class Item:
    provider: str
    source_id: str
    unit_price: str
    currency: str
    required: tuple[str, ...]  # trusted provider schema, explicitly empty for codes
    yupay_kind: str = ""
    product: str = ""
    variant: str = ""
    country: str = ""


@dataclass(frozen=True)
class Order:
    provider: str
    source_id: str
    operation_id: str
    unit_cap: str
    currency: str
    fields: dict[str, str]
    quantity: int = 1


@dataclass(frozen=True)
class Result:
    state: str
    reference: str = ""
    partial: bool = False


def require(ok, reason="invalid_order"):
    if not ok:
        raise ValueError(reason)


def token(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)


def amount(value):
    require(type(value) in (str, int, Decimal)
            and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", str(value))
            and Decimal(value) > 0, "invalid_price")
    return Decimal(value)


def number(value):
    result = float(amount(value))
    require(Decimal(str(result)) == Decimal(value), "price_precision")
    return result


def numeric_id(value):
    require(isinstance(value, str) and re.fullmatch("[1-9][0-9]{0,17}", value))
    return int(value)


def _mock(transport, method, path, body=None, headers=None):
    require(type(transport) is httpx.MockTransport, "mock_only")
    request = httpx.Request(method, "https://mock.invalid" + path, json=body, headers=headers)
    try:
        response = transport.handle_request(request)
        data = response.json(parse_float=Decimal)
        if (response.is_success and isinstance(data, dict) and not data.get("error")
                and data.get("success", True) is True and data.get("ok", True) is True):
            return data
    except (httpx.HTTPError, ValueError, TimeoutError):
        pass
    return {}


def _yupay(item, order, transport):
    require(order.quantity == 1 and str(UUID(item.source_id)) == item.source_id)
    require(item.currency == "USD")
    kind = item.yupay_kind
    require(kind in ("topups", "vouchers") and (kind == "topups") == bool(item.required))
    body = dict(order_id=order.operation_id, sku_id=item.source_id, max_price=order.unit_cap)
    if item.required:
        body["fields"] = order.fields
    return _mock(transport, "POST", f"/merchant/v2/{kind}/orders", body)


def _shop2topup(item, order, transport):
    require(str(UUID(order.operation_id)) == order.operation_id.lower())
    return _mock(transport, "POST", "/api/endpoints/v1/orders/create",
                dict(order_id=order.operation_id, sub_category_id=numeric_id(item.source_id),
                     quantity=order.quantity, requirements=order.fields,
                     expected_unit_price=order.unit_cap))


def _ogpixelpay(item, order, transport):
    slug, _, package = item.source_id.partition(":")
    require(token(slug) and token(package) and item.currency == "RUB")
    require(len(order.operation_id) <= 80 and set(order.fields) <= {"playerId", "server", "zone"})
    if order.fields:
        require("playerId" in order.fields)
        check = dict(gameSlug=slug, pkgId=package, playerId=order.fields["playerId"])
        if "zone" in order.fields:
            check["zoneId"] = order.fields["zone"]
        validation = _mock(transport, "POST", "/api/v1/wholesale/validate", check)
        require(all(validation.get(k) is True for k in ("ok", "supported", "valid")), "player_unverified")
    return _mock(transport, "POST", "/api/v1/wholesale/orders",
                dict(gameSlug=slug, pkgId=package, qty=order.quantity,
                     maxPriceRub=number(order.unit_cap), **order.fields),
                {"Idempotency-Key": order.operation_id})


def _gamesdrop(item, order, transport):
    group = numeric_id(item.source_id)
    require(group != 999 and item.product and item.variant and re.fullmatch("[A-Z]{2}", item.country))
    require(set(order.fields) <= {"gameUserId", "gameServerId"})
    body = dict(offerId=group, quantity=order.quantity, countryCode=item.country, keyFormat="text")
    q = _mock(transport, "POST", "/api/v1/offers/find-one", body)
    require(all(type(q.get(k)) is int and q[k] == v for k, v in
                (("offerId", group), ("offerGroupId", group), ("quantity", order.quantity)))
            and q.get("productName") == item.product and q.get("offerName") == item.variant
            and q.get("currency") == item.currency and q.get("selectedKeyFormat") == "text"
            and type(q.get("productOfferId")) is int and q["productOfferId"] > 0
            and q.get("countryCompatibility") == "allowed"
            and isinstance(q.get("excludedCountryCodes"), list)
            and item.country not in q["excludedCountryCodes"], "quote_mismatch")
    require(q.get("isRequiredGameUserId") is ("gameUserId" in order.fields)
            and q.get("isRequiredGameServerId") is ("gameServerId" in order.fields),
            "quote_requirements")
    require(all(q.get(k) is True for k in ("canFulfillQuantity", "isPriceFresh", "isSettlementCompatible"))
            and isinstance(q.get("quoteExpiresAt"), str), "quote_unavailable")
    expiry = datetime.fromisoformat(q["quoteExpiresAt"].replace("Z", "+00:00"))
    require(expiry.tzinfo and expiry > datetime.now(timezone.utc), "expired_quote")
    price = amount(q.get("unitPrice"))
    require(price == amount(q.get("price")) <= amount(order.unit_cap)
            and amount(q.get("totalPrice")) == price * order.quantity, "quote_price")
    if order.fields:
        body["customer"] = order.fields
    body.update(price=number(price), productOfferId=q["productOfferId"], transactionId=order.operation_id)
    return _mock(transport, "POST", "/api/v1/offers/create-order", body)


_CREATE = {"yupay_reseller": _yupay, "shop2topup": _shop2topup, "ogpixelpay": _ogpixelpay, "gamesdrop": _gamesdrop}


def _normalize(order, data, *, creating, reference=""):
    """Discard raw responses (including delivery artifacts). Never infer refunds from cancellation."""
    unknown = Result("unknown")
    key = order.operation_id
    provider = order.provider
    if provider == "shop2topup":
        for _ in range(2 if creating else 1):
            if data.get("success") is not True or not isinstance(data.get("data"), dict) or data.get("error"):
                return unknown
            data = data["data"]
    status = data.get("status")
    if not isinstance(status, str) or data.get("error"):
        return unknown
    if data.get("currency", order.currency) != order.currency:
        return unknown
    try:
        cap = amount(order.unit_cap)
        if provider == "yupay_reseller" and "price_usd" in data and amount(data["price_usd"]) > cap:
            return unknown
        if provider == "shop2topup" and "charged_amount" in data:
            if amount(data["charged_amount"]) > cap * order.quantity:
                return unknown
        if provider == "gamesdrop" and "price" in data and amount(data["price"]) > cap:
            return unknown
    except ValueError:
        return unknown
    if provider == "yupay_reseller":
        if data.get("order_id") != key or data.get("sku_id") != order.source_id:
            return unknown
        reason = data.get("failure_reason")
        if status == "failed" and reason == "fulfillment_failed_refunded":
            return Result("refunded", key)
        if status == "fulfilling" and reason in (None, "fulfillment_failed", "fulfillment_delayed"):
            return Result("pending", key)
        if reason is not None or (status == "delivered" and "failure_reason" not in data):
            return unknown
        states = {"paid": "accepted", "delivered": "delivered"}
    elif provider == "shop2topup":
        if (data.get("order_id") != key or data.get("quantity", order.quantity) != order.quantity
                or str(data.get("sub_category_id", order.source_id)) != order.source_id):
            return unknown
        if status == "partial":
            return Result("unknown", key, partial=True)
        states = {"pending": "pending", "completed": "delivered", "refunded": "refunded"}
    elif provider == "ogpixelpay":
        key = data.get("id")
        if not token(key) or (not creating and key != reference):
            return unknown
        states = {"new": "accepted", "processing": "pending", "done": "delivered"}
    elif provider == "gamesdrop":
        if (data.get("transactionId") != key or type(data.get("offerGroupId")) is not int
                or str(data["offerGroupId"]) != order.source_id
                or str(data.get("offerId", order.source_id)) != order.source_id
                or data.get("count", order.quantity) != order.quantity):
            return unknown
        states = {"SUBMITTED": "accepted", "PROCESSING": "pending", "COMPLETED": "delivered",
                  "DELIVERED": "delivered", "REFUND": "refunded"}
    else:
        return unknown
    return Result(states.get(status, "unknown"), key)


def create(item: Item, order: Order, transport: httpx.MockTransport) -> Result:
    require(item.provider in _CREATE and item.provider == order.provider
            and item.source_id == order.source_id and item.currency == order.currency
            and re.fullmatch("[A-Z]{3}", item.currency), "sku_or_currency_mismatch")
    require(token(order.operation_id) and type(order.quantity) is int
            and 1 <= order.quantity <= (300 if item.provider == "gamesdrop" else 100))
    require(isinstance(item.required, tuple) and isinstance(order.fields, dict)
            and all(token(k) for k in item.required) and set(order.fields) == set(item.required)
            and all(isinstance(v, str) and v.strip() for v in order.fields.values()), "requirements")
    require(isinstance(order.unit_cap, str) and amount(item.unit_price) <= amount(order.unit_cap), "above_cap")
    return _normalize(order, _CREATE[item.provider](item, order, transport), creating=True)


def poll(order: Order, transport: httpx.MockTransport, *, reference="") -> Result:
    """Status only, including after a lost response. Never call create here."""
    key = order.operation_id
    require(token(key))
    if order.provider == "yupay_reseller":
        data = _mock(transport, "GET", "/merchant/v2/orders/" + key)
    elif order.provider == "shop2topup":
        require(str(UUID(key)) == key.lower())
        data = _mock(transport, "GET", "/api/endpoints/v1/orders/" + key)
    elif order.provider == "ogpixelpay":
        require(token(reference), "missing_provider_id")
        data = _mock(transport, "GET", "/api/v1/wholesale/orders?id=" + reference)
    elif order.provider == "gamesdrop":
        data = _mock(transport, "POST", "/api/v1/offers/order-status", {"transactionId": key})
    else:
        raise ValueError("unsupported_provider")
    return _normalize(order, data, creating=False, reference=reference)
