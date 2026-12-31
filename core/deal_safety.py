"""Safety checks for deal automation and payment evidence."""
import logging
from datetime import datetime, timezone

QUANTITY_REVIEW = "quantity_manual_review"
QUANTITY_NOTICE = (
    "⚠️ Количественный заказ. Автовыдача и выдача одного кода через /deliver заблокированы. "
    "Проверьте уже переданные товары и выполните заказ вручную в Playerok."
)


def requires_manual_delivery(deal: dict) -> bool:
    # Presence matters even for an empty object, malformed data or zero units.
    if deal.get("quantity") is None:
        return False
    logging.getLogger(__name__).warning("%s deal=%s", QUANTITY_REVIEW, deal.get("id"))
    return True


def explicit_payment_time(deal: dict) -> datetime | None:
    """Return only an explicit, timezone-aware payment timestamp; never infer it."""
    raw = deal.get("paid_at")
    if not isinstance(raw, (str, datetime)):
        return None
    try:
        moment = raw if isinstance(raw, datetime) else datetime.fromisoformat(raw)
        if moment.tzinfo is None or moment.utcoffset() is None:
            return None
        return moment.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None
