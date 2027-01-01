"""Sanitized presence report for the pinned SDK Deal response, never permission to buy."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal,InvalidOperation


def _id(obj):
    return obj.get("id") if type(obj) is dict and type(obj.get("id")) is str else None


def _money(x):
    try:
        d=Decimal(str(x))
        return type(x) in (str,int,float) and d.is_finite() and d>=0 and d.adjusted()<=14
    except (InvalidOperation,ValueError,TypeError):
        return False


def _time(x):
    if type(x) is not str:
        return False
    try:
        t=datetime.fromisoformat(x)
        return t.tzinfo is not None and t.utcoffset() is not None
    except (ValueError,OverflowError):
        return False


@dataclass(frozen=True)
class PaidEvidenceAvailability:
    exact_own_out_paid: bool
    has_explicit_paid_at: bool
    has_explicit_currency: bool
    has_transaction_id: bool
    has_transaction_amount: bool
    has_transaction_operation_sell: bool
    has_explicit_seller_id: bool
    has_explicit_single_quantity: bool
    missing: tuple[str,...]
    can_submit: bool=False


def paid_evidence_availability(raw,*,expected_deal,expected_item,expected_account):
    """Check raw field presence only. No inferred time/currency or private values."""
    if type(raw) is not dict:
        raw={}
    item=raw.get("item")
    tx=raw.get("transaction") if type(raw.get("transaction")) is dict else {}
    own=(raw.get("id")==expected_deal and _id(item)==expected_item and
         type(item) is dict and item.get("__typename")=="MyItem" and raw.get("direction")=="OUT"
         and raw.get("status")=="PAID" and bool(_id(raw.get("user"))) and bool(_id(raw.get("chat"))))
    flags=dict(exact_own_out_paid=bool(own),has_explicit_paid_at=_time(raw.get("paidAt")),
               has_explicit_currency=tx.get("currency")=="RUB",
               has_transaction_id=bool(_id(tx)),has_transaction_amount=_money(tx.get("value")),
               has_transaction_operation_sell=tx.get("operation")=="SELL",
               has_explicit_seller_id=bool(expected_account and _id(item.get("user") if type(item) is dict else None)==expected_account),
               has_explicit_single_quantity="quantity" in raw and raw["quantity"] is None)
    return PaidEvidenceAvailability(**flags,missing=tuple(k for k,v in flags.items() if not v))
