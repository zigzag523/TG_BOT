"""Local sales activity distribution; timestamps are converted from UTC to user timezone."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS_RU = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def build_heatmap(rows: list[dict], *, now: datetime, days: int | None = 30, timezone_name: str = "UTC") -> dict:
    if days is not None and days not in (7, 30, 90):
        raise ValueError("days must be 7, 30, 90 or None for all time")
    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc
        timezone_name = "UTC"
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = now.astimezone(timezone.utc) - timedelta(days=days) if days is not None else None
    hours = [0] * 24
    weekdays = [0] * 7
    total = 0
    for row in rows:
        raw = row.get("success_at")
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            parsed = parsed.astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        if (cutoff is not None and parsed < cutoff) or parsed > now.astimezone(timezone.utc):
            continue
        local = parsed.astimezone(tz)
        hours[local.hour] += 1
        weekdays[local.weekday()] += 1
        total += 1
    return {"days": days, "period": "all" if days is None else "days", "timezone": timezone_name, "sales_count": total,
            "hours": [{"hour": hour, "sales": count} for hour, count in enumerate(hours)],
            "weekdays": [{"day": WEEKDAYS_RU[index], "sales": count} for index, count in enumerate(weekdays)],
            "note": "Только подтверждённые сделки с сохранённым временем события; импорт без времени не учитывается. Для периода «Всё время» учитывается вся доступная локальная история."}
