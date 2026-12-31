"""Versioned local cost-default package. No credentials, guesses, or apply."""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

MAX_PACKAGE_ROWS = 200
MAX_PACKAGE_BYTES = 32_768
SCHEMA = "playerok-assistant-cost-defaults"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_AMOUNT = re.compile(r"(?:0|[1-9][0-9]{0,11})\.[0-9]{2}\Z")


def valid_item_id(value) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _valid_time(value) -> bool:
    if not isinstance(value, str) or len(value) != 20:
        return False
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y-%m-%dT%H:%M:%SZ") == value
    except ValueError:
        return False


def direct_rub_cost(row: dict) -> str | None:
    """Only exact two-decimal direct RUB defaults; no conversion/rounding."""
    if (type(row.get("provenance_verified")) is not int or row["provenance_verified"]!=1
            or row.get("source_currency") != "RUB" or row.get("fx_rate") is not None):
        return None
    try:
        if type(row.get("cost_price_rub")) not in (int, float) or type(row.get("source_amount")) not in (int, float):
            return None
        rub = Decimal(str(row["cost_price_rub"]))
        amount = Decimal(str(row["source_amount"]))
        if not rub.is_finite() or not amount.is_finite() or not 0 <= rub < Decimal("1e12") or rub != amount:
            return None
        if rub != rub.quantize(Decimal("0.01")):
            return None
        result = format(abs(rub), ".2f")
        return result if _AMOUNT.fullmatch(result) else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def build_cost_package(rows: list[dict], captured_at: str) -> dict:
    if not _valid_time(captured_at) or len(rows) > MAX_PACKAGE_ROWS + 1:
        raise ValueError("invalid_cost_package")
    items = []
    skipped = 0
    for row in rows[:MAX_PACKAGE_ROWS]:
        value = direct_rub_cost(row)
        if not valid_item_id(row.get("item_id")) or value is None:
            skipped += 1
            continue
        items.append({"item_id": row["item_id"], "cost_rub": value})
    package = {"schema":SCHEMA, "version":1, "currency":"RUB", "captured_at":captured_at, "items":items}
    return {"package": package, "exported":len(items), "omitted":skipped,
            "truncated":len(rows)>MAX_PACKAGE_ROWS, "coverage":"bounded_local_direct_rub_defaults"}


def _pairs(values):
    result = {}
    for key, value in values:
        if key in result:
            raise ValueError("invalid_cost_package")
        result[key] = value
    return result


def parse_cost_package(text: str) -> list[dict]:
    if not isinstance(text, str) or len(text)>MAX_PACKAGE_BYTES:
        raise ValueError("invalid_cost_package")
    try:
        if len(text.encode("utf-8")) > MAX_PACKAGE_BYTES:
            raise ValueError("invalid_cost_package")
        package = json.loads(text, object_pairs_hook=_pairs)
        if (not isinstance(package, dict) or set(package) != {"schema","version","currency","captured_at","items"}
                or package["schema"] != SCHEMA or type(package["version"]) is not int or package["version"] != 1
                or package["currency"] != "RUB" or not _valid_time(package["captured_at"])
                or not isinstance(package["items"], list) or len(package["items"]) > MAX_PACKAGE_ROWS):
            raise ValueError("invalid_cost_package")
        seen = set()
        for row in package["items"]:
            if (not isinstance(row,dict) or set(row)!={"item_id","cost_rub"}
                    or not valid_item_id(row["item_id"]) or row["item_id"] in seen
                    or not isinstance(row["cost_rub"],str) or not _AMOUNT.fullmatch(row["cost_rub"])):
                raise ValueError("invalid_cost_package")
            seen.add(row["item_id"])
        return package["items"]
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("invalid_cost_package") from None


def preview_cost_package(items: list[dict], cached_ids: set[str], defaults: dict[str,dict]) -> list[dict]:
    result = []
    for row in items:
        item = row["item_id"]
        cached = item in cached_ids
        existing = defaults.get(item) if cached else None
        current = direct_rub_cost(existing) if existing is not None else None
        status = ("not_in_cache" if not cached else "unknown_cost" if existing is not None and current is None
                  else "no_local_default" if existing is None else "same" if current == row["cost_rub"] else "different")
        result.append({"item_id":item,"proposed_cost_rub":row["cost_rub"],
                       "current_cost_rub":current,"status":status})
    return result
