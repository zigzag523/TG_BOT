"""Bounded local per-item sale economics with explicit evidence coverage."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from modules.profit import sale_amounts

MAX_SOURCE_ROWS = 10000
MAX_ITEMS = 100


def _amount(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() and 0 <= d <= Decimal("1000000000000") else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def sku_economics(rows: list[dict], start: str, end: str) -> dict:
    if len(rows) > MAX_SOURCE_ROWS:
        return {"available": False, "reason": "period_too_large", "source": "local_deals"}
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
        price, fee, cost = (_amount(row.get("price")), _amount(row.get("transaction_fee")),
                            _amount(row.get("cost_price")))
        # Refuse malformed fee pairs; do not apply today's rates to old sales.
        if price is not None and (row.get("transaction_fee") is None or (fee is not None and fee <= price)):
            gross, actual_fee, credit = sale_amounts({**row, "price": price, "transaction_fee": fee})
        else:
            gross = actual_fee = credit = None
        for name, value in (("gross", gross), ("fee", actual_fee), ("credit", credit), ("cost", cost)):
            if value is not None:
                g[name] += value
                g[name + "_count"] += 1
        if credit is not None and cost is not None:
            g["covered_count"] += 1
            g["contribution"] += credit - cost
    ordered = sorted(groups.values(), key=lambda g: (-g["sales"], -g["refunds"], g["item_id"]))
    result = []
    for g in ordered[:MAX_ITEMS]:
        row = {k: v for k, v in g.items() if not isinstance(v, Decimal)}
        for key in ("gross", "fee", "credit", "cost"):
            # Report only a complete total within the observed sales of this item.
            row[key] = float(round(g[key], 2)) if g["sales"] and g[key + "_count"] == g["sales"] else None
        row["known_contribution"] = float(round(g["contribution"], 2)) if g["covered_count"] else None
        result.append(row)
    return {"available": True, "source": "local_deals", "items": result,
            "total_items": len(ordered), "truncated": len(ordered) > MAX_ITEMS,
            "unknown_item_sales": unknown_sales, "unknown_item_refunds": unknown_refunds}


