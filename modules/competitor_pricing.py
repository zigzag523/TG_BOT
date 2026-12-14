"""Conservative competitor-aware price recommendations; never writes to Playerok itself."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PriceRecommendation:
    current_price: int
    competitor_price: int
    raw_target_price: int
    floor_price: int
    suggested_price: int
    change: int
    floor_limited: bool


def recommend_price(*, current_price: int, competitor_price: int, strategy: str,
                    adjustment: int, min_price: int) -> PriceRecommendation:
    values = (current_price, competitor_price, adjustment, min_price)
    if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
        raise ValueError("price_values_must_be_integers")
    if current_price < 1 or competitor_price < 1 or min_price < 1 or not 0 <= adjustment <= 100000:
        raise ValueError("invalid_price_values")
    if strategy not in {"undercut", "match"}:
        raise ValueError("invalid_competitor_strategy")
    raw_target = max(1, competitor_price - adjustment) if strategy == "undercut" else competitor_price
    suggested = max(min_price, raw_target)
    return PriceRecommendation(
        current_price=current_price,
        competitor_price=competitor_price,
        raw_target_price=raw_target,
        floor_price=min_price,
        suggested_price=suggested,
        change=suggested - current_price,
        floor_limited=raw_target < min_price,
    )


def cap_automatic_drop(*, current_price: int, target_price: int, floor_price: int,
                       max_drop_percent: int) -> int:
    """Limit one unattended price reduction; never crosses the configured floor or raises price."""
    values = (current_price, target_price, floor_price, max_drop_percent)
    if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
        raise ValueError("automatic_price_values_must_be_integers")
    if current_price < 1 or target_price < 1 or floor_price < 1 or not 1 <= max_drop_percent <= 25:
        raise ValueError("invalid_automatic_price_values")
    if target_price >= current_price:
        return current_price
    allowed_drop = max(1, current_price * max_drop_percent // 100)
    step_floor = max(floor_price, current_price - allowed_drop)
    return max(step_floor, target_price)
