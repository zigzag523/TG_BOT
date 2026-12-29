"""Only single-unit deals can use automatic fulfillment."""
import logging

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
