"""Sanitized presence report for the pinned SDK Deal response, never permission to buy."""
from dataclasses import dataclass,replace
from datetime import datetime
from decimal import Decimal,InvalidOperation


def _id(obj):
    return obj.get("id") if type(obj) is dict and type(obj.get("id")) is str else None


def explicit_item_owner_conflict(item,expected_account):
    owner=_id(item.get("user")) if type(item) is dict else None
    # Missing owner is a known projection limitation, never contradictory proof.
    # A nonempty explicit different ID must override any MyItem inference.
    return bool(owner and owner!=expected_account)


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
    exact_own_out: bool
    deal_status: str
    has_explicit_paid_at: bool
    has_explicit_currency: bool
    has_transaction_id: bool
    has_transaction_amount: bool
    has_transaction_operation_sell: bool
    has_transaction_status: bool
    transaction_status_confirmed: bool
    has_explicit_seller_id: bool
    has_explicit_single_quantity: bool
    missing: tuple[str,...]
    can_submit: bool=False
    item_sale_probe: str="not_checked"
    item_sale_exact_join: bool=False
    item_sale_explicit_paid_at: bool=False
    item_sale_coverage_partial: bool=False
    transaction_detail_probe: str="not_checked"
    transaction_detail_exact_join: bool=False
    transaction_detail_owner_match: bool=False
    transaction_detail_fee_present: bool=False
    transaction_detail_explicit_currency: bool=False
    listing_owner_probe: str="not_checked"
    listing_owner_exact_match: bool=False


def paid_evidence_availability(raw,*,expected_deal,expected_item,expected_account):
    """Check raw field presence only. No inferred time/currency or private values."""
    if type(raw) is not dict:
        raw={}
    item=raw.get("item")
    tx=raw.get("transaction") if type(raw.get("transaction")) is dict else {}
    own=(raw.get("id")==expected_deal and _id(item)==expected_item and
         type(item) is dict and item.get("__typename")=="MyItem" and raw.get("direction")=="OUT"
         and not explicit_item_owner_conflict(item,expected_account)
         and bool(_id(raw.get("user"))) and bool(_id(raw.get("chat"))))
    status=raw.get("status")
    if status not in ("PENDING","PAID","SENT","CONFIRMED","ROLLED_BACK","FAILED"):
        status="UNKNOWN"
    flags=dict(exact_own_out_paid=bool(own and status=="PAID"),exact_own_out=bool(own),has_explicit_paid_at=_time(raw.get("paidAt")),
               has_explicit_currency=tx.get("currency")=="RUB",
               has_transaction_id=bool(_id(tx)),has_transaction_amount=_money(tx.get("value")),
               has_transaction_operation_sell=tx.get("operation")=="SELL",
               has_transaction_status=tx.get("status") in ("PENDING","PROCESSING","CONFIRMED","ROLLED_BACK","FAILED"),
               transaction_status_confirmed=tx.get("status")=="CONFIRMED",
               has_explicit_seller_id=bool(expected_account and _id(item.get("user") if type(item) is dict else None)==expected_account),
               has_explicit_single_quantity="quantity" in raw and raw["quantity"] is None)
    return PaidEvidenceAvailability(**flags,deal_status=status,missing=tuple(k for k,v in flags.items() if not v))


ITEM_SALE_PAGE_LIMIT=20


def with_item_sale(report,page,raw,*,expected_deal):
    """Corroborate one bounded authenticated REST page, never infer a join."""
    rows=page.get("items") if type(page) is dict else None
    cursor=page.get("nextCursor") if type(page) is dict else None
    partial=bool(cursor)
    if (type(rows) is not list or len(rows)>ITEM_SALE_PAGE_LIMIT
            or (cursor is not None and type(cursor) is not str)
            or any(type(row) is not dict or not _id(row) for row in rows)):
        return replace(report,item_sale_probe="invalid_response")
    if not rows:
        return replace(report,item_sale_probe="not_found",item_sale_coverage_partial=partial)
    # Duplicate expected IDs are not reliable even if just one row would match.
    matches=[row for row in rows if row["id"]==expected_deal]
    sale=matches[0] if len(matches)==1 else None
    buyer=_id(raw.get("user"))
    if (sale is None or not report.exact_own_out or not report.has_explicit_single_quantity or not buyer
            or str(sale.get("status","")).upper()!=report.deal_status or report.deal_status not in ("PAID","SENT","CONFIRMED")
            or _id(sale.get("buyer"))!=buyer or "quantity" not in sale or sale["quantity"] is not None):
        return replace(report,item_sale_probe="no_exact_match",item_sale_coverage_partial=partial)
    return replace(report,item_sale_probe="matched",item_sale_exact_join=True,
                   item_sale_explicit_paid_at=_time(sale.get("paidAt")),item_sale_coverage_partial=partial)

def with_transaction_detail(report,transaction,raw,*,expected_account):
    """Corroborate exact authenticated Transaction GET, not settlement proof.

    Deal transaction ID, operation, status and numeric value must agree.
    A matching Transaction.user is an additional matching-account fact only.
    Currency is never inferred from provider/phone region or configured fees.
    """
    row=getattr(transaction,"raw",None)
    primary=raw.get("transaction") if type(raw) is dict else None
    if type(row) is not dict or type(primary) is not dict:
        return replace(report,transaction_detail_probe="invalid_response")
    same=(bool(_id(primary)) and _id(row)==_id(primary) and row.get("operation")==primary.get("operation")=="SELL"
          and row.get("status")==primary.get("status")
          and row.get("status") in ("PENDING","PROCESSING","CONFIRMED","ROLLED_BACK","FAILED")
          and _money(row.get("value")) and _money(primary.get("value"))
          and Decimal(str(row["value"]))==Decimal(str(primary["value"])))
    owner=_id(row.get("user"))
    if not same or owner and owner!=expected_account:
        return replace(report,transaction_detail_probe="no_exact_match")
    return replace(report,transaction_detail_probe="matched",transaction_detail_exact_join=True,
                   transaction_detail_owner_match=owner==expected_account,
                   transaction_detail_fee_present=_money(row.get("fee")),
                   transaction_detail_explicit_currency=row.get("currency")=="RUB")


def with_listing_owner(report,response,*,expected_item,expected_account):
    """Separate exact authenticated Item corroboration; never infer deal fields.

    A contradictory explicit owner or ID invalidates the diagnostic. Missing
    or masked data remains unknown. Do not expose raw listing or account IDs.
    """
    item=response.get("item") if type(response) is dict else None
    if type(item) is not dict:
        return replace(report,listing_owner_probe="invalid_response")
    item_id=_id(item)
    owner=_id(item.get("user"))
    if item_id and item_id!=expected_item or owner and owner!=expected_account:
        raise ValueError("paid_evidence_scope")
    if item_id!=expected_item or item.get("__typename")!="MyItem":
        return replace(report,listing_owner_probe="no_exact_match")
    if not owner:
        return replace(report,listing_owner_probe="missing_owner")
    return replace(report,listing_owner_probe="matched",listing_owner_exact_match=True)
