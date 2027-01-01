"""Response evidence from Merchant v2 public OpenAPI, not fixture-only echoes.

No transport, account activation, or order submission. Use a durable local
intent/claim before sending any order. `price_usd` commits the USD currency;
V2OrderOut/StatusOut do not echo the submitted recipient fields.
Source: https://api.yupay.uz/merchant/openapi-v2.json (v2.0, checked 2027-01-01).
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import re
from uuid import UUID

from plugins.order_contracts import require, token
from plugins.order_journal import digest


def usd(value, *, allow_zero=False, cents=True):
    require(type(value) is str and bool(re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", value)), "invalid_usd")
    result = Decimal(value)
    require(result >= 0 if allow_zero else result > 0, "invalid_usd")
    # Accept documented strings with trailing zeroes, never round a charge.
    if cents:
        require(result == result.quantize(Decimal("0.01")), "unsupported_precision")
    return result


def stamp(value):
    require(type(value) is str and len(value) <= 64, "timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(result.tzinfo is not None, "timestamp")
    return result.astimezone(timezone.utc)


@dataclass(frozen=True)
class Request:
    operation: str
    sku: str
    section: str
    cap: str
    recipient: tuple[tuple[str, str], ...] = ()

    def validate(self):
        require(token(self.operation) and str(UUID(self.sku)) == self.sku, "identity")
        require(self.section in ("topups", "vouchers"), "section")
        usd(self.cap)
        require(type(self.recipient) is tuple and tuple(sorted(self.recipient)) == self.recipient
                and len(dict(self.recipient)) == len(self.recipient), "recipient")
        if self.section == "topups":
            require("player_id" in dict(self.recipient), "recipient")
            require(all(k in ("player_id", "server_id") and type(v) is str and bool(re.fullmatch(r"[0-9]{1,64}", v))
                        for k, v in self.recipient), "recipient")
        else:
            require(not self.recipient, "voucher_recipient")

    def body(self):
        self.validate()
        data = {"order_id": self.operation, "sku_id": self.sku, "max_price": format(usd(self.cap), ".2f")}
        if self.section == "topups":
            data["fields"] = dict(self.recipient)
        return data


@dataclass(frozen=True)
class Pin:
    operation: str
    sku: str
    reference: str
    charged_usd: str
    created: str
    request_digest: str


@dataclass(frozen=True)
class Observation:
    state: str
    artifact_digest: str | None = None


def _identity(request, row):
    request.validate()
    require(type(row) is dict and row.get("order_id") == request.operation and row.get("sku_id") == request.sku
            and token(row.get("yupay_order_id")) and row.get("currency", "USD") == "USD"
            and row.get("fields", dict(request.recipient)) == dict(request.recipient)
            and type(row.get("quantity", 1)) is int and row.get("quantity", 1) == 1,
            "order_mismatch")
    require(not row.get("error") and "code" not in row and row.get("ok", True) is True
            and row.get("success", True) is True, "error_envelope")
    charge = usd(row.get("price_usd"))
    require(charge <= usd(request.cap), "cap_exceeded")
    return Pin(request.operation, request.sku, row["yupay_order_id"], format(charge, ".2f"),
               stamp(row.get("created_at")).isoformat(), digest([request.section, request.body()]))


def created(request, status_code, row):
    """Return a verified pin even if creation reports delivered: GET proof is still required."""
    require(status_code == 201, "create_not_confirmed")
    pin = _identity(request, row)
    usd(row.get("balance_usd"), allow_zero=True, cents=False)
    require(type(row.get("status")) is str and row["status"], "unknown_status")
    require(not {"delivery", "refunded_usd", "failure_reason", "paid_at"}.intersection(row), "invalid_create")
    return pin


def status_pin(request, status_code, row, *, claimed_at, now):
    """Recover an acknowledged order by exact authenticated GET after a lost POST.

    Caller pins merchant identity separately. Random server-issued operation ID,
    exact SKU/cap and a bounded creation timestamp are mandatory.
    """
    require(status_code == 200 and type(claimed_at) is int and type(now) is int
            and 0 < claimed_at <= now, "status_identity")
    pin = _identity(request, row)
    require(claimed_at - 60 <= stamp(pin.created).timestamp() <= now + 60
            and type(row.get("status")) is str and bool(row["status"]), "status_time")
    return pin


def declined_without_charge(request, status_code, row):
    """RFC7807 code plus documented current_price proves this max_price refusal; else unknown."""
    try:
        request.validate()
        return (status_code == 422 and type(row) is dict and type(row.get("status")) is int
                and row["status"] == 422 and row.get("code") == "price_changed"
                and not {"order_id", "yupay_order_id", "delivery", "paid_at", "refunded_usd"}.intersection(row)
                and usd(row.get("current_price")) > usd(request.cap))
    except (ValueError, TypeError, AttributeError):
        return False


def reconcile(request, pin, status_code, row):
    """Final state only from the same previously acknowledged provider order."""
    try:
        require(type(pin) is Pin and status_code == 200 and _identity(request, row) == pin, "receipt_mismatch")
        required = {"status", "paid_at", "delivered_at", "failure_reason", "delivery", "timeline", "refunded_usd"}
        require(required <= row.keys() and isinstance(row["timeline"], list), "receipt_incomplete")
        paid = stamp(row["paid_at"])
        require(paid >= stamp(pin.created), "paid_time")
        refund = usd(row["refunded_usd"], allow_zero=True)
        charged = usd(pin.charged_usd)
        require(refund <= charged, "refund_exceeds_charge")
        if row["status"] == "failed":
            require(row["delivery"] is None and row["delivered_at"] is None, "refund_delivery_conflict")
            if refund == charged and row["failure_reason"] in ("fulfillment_failed_refunded", "order_failed"):
                return Observation("refunded")
            return Observation("unknown")
        if row["status"] != "delivered":
            return Observation("unknown")
        require(refund == 0 and row["failure_reason"] is None, "delivery_conflict")
        delivery = row["delivery"]
        require(type(delivery) is dict and stamp(delivery["delivered_at"]) == stamp(row["delivered_at"]) >= paid,
                "delivery_time")
        artifact = delivery["artifact"]
        require(type(artifact) is dict, "artifact")
        if request.section == "topups":
            require(delivery["artifact_kind"] == "topup_receipt" and artifact.get("status") == "completed"
                    and artifact.get("fields", dict(request.recipient)) == dict(request.recipient)
                    and all(artifact.get(key, value) == value for key, value in request.recipient), "wrong_receipt")
            return Observation("delivered")
        require(delivery["artifact_kind"] == "voucher_code" and not ("code" in artifact and "codes" in artifact), "wrong_artifact")
        codes = [artifact["code"]] if "code" in artifact else artifact.get("codes")
        require(type(codes) is list and len(codes) == 1 and type(codes[0]) is str
                and 1 <= len(codes[0]) <= 4096 and codes[0].isprintable() and codes[0] == codes[0].strip(), "wrong_code")
        return Observation("delivered", digest([pin.request_digest, pin.reference, codes[0]]))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return Observation("unknown")
