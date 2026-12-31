"""Descriptive paid-date cohorts of currently confirmed local sales.

Payment evidence is not confirmation-time evidence, and the first observed
sale is not necessarily the first lifetime purchase. Never infer either.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from math import ceil
from statistics import median

from core.deal_safety import explicit_payment_time
from core.identifiers import normalize_buyer_id

MAX_COHORT_ROWS = 20_000
MIN_COHORT_SAMPLE = 5
WINDOWS = (7, 30, 60, 90)


def observed_buyer_cohorts(rows: list[dict], now: datetime) -> dict:
    """Return aggregate-only results, never individual buyer identifiers."""
    now = now.astimezone(timezone.utc)
    if len(rows) > MAX_COHORT_ROWS:
        return {"status": "history_too_large", "coverage": "partial",
                "confirmed_count_at_least": MAX_COHORT_ROWS + 1,
                "cohorts": [], "summary": None}
    dates: dict[str, list[datetime]] = defaultdict(list)
    impaired: set[str] = set()
    missing_buyer = missing_paid = 0
    for row in rows:
        raw_buyer = row.get("buyer_id")
        buyer = normalize_buyer_id(raw_buyer) if isinstance(raw_buyer, str) and len(raw_buyer) <= 128 else None
        paid = (explicit_payment_time(row)
                if row.get("paid_at_verified") == 1
                and row.get("paid_at_source") == "explicit_paid_at" else None)
        if not buyer:
            missing_buyer += 1
        if paid is None or paid > now:
            missing_paid += 1
            if buyer:
                impaired.add(buyer)
            continue
        if buyer:
            dates[buyer].append(paid)
    # A buyer with any undated confirmed row has no reliable first/second
    # observed date. Exclude the entire buyer rather than silently shifting it.
    groups: dict[str, list[tuple[datetime, datetime | None]]] = defaultdict(list)
    sample_sales = 0
    recencies: list[float] = []
    frequencies: list[int] = []
    repeating: list[tuple[float, float]] = []
    for buyer, values in dates.items():
        if buyer in impaired:
            continue
        values.sort()
        sample_sales += len(values)
        recency = (now - values[-1]).total_seconds() / 86400
        recencies.append(recency)
        frequencies.append(len(values))
        if len(values) > 1:
            gaps = [(b - a).total_seconds() / 86400 for a, b in zip(values, values[1:])]
            repeating.append((median(gaps), recency))
        first, second = values[0], values[1] if len(values) > 1 else None
        groups[first.strftime("%Y-%m")].append((first, second))

    def metrics(entries: list[tuple[datetime, datetime | None]]) -> dict:
        intervals = [(second - first).total_seconds() / 86400
                     for first, second in entries if second is not None]
        windows = []
        for days in WINDOWS:
            end = timedelta(days=days)
            mature = [(first, second) for first, second in entries if now - first >= end]
            repeated = sum(second is not None and second - first <= end for first, second in mature)
            eligible = len(mature)
            windows.append({"days": days, "mature_buyers": eligible,
                            "repeat_buyers": repeated if eligible >= MIN_COHORT_SAMPLE else None,
                            "repeat_percent": round(100 * repeated / eligible, 1)
                            if eligible >= MIN_COHORT_SAMPLE else None})
        return {"buyers": len(entries), "observed_repeat_buyers": len(intervals),
                "median_repeat_days": round(median(intervals), 1)
                if len(intervals) >= MIN_COHORT_SAMPLE else None,
                "windows": windows}

    sample = [entry for entries in groups.values() for entry in entries]
    months = sorted(groups, reverse=True)
    # Each repeating buyer contributes one typical interval, so a prolific
    # buyer cannot dominate. This is a descriptive review threshold, not a
    # probability or a claim that the buyer has actually churned.
    threshold = max(7, ceil(2 * median([gap for gap, _ in repeating]))) if len(repeating) >= MIN_COHORT_SAMPLE else None
    cadence = {
        "median_recency_days": round(median(recencies), 1) if len(recencies) >= MIN_COHORT_SAMPLE else None,
        "median_observed_purchases": median(frequencies) if len(frequencies) >= MIN_COHORT_SAMPLE else None,
        "repeat_buyer_sample": len(repeating), "review_after_days": threshold,
        "repeat_buyers_without_observed_purchase": sum(age >= threshold for _, age in repeating)
        if threshold is not None else None,
    }
    return {"status": "observed", "coverage": "partial",
            "confirmed_count": len(rows), "missing_buyer_count": missing_buyer,
            "missing_paid_count": missing_paid, "excluded_undated_buyers": len(impaired),
            "sample_sales": sample_sales, "sample_buyers": len(sample),
            "min_sample": MIN_COHORT_SAMPLE, "summary": metrics(sample), "cadence": cadence,
            "cohorts": [{"month": month, **metrics(groups[month])} for month in months[:12]],
            "older_cohorts_omitted": max(0, len(months) - 12)}
