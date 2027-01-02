"""Pure read-only RUB landed-cost and paid-credit assessment.

All evidence is supplied by an internal trusted caller; this module neither
verifies accounts nor authorizes a purchase. It is not a network/checkout port.
Price/rate amounts are decimal strings or Decimal, never binary floats.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
import re

from core.deal_safety import explicit_payment_time
from core.sale_amounts import verified_credit

# Keep output in the same safe integer range as the existing RUB ledger.
_MAX_MINOR = 2**53 - 1
_CURRENCIES = frozenset({"RUB", "USD", "USDT", "EUR", "IDR", "KZT"})
_NUMBER = re.compile(r"[0-9]{1,14}(?:\.[0-9]{1,10})?\Z")


@dataclass(frozen=True)
class PriceEvidence:
    provider: str
    sku: str
    amount: str | Decimal
    currency: str
    source: str  # provider_quote or reference
    observed_at: int
    expires_at: int
    available: bool
    identity_verified: bool
    reference: str


@dataclass(frozen=True)
class FXEvidence:
    currency: str
    rub_per_unit: str | Decimal
    source: str  # verified_funding or manual_estimate
    observed_at: int
    expires_at: int
    reference: str


@dataclass(frozen=True)
class Charges:
    # RUB minor-unit fixed expenses and bps percentages of unrounded RUB base.
    supplier_minor: int
    supplier_bps: int
    funding_minor: int
    funding_in_fx: bool
    markup_minor: int
    markup_bps: int
    source: str  # verified_policy or manual_estimate
    observed_at: int
    expires_at: int
    reference: str


@dataclass(frozen=True)
class SaleScope:
    seller_id: int
    connection_id: int
    item_id: str
    deal_id: str
    currency: str  # Verified marketplace adapter's settlement currency.


@dataclass(frozen=True)
class QuoteAssessment:
    base_minor: int | None = None
    fee_minor: int | None = None
    markup_minor: int | None = None
    total_minor: int | None = None
    credit_minor: int | None = None
    profit_minor: int | None = None
    cost_basis: str = "unknown"  # verified, estimate, unknown
    limits_met: bool | None = None
    eligible: bool = False  # financial eligibility only, NOT execution permission.
    can_submit: bool = False
    reasons: tuple[str, ...] = ()


def _text(value):
    return (type(value) is str and 0 < len(value) <= 160 and value == value.strip()
            and value.isprintable() and value.casefold() not in {"unknown", "n/a", "none", "null", "?", "*", "-"})


def _minor(value, *, minimum=0):
    return type(value) is int and minimum <= value <= _MAX_MINOR


def _decimal(value):
    if type(value) not in (str, Decimal):
        return None
    text = str(value)
    if not _NUMBER.fullmatch(text):
        return None
    number = Decimal(text)
    return number if number > 0 else None


def _recent(observed, expires, now):
    return (type(now) is int and type(observed) is int and type(expires) is int
            and 0 < observed <= now < expires <= 253402300799)


def _rounded(value, rounding):
    if not value.is_finite() or value < 0 or value > _MAX_MINOR:
        return None
    minor = int(value.to_integral_value(rounding=rounding))
    return minor if _minor(minor) else None


def _credit(row, scope, now):
    # Reuse real historical amount semantics, never current listing price or
    # configured percentage. Caller must pass a scoped authoritative deal row.
    if (type(scope) is not SaleScope or type(row) is not dict
            or not _minor(scope.seller_id, minimum=1) or not _minor(scope.connection_id, minimum=1)
            or not _text(scope.item_id) or not _text(scope.deal_id) or scope.currency != "RUB"
            or not _minor(row.get("user_id"), minimum=1) or not _minor(row.get("connection_id"), minimum=1)
            or row.get("user_id") != scope.seller_id or row.get("connection_id") != scope.connection_id
            or row.get("item_id") != scope.item_id or row.get("id") != scope.deal_id
            or row.get("status") != "PAID" or row.get("quantity") is not None
            or row.get("currency", scope.currency) != scope.currency
            or type(row.get("paid_at_verified")) is not int or row.get("paid_at_verified") != 1 or row.get("paid_at_source") != "explicit_paid_at"):
        return None
    paid = explicit_payment_time(row)
    if paid is None or paid.timestamp() > now:
        return None
    amount = verified_credit(row)
    return _rounded(amount * 100, ROUND_FLOOR) if amount is not None else None


def assess_quote(price: PriceEvidence, fx: FXEvidence | None, charges: Charges, *,
                 expected_provider: str, expected_sku: str, now: int,
                 sale: dict | None = None, sale_scope: SaleScope | None = None,
                 other_sale_cost_minor: int | None = None,
                 max_purchase_minor: int | None = None,
                 min_profit_minor: int | None = None) -> QuoteAssessment:
    """Conservative one-SKU cost; never approves execution.

    Explicit zero fixed fees are valid, None/missing is not. Funding costs
    already included in the rate cannot be charged again. Each component is
    rounded up to kopecks; net seller credit is rounded down. Funding and fee
    evidence expiry is supplied by its authoritative source; expired/ref/manual
    evidence is never eligible. Additional seller expenses are explicitly RUB
    minor units and separate from fees already reflected in verified credit.
    """
    price_reasons = []
    if (type(price) is not PriceEvidence or not _text(expected_provider) or not _text(expected_sku)
            or price.provider != expected_provider or price.sku != expected_sku
            or not _text(price.reference) or type(price.currency) is not str
            or price.currency not in _CURRENCIES or price.source not in ("provider_quote", "reference")):
        return QuoteAssessment(reasons=("invalid_exact_price",))
    amount = _decimal(price.amount)
    if amount is None:
        return QuoteAssessment(reasons=("invalid_exact_price",))
    if not _recent(price.observed_at, price.expires_at, now):
        price_reasons.append("price_stale")
    if price.source != "provider_quote":
        price_reasons.append("reference_price")
    if price.available is not True:
        price_reasons.append("availability_unknown")
    if price.identity_verified is not True:
        price_reasons.append("identity_unverified")

    if price.currency == "RUB":
        if fx is not None:
            return QuoteAssessment(reasons=tuple(price_reasons + ["unexpected_rub_fx"]))
        rate = Decimal(1)
    else:
        if (type(fx) is not FXEvidence or fx.currency != price.currency or not _text(fx.reference)
                or fx.source not in ("verified_funding", "manual_estimate")):
            return QuoteAssessment(reasons=tuple(price_reasons + ["fx_unknown"]))
        rate = _decimal(fx.rub_per_unit)
        if rate is None:
            return QuoteAssessment(reasons=tuple(price_reasons + ["fx_invalid"]))
        if not _recent(fx.observed_at, fx.expires_at, now):
            price_reasons.append("fx_stale")
        if fx.source != "verified_funding":
            price_reasons.append("fx_manual_estimate")

    if (type(charges) is not Charges or charges.source not in ("verified_policy", "manual_estimate")
            or not _text(charges.reference) or type(charges.funding_in_fx) is not bool
            or not all(_minor(v) for v in (charges.supplier_minor, charges.funding_minor, charges.markup_minor))
            or not all(type(v) is int and 0 <= v <= 10000 for v in (charges.supplier_bps, charges.markup_bps))
            or (charges.funding_in_fx and (charges.funding_minor != 0 or fx is None))):
        return QuoteAssessment(reasons=tuple(price_reasons + ["charges_unknown_or_double_counted"]))
    if not _recent(charges.observed_at, charges.expires_at, now):
        price_reasons.append("charges_stale")
    if charges.source != "verified_policy":
        price_reasons.append("charges_manual_estimate")

    # Max exact input precision is bounded above; use enough local precision
    # to avoid context-dependent arithmetic or intermediate round-down.
    with localcontext() as context:
        context.prec = 80
        raw_base = amount * rate * 100
        base_minor = _rounded(raw_base, ROUND_CEILING)
        supplier_bps = _rounded(raw_base * charges.supplier_bps / 10000, ROUND_CEILING)
        markup_bps = _rounded(raw_base * charges.markup_bps / 10000, ROUND_CEILING)
        if None in (base_minor, supplier_bps, markup_bps):
            return QuoteAssessment(reasons=tuple(price_reasons + ["cost_out_of_bounds"]))
        fee = supplier_bps + charges.supplier_minor + charges.funding_minor
        markup = markup_bps + charges.markup_minor
        total = base_minor + fee + markup
        if not _minor(total, minimum=1):
            return QuoteAssessment(reasons=tuple(price_reasons + ["cost_out_of_bounds"]))
        cost_basis = "estimate" if price_reasons else "verified"
        credit = _credit(sale, sale_scope, now) if type(now) is int and now > 0 else None

    reasons = list(price_reasons)
    if credit is None:
        reasons.append("paid_credit_unknown")
    if not _minor(other_sale_cost_minor):
        reasons.append("other_sale_cost_unknown")
    expense_total_valid = _minor(other_sale_cost_minor) and _minor(total + other_sale_cost_minor)
    if _minor(other_sale_cost_minor) and not expense_total_valid:
        reasons.append("total_expense_out_of_bounds")
    profit = credit - total - other_sale_cost_minor if credit is not None and expense_total_valid else None
    if not _minor(max_purchase_minor, minimum=1) or not _minor(min_profit_minor):
        reasons.append("limits_unknown")
        limits_met = None
    else:
        if total > max_purchase_minor:
            reasons.append("max_price_exceeded")
        if profit is not None and profit < min_profit_minor:
            reasons.append("min_profit_not_met")
        limits_met = None if profit is None else total <= max_purchase_minor and profit >= min_profit_minor
    return QuoteAssessment(base_minor, fee, markup, total, credit, profit, cost_basis,
                           limits_met, not reasons and limits_met is True, False, tuple(reasons))


@dataclass(frozen=True)
class HypotheticalContribution:
    planned_sale_minor: int
    commission_minor: int
    withdrawal_minor: int
    net_minor: int
    profit_minor: int
    estimate_only: bool = True
    can_submit: bool = False


def estimate_hypothetical_sale(cost: QuoteAssessment, *, planned_sale_minor: int,
                               commission_bps: int, withdrawal_bps: int) -> HypotheticalContribution | None:
    """Forecast from an explicit sale price and fee assumptions, never actual PAID credit."""
    if (type(cost) is not QuoteAssessment or not _minor(cost.total_minor, minimum=1)
            or not _minor(planned_sale_minor, minimum=1)
            or not all(type(v) is int and 0 <= v < 10000 for v in (commission_bps, withdrawal_bps))):
        return None
    # Integer ceiling of each fee, withdrawal charged after commission.
    commission = (planned_sale_minor * commission_bps + 9999) // 10000
    after_commission = planned_sale_minor - commission
    withdrawal = (after_commission * withdrawal_bps + 9999) // 10000
    net = after_commission - withdrawal
    return HypotheticalContribution(planned_sale_minor, commission, withdrawal, net, net - cost.total_minor)
