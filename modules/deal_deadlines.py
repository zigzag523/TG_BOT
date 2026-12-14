"""Seller fulfilment SLA reminders (24 hours from a verified PAID event timestamp)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

SELLER_DEADLINE = timedelta(hours=24)
_ALERTS = ((6 * 3600, "6h"), (2 * 3600, "2h"), (30 * 60, "30m"), (0, "overdue"))


def build_deadline_snapshot(rows: list[dict], *, now: datetime) -> dict:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    result = []
    unverified = 0
    for row in rows:
        raw = row.get("paid_at")
        if not row.get("paid_at_verified") or not raw:
            unverified += 1
            continue
        try:
            paid_at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if paid_at.tzinfo is None:
                paid_at = paid_at.replace(tzinfo=timezone.utc)
            paid_at = paid_at.astimezone(timezone.utc)
        except (TypeError, ValueError):
            unverified += 1
            continue
        due_at = paid_at + SELLER_DEADLINE
        seconds = int((due_at - now).total_seconds())
        if seconds <= 0:
            stage = "overdue"
            urgency = "critical"
        elif seconds <= 30 * 60:
            stage, urgency = "30m", "critical"
        elif seconds <= 2 * 3600:
            stage, urgency = "2h", "high"
        elif seconds <= 6 * 3600:
            stage, urgency = "6h", "medium"
        else:
            stage, urgency = "normal", "normal"
        result.append({"deal_id": str(row.get("playerok_deal_id") or "")[:128],
                       "item_name": str(row.get("item_name") or "")[:160],
                       "price": row.get("price"), "paid_at": raw, "due_at": due_at.isoformat().replace("+00:00", "Z"),
                       "seconds_remaining": seconds, "stage": stage, "urgency": urgency})
    result.sort(key=lambda item: item["seconds_remaining"])
    return {"deadline_hours": 24, "active_paid": len(rows), "verified": len(result),
            "unverified_timestamp": unverified, "overdue": sum(row["stage"] == "overdue" for row in result),
            "urgent": sum(row["urgency"] == "critical" for row in result), "items": result[:100],
            "note": "Срок рассчитывается только от подтверждённого времени оплаты из Playerok. Для старых сделок без времени срок не придумывается."}


def due_alert_stage(seconds_remaining: int) -> str | None:
    for threshold, stage in reversed(_ALERTS):
        if seconds_remaining <= threshold:
            return stage
    return None


def due_alert_stages(seconds_remaining: int) -> tuple[str, ...]:
    """Return only the most urgent crossed threshold to avoid notification bursts after downtime."""
    for threshold, stage in reversed(_ALERTS):
        if seconds_remaining <= threshold:
            return (stage,)
    return ()
