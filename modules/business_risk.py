"""Observed business exceptions, not anomaly forecasts or a technical operations log."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from modules.sku_economics import MAX_SOURCE_ROWS, sale_evidence

MAX_GROUPS = 20


def observed_negative_sales(rows: list[dict], start: str, end: str) -> dict:
    """Only actual known credit minus recorded cost; positive sales never mask a loss."""
    empty = {"status": "period_too_large", "observed_sales": None, "known_contribution_count": None,
             "unknown_contribution_count": None, "invalid_date_count": None, "negative_count": None, "known_loss": None,
             "groups": [], "group_count": None, "truncated": False}
    if len(rows) > MAX_SOURCE_ROWS:
        return empty
    sales = known = negative = invalid_dates = 0
    losses = Decimal(0)
    groups: dict[str | None, dict] = {}
    for row in rows:
        stamp = row.get("success_at")
        if not isinstance(stamp, str) or not start <= stamp < end:
            continue
        try:
            if datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y-%m-%dT%H:%M:%SZ") != stamp:
                raise ValueError("noncanonical date")
        except (TypeError, ValueError, OverflowError):
            invalid_dates += 1
            continue
        sales += 1
        _, _, credit, cost = sale_evidence(row)
        if credit is None or cost is None:
            continue
        known += 1
        delta = credit - cost
        if delta >= 0:
            continue
        negative += 1
        loss = -delta
        losses += loss
        item = row.get("item_id")
        key = item if isinstance(item, str) and 0 < len(item) <= 128 and item == item.strip() else None
        group = groups.setdefault(key, {"item_id": key, "negative_count": 0,
                                       "loss": Decimal(0), "last_sale_at": stamp})
        group["negative_count"] += 1
        group["loss"] += loss
        group["last_sale_at"] = max(group["last_sale_at"], stamp)
    ordered = sorted(groups.values(), key=lambda row: (-row["loss"], row["item_id"] or ""))
    output = [{"item_id": row["item_id"], "negative_count": row["negative_count"],
               "known_loss": float(round(row["loss"], 2)), "last_sale_at": row["last_sale_at"]}
              for row in ordered[:MAX_GROUPS]]
    return {"status": "observed", "observed_sales": sales, "known_contribution_count": known,
            "unknown_contribution_count": sales - known, "invalid_date_count": invalid_dates,
            "negative_count": negative if known else None,
            "known_loss": float(round(losses, 2)) if negative else None, "groups": output,
            "group_count": len(ordered) if known else None, "truncated": len(ordered) > MAX_GROUPS}
