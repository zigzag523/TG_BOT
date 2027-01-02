"""Privacy-safe paired observations: stored current review state, not causal reputation."""
from datetime import datetime
import math

MIN_SAMPLE = 5
MAX_ROWS = 5000


def _date(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        if result.strftime("%Y-%m-%dT%H:%M:%SZ") == value:
            return result
    except (ValueError, OverflowError):
        pass
    return None


def observed_quality(rows, start, midpoint, end):
    """Rows contain only rating, current status, stored date and exact link boolean.

    No buyer/deal identifiers, review text or upstream calls. Both periods are
    [start,end); incomplete local history never implies absence or population rates.
    """
    result = {"coverage": "partial", "truncated": len(rows) > MAX_ROWS, "min_sample": MIN_SAMPLE,
              "cached_count": len(rows) if len(rows) <= MAX_ROWS else None,
              "excluded_status": None, "unknown_date": None, "outside_period": None, "periods": []}
    if result["truncated"]:
        return result
    result.update(excluded_status=0, unknown_date=0, outside_period=0)
    bounds = (_date(start), _date(midpoint), _date(end))
    if any(value is None for value in bounds) or not bounds[0] < bounds[1] < bounds[2]:
        raise ValueError("invalid_review_period")
    periods = [{"start": left, "end": right, "approved_observed": 0, "unlinked": 0,
                "invalid_rating": 0, "eligible": 0, "low_count": 0, "low_share": None,
                "average_rating": None} for left, right in ((start, midpoint), (midpoint, end))]
    totals = [0.0, 0.0]
    for row in rows:
        if row["status"] != "APPROVED":
            result["excluded_status"] += 1
            continue
        date = _date(row["created_at"])
        if date is None:
            result["unknown_date"] += 1
            continue
        if not bounds[0] <= date < bounds[2]:
            result["outside_period"] += 1
            continue
        index = 0 if date < bounds[1] else 1
        period = periods[index]
        period["approved_observed"] += 1
        rating = row["rating"]
        valid = type(rating) in (int, float) and math.isfinite(rating) and 1 <= rating <= 5
        linked = bool(row["linked"])
        if not linked:
            period["unlinked"] += 1
        if not valid:
            period["invalid_rating"] += 1
        if linked and valid:
            period["eligible"] += 1
            period["low_count"] += int(rating < 3)
            totals[index] += rating
    for index, period in enumerate(periods):
        n = period["eligible"]
        if n >= MIN_SAMPLE:
            period["low_share"] = round(100 * period["low_count"] / n, 1)
            period["average_rating"] = round(totals[index] / n, 2)
    result["periods"] = periods
    return result
