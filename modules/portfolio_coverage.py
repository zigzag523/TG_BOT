"""Read-only per-store observed economics, no cross-store identity joins."""
from __future__ import annotations

from decimal import Decimal

from modules.sku_economics import MAX_SOURCE_ROWS, observed_amount, sale_evidence


def portfolio_observation(rows: list[dict], start: str, end: str, *, include_cost: bool) -> dict | None:
    if len(rows) > MAX_SOURCE_ROWS:
        return None
    sales = refunds = gross_count = refund_value_count = credit_count = cost_count = covered_count = 0
    gross_total = refund_value = contribution = Decimal(0)
    for row in rows:
        if row.get("refund_at") and start <= row["refund_at"] < end:
            refunds += 1
            value = observed_amount(row.get("price"))
            if value is not None:
                refund_value_count += 1
                refund_value += value
        if not row.get("success_at") or not start <= row["success_at"] < end:
            continue
        sales += 1
        gross, _fee, credit, cost = sale_evidence(row)
        if gross is not None:
            gross_count += 1
            gross_total += gross
        if credit is not None:
            credit_count += 1
        if include_cost and cost is not None:
            cost_count += 1
            if credit is not None:
                covered_count += 1
                contribution += credit - cost
    return {
        "observed_sales": sales, "gross_count": gross_count,
        "gross": float(round(gross_total, 2)) if sales and gross_count == sales else None,
        "observed_refunds": refunds, "refund_value_count": refund_value_count,
        "recorded_refund_value": float(round(refund_value, 2)) if refunds and refund_value_count == refunds else None,
        "credit_known_count": credit_count, "cost_known_count": cost_count if include_cost else None,
        "contribution_known_count": covered_count if include_cost else None,
        "known_contribution": float(round(contribution, 2)) if include_cost and covered_count else None,
    }


def summarize_portfolio(accounts: list[dict], *, truncated: bool) -> dict:
    observed = [row["observation"] for row in accounts if row["observation"] is not None]
    all_observed = bool(observed) and len(observed) == len(accounts) and not truncated
    sales = sum(row["observed_sales"] for row in observed)
    # A zero local sale count contributes no amount; a missing amount on a
    # positive-sale row makes the total unknown. Never promote a subtotal to total.
    def complete_total(value, count):
        if (not all_observed or not sales
                or any(row["observed_sales"] and row[count] != row["observed_sales"] for row in observed)):
            return None
        values = [row[value] for row in observed if row["observed_sales"]]
        if any(v is None for v in values):
            return None
        return float(round(sum((Decimal(str(v)) for v in values), Decimal(0)), 2))

    return {
        "observed_stores": len(observed), "listed_stores": len(accounts),
        "observed_sales": sales if observed else None,
        "gross": complete_total("gross", "gross_count"),
        "contribution": complete_total("known_contribution", "contribution_known_count"),
    }
