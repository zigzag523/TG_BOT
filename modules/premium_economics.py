"""Transparent Premium / boost break-even calculator based on published Playerok price tiers.

It only estimates costs. It does not call a purchase or boost endpoint.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_CEILING

# (commission tier, minimum price, maximum price, Premium publish/renewal, boost)
_PRICE_ROWS = (
    (10, 90, 499, 19, 9), (10, 500, 999, 25, 13), (10, 1000, 2499, 37, 19),
    (10, 2500, 4999, 49, 25), (10, 5000, 9999, 75, 37), (10, 10001, None, 99, 49),
    (20, 90, 499, 25, 13), (20, 500, 999, 37, 19), (20, 1000, 2499, 49, 25),
    (20, 2500, 4999, 75, 37), (20, 5000, 9999, 99, 49), (20, 10001, None, 149, 75),
)


def _decimal(value, name: str, *, minimum: Decimal = Decimal("0")) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"invalid_{name}") from None
    if not result.is_finite() or result < minimum:
        raise ValueError(f"invalid_{name}")
    return result


def price_tier(price: int, commission_percent: int) -> dict:
    if isinstance(price, bool) or not isinstance(price, int) or price < 1 or price > 10**9:
        raise ValueError("invalid_price")
    if commission_percent not in (10, 20):
        raise ValueError("commission_must_be_10_or_20")
    for commission, low, high, premium, boost in _PRICE_ROWS:
        if commission == commission_percent and price >= low and (high is None or price <= high):
            return {"premium_cost": premium, "boost_cost": boost, "tier_min": low, "tier_max": high}
    return {"premium_cost": None, "boost_cost": None, "tier_min": None, "tier_max": None}


def estimate(*, price: int, commission_percent: int, cost_price: int,
             premium_enabled: bool = True, keep_in_sale_sales: int = 1,
             boost_count: int = 0, withdrawal_fee_percent: float = 0) -> dict:
    """Estimate first Premium + repeat-sale renewal + boosts and break-even sales."""
    tier = price_tier(price, commission_percent)
    cost = _decimal(cost_price, "cost_price")
    withdrawal_fee = _decimal(withdrawal_fee_percent, "withdrawal_fee", minimum=Decimal("0"))
    if withdrawal_fee > 50:
        raise ValueError("invalid_withdrawal_fee")
    if isinstance(keep_in_sale_sales, bool) or not isinstance(keep_in_sale_sales, int) or not 1 <= keep_in_sale_sales <= 100:
        raise ValueError("invalid_sales_count")
    if isinstance(boost_count, bool) or not isinstance(boost_count, int) or not 0 <= boost_count <= 100:
        raise ValueError("invalid_boost_count")
    if tier["premium_cost"] is None and (premium_enabled or boost_count):
        return {**tier, "available": False, "message": "Для этой цены в опубликованной таблице Playerok нет тарифа Premium/поднятия.",
                "estimated_cost": None, "net_per_sale": None, "break_even_sales": None}
    premium_cost = Decimal(str(tier["premium_cost"] or 0))
    boost_cost = Decimal(str(tier["boost_cost"] or 0))
    premium_total = premium_cost * (keep_in_sale_sales if premium_enabled else 0)
    boost_total = boost_cost * boost_count
    gross_after_commission = Decimal(price) * (Decimal(100 - commission_percent) / Decimal(100))
    net_per_sale = gross_after_commission * (Decimal(100) - withdrawal_fee) / Decimal(100) - cost
    total = premium_total + boost_total
    break_even = None
    if net_per_sale > 0:
        break_even = int((total / net_per_sale).to_integral_value(rounding=ROUND_CEILING)) if total else 0
    return {**tier, "available": True, "premium_enabled": premium_enabled,
            "premium_total": int(premium_total), "boost_count": boost_count,
            "boost_total": int(boost_total), "estimated_cost": int(total),
            "net_per_sale": round(float(net_per_sale), 2), "break_even_sales": break_even,
            "disclaimer": "Оценка по опубликованной таблице Playerok; тарифы могут измениться. Калькулятор ничего не покупает и не поднимает автоматически."}
