"""Bounded local per-item sale economics with explicit evidence coverage."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from modules.profit import sale_amounts

MAX_SOURCE_ROWS = 10000
MAX_ITEMS = 100


def observed_amount(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() and 0 <= d <= Decimal("1000000000000") else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def sale_evidence(row: dict):
    """Same observed-sale evidence for SKU and store summaries; no current-rate estimate."""
    price, fee, cost = (observed_amount(row.get("price")), observed_amount(row.get("transaction_fee")),
                        observed_amount(row.get("cost_price")))
    if price is not None and (row.get("transaction_fee") is None or (fee is not None and fee <= price)):
        gross, actual_fee, credit = sale_amounts({**row, "price": price, "transaction_fee": fee})
    else:
        gross = actual_fee = credit = None
    return gross, actual_fee, credit, cost


def _group_rows(rows: list[dict], start: str, end: str):
    groups = {}
    unknown_sales = unknown_refunds = 0
    for row in rows:
        sold = bool(row.get("success_at") and start <= row["success_at"] < end)
        refunded = bool(row.get("refund_at") and start <= row["refund_at"] < end)
        if not sold and not refunded:
            continue
        key = row.get("item_id")
        if not isinstance(key, str) or not key.strip():
            unknown_sales += int(sold)
            unknown_refunds += int(refunded)
            continue
        g = groups.setdefault(key, {"item_id": key, "name": str(row.get("item_name") or "Без названия")[:180],
            "sales": 0, "refunds": 0, "gross_count": 0, "fee_count": 0, "credit_count": 0,
            "cost_count": 0, "covered_count": 0, "gross": Decimal(0), "fee": Decimal(0),
            "credit": Decimal(0), "cost": Decimal(0), "contribution": Decimal(0)})
        g["refunds"] += int(refunded)
        if not sold:
            continue
        g["sales"] += 1
        gross, actual_fee, credit, cost = sale_evidence(row)
        for name, value in (("gross", gross), ("fee", actual_fee), ("credit", credit), ("cost", cost)):
            if value is not None:
                g[name] += value
                g[name + "_count"] += 1
        if credit is not None and cost is not None:
            g["covered_count"] += 1
            g["contribution"] += credit - cost
    return groups, unknown_sales, unknown_refunds


def sku_economics(rows: list[dict], start: str, end: str, *,
                  prior_rows: list[dict] | None = None, prior_start: str | None = None) -> dict:
    if len(rows) > MAX_SOURCE_ROWS:
        return {"available": False, "reason": "period_too_large", "source": "local_deals"}
    groups, unknown_sales, unknown_refunds = _group_rows(rows, start, end)
    comparison = None
    changes = {}
    if prior_rows is not None:
        if len(prior_rows) > MAX_SOURCE_ROWS or not prior_start:
            comparison = {"available": False, "reason": "prior_period_too_large"}
        else:
            previous, prior_unknown_sales, prior_unknown_refunds = _group_rows(prior_rows, prior_start, start)
            for key in groups.keys() & previous.keys():
                a, b = groups[key], previous[key]
                # Both observations must have positive sale counts, all known
                # contribution and no refunds in either period. Missing != zero.
                if (a["sales"] > 0 and b["sales"] > 0 and a["covered_count"] == a["sales"]
                        and b["covered_count"] == b["sales"] and not a["refunds"] and not b["refunds"]):
                    changes[key] = (a["contribution"] - b["contribution"], b["contribution"], b["sales"])
            comparison = {"available": True, "prior_start": prior_start, "prior_end": start,
                          "matched_items": len(changes), "excluded_items": len(groups.keys() | previous.keys()) - len(changes),
                          "previous_only_items": len(previous.keys() - groups.keys()),
                          "known_matched_delta": float(round(sum((v[0] for v in changes.values()), Decimal(0)), 2)) if changes else None,
                          "prior_unknown_item_sales": prior_unknown_sales, "prior_unknown_item_refunds": prior_unknown_refunds,
                          "coverage": "matched_observed_sales_only"}
    ordered = sorted(groups.values(), key=lambda g: (
        0 if g["item_id"] in changes else 1,
        -abs(changes[g["item_id"]][0]) if g["item_id"] in changes else -Decimal(g["sales"]),
        -g["refunds"], g["item_id"]))
    result = []
    for g in ordered[:MAX_ITEMS]:
        row = {k: v for k, v in g.items() if not isinstance(v, Decimal)}
        for key in ("gross", "fee", "credit", "cost"):
            # Report only a complete total within the observed sales of this item.
            row[key] = float(round(g[key], 2)) if g["sales"] and g[key + "_count"] == g["sales"] else None
        row["known_contribution"] = float(round(g["contribution"], 2)) if g["covered_count"] else None
        if comparison is not None:
            change = changes.get(g["item_id"])
            row["previous_contribution"] = float(round(change[1], 2)) if change else None
            row["previous_sales"] = change[2] if change else None
            row["contribution_delta"] = float(round(change[0], 2)) if change else None
        result.append(row)
    return {"available": True, "source": "local_deals", "items": result,
            "total_items": len(ordered), "truncated": len(ordered) > MAX_ITEMS,
            "unknown_item_sales": unknown_sales, "unknown_item_refunds": unknown_refunds,
            **({"comparison": comparison} if comparison is not None else {})}
