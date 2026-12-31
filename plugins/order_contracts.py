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
    require(q.get("isReturnDataForCustomer") is (not order.fields)
            and q.get("isRequiredGameUserId") is ("gameUserId" in order.fields)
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


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _single(value):
    return type(value) is int and value == 1


def _yupay_state(order, data, creating):
    status = data.get("status")
    reason = data.get("failure_reason")
    if status == "paid" and reason is None:
        return "accepted"
    if status == "fulfilling" and reason in (None, "fulfillment_failed", "fulfillment_delayed"):
        return "pending"
    # Require the full order read. Webhooks and create acknowledgements are insufficient.
    require(not creating and order.currency == "USD" and "failure_reason" in data)
    paid = amount(data.get("price_usd"))
    require(paid <= amount(order.unit_cap) and _text(data.get("paid_at")))
    refund = data.get("refunded_usd")
    if status == "failed" and reason == "fulfillment_failed_refunded":
        require(not data.get("delivered_at") and not data.get("delivery") and amount(refund) == paid)
        return "refunded"
    require(status == "delivered" and reason is None and _text(data.get("delivered_at"))
            and isinstance(refund, str) and re.fullmatch(r"0(?:\.0+)?", refund))
    if order.fields:
        require(data.get("fields") == order.fields)
    else:
        delivery = data.get("delivery")
        require(isinstance(delivery, dict) and delivery.get("artifact_kind") == "voucher_code"
                and _text(delivery.get("delivered_at")))
        artifact = delivery.get("artifact")
        require(isinstance(artifact, dict) and ("code" in artifact) != ("codes" in artifact))
        codes = [artifact["code"]] if "code" in artifact else artifact["codes"]
        require(isinstance(codes, list) and len(codes) == 1 and _text(codes[0]))
    return "delivered"


def _shop_state(order, data, creating):
    if data.get("status") == "pending":
        return "pending"
    # The public example lacks a SKU echo. Only stronger fixtures can prove execution.
    require(not creating and data.get("status") == "completed" and _single(data.get("quantity"))
            and data.get("sub_category_id") == numeric_id(order.source_id)
            and data.get("currency") == order.currency and _text(data.get("completed_at")))
    rows = data.get("sub_transactions")
    require(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict))
    child = rows[0]
    require(set(order.fields) == {"player_id"})
    player = order.fields.get("player_id")
    require(_text(player) and data.get("player_id") == child.get("player_id") == player
            and _single(child.get("id")) and child.get("status") == "completed"
            and _text(child.get("completed_at"))
            and amount(child.get("amount")) == amount(data.get("charged_amount")) <= amount(order.unit_cap))
    summary = data.get("sub_transaction_summary")
    require(isinstance(summary, dict) and _single(summary.get("total")) and _single(summary.get("completed"))
            and all(type(summary.get(k)) is int and summary[k] == 0
                    for k in ("pending", "refunded", "failed", "processing", "retrying")))
    return "delivered"


def _games_state(order, data):
    # Even a COMPLETED batch may contain PROCESSING children. No ledger in these fixtures.
    bulk = {"bulkOrder", "batchId", "totalRequested", "completedOrders", "failedOrders",
            "chargedTotal", "orders", "errors", "keys", "keyCount", "subOrders", "suborders"}
    require(not bulk.intersection(data) and _single(data.get("count"))
            and type(data.get("orderId")) is int and data["orderId"] > 0
            and type(data.get("offerGroupId")) is int and data["offerGroupId"] == numeric_id(order.source_id)
            and ("offerId" not in data or (type(data["offerId"]) is int
                                           and data["offerId"] == data["offerGroupId"])))
    if "price" in data:
        require(amount(data["price"]) <= amount(order.unit_cap))
    status = data.get("status")
    if status in ("SUBMITTED", "PROCESSING"):
        return "accepted" if status == "SUBMITTED" else "pending"
    require(status in ("COMPLETED", "DELIVERED") and data.get("currency") == order.currency
            and amount(data.get("price")) <= amount(order.unit_cap))
    if order.fields:
        require(data.get("isReturnDataForCustomer") is False and data.get("customer") == order.fields)
    else:
        require(data.get("isReturnDataForCustomer") is True and data.get("selectedKeyFormat") == "text"
                and _text(data.get("key")))
    return "delivered"


def _normalize(order, data, *, creating, reference=""):
    """Return only correlated state and reference, never delivery material."""
    key = order.operation_id
    try:
        require(_single(order.quantity))
        if order.provider == "shop2topup":
            for _ in range(2 if creating else 1):
                require(data.get("success") is True and isinstance(data.get("data"), dict)
                        and not data.get("error"))
                data = data["data"]
        require(not data.get("error") and data.get("success", True) is True
                and data.get("currency", order.currency) == order.currency
                and _single(data.get("quantity", 1)))
        if order.provider == "yupay_reseller":
            require(data.get("order_id") == key and data.get("sku_id") == order.source_id)
            if "price_usd" in data:
                require(amount(data["price_usd"]) <= amount(order.unit_cap))
            state = _yupay_state(order, data, creating)
        elif order.provider == "shop2topup":
            require(data.get("order_id") == key)
            if "sub_category_id" in data:
                require(type(data["sub_category_id"]) is int and data["sub_category_id"] == numeric_id(order.source_id))
            if data.get("status") == "partial":
                return Result("unknown", key, partial=True)
            if "charged_amount" in data:
                require(amount(data["charged_amount"]) <= amount(order.unit_cap))
            state = _shop_state(order, data, creating)
        elif order.provider == "ogpixelpay":
            key = data.get("id")
            require(token(key) and (creating or key == reference)
                    and token(data.get("gameSlug")) and token(data.get("pkgId"))
                    and data["gameSlug"] + ":" + data["pkgId"] == order.source_id
                    and _single(data.get("qty")))
            # No documented execution evidence or refund reconciliation.
            state = {"new": "accepted", "processing": "pending"}.get(data.get("status"), "unknown")
        elif order.provider == "gamesdrop":
            require(data.get("transactionId") == key)
            state = _games_state(order, data)
        else:
            return Result("unknown")
        return Result(state, key)
    except (ValueError, TypeError):
        return Result("unknown")


def create(item: Item, order: Order, transport: httpx.MockTransport) -> Result:
    require(item.provider in _CREATE and item.provider == order.provider
            and item.source_id == order.source_id and item.currency == order.currency
            and re.fullmatch("[A-Z]{3}", item.currency), "sku_or_currency_mismatch")
    require(token(order.operation_id) and _single(order.quantity))
    require(isinstance(item.required, tuple) and isinstance(order.fields, dict)
            and all(token(k) for k in item.required) and set(order.fields) == set(item.required)
            and all(isinstance(v, str) and v.strip() for v in order.fields.values()), "requirements")
    require(isinstance(order.unit_cap, str) and amount(item.unit_price) <= amount(order.unit_cap), "above_cap")
    return _normalize(order, _CREATE[item.provider](item, order, transport), creating=True)


def poll(order: Order, transport: httpx.MockTransport, *, reference="") -> Result:
    """Status only, including after a lost response. Never call create here."""
    key = order.operation_id
    require(token(key) and _single(order.quantity))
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
