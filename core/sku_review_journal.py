"""Seller-controlled local SKU review plan; no inferred performance or market action."""
from datetime import date, timedelta
import re

SKU_REVIEW_SLOTS = 20
REVIEW_KINDS = frozenset({"cost", "stock", "card", "parameters"})


def sku_review_entry(value, today: date):
    if not isinstance(value, dict) or set(value) != {"item_id", "kind", "due_on"}:
        raise ValueError("invalid_sku_review_entry")
    item, kind, due = value["item_id"], value["kind"], value["due_on"]
    if not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item):
        raise ValueError("invalid_sku_review_item")
    if not isinstance(kind, str) or kind not in REVIEW_KINDS:
        raise ValueError("invalid_sku_review_kind")
    if due is not None:
        if not isinstance(due, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
            raise ValueError("invalid_sku_review_date")
        try:
            day = date.fromisoformat(due)
        except ValueError:
            raise ValueError("invalid_sku_review_date") from None
        if not today <= day <= today + timedelta(days=366):
            raise ValueError("invalid_sku_review_date")
    return {"item_id": item, "kind": kind, "due_on": due}
