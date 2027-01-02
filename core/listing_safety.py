"""A quantity listing's price represents its minimum order, not a unit price."""
from core.connections import ClientValidationError

# SDK 0.6.1 cannot bind a promotion to an agreed amount and currency.
PROMOTION_NOTICE = (
    "Платное продвижение отключено. Нельзя гарантировать сумму и валюту списания. "
    "По прежним запросам проверьте историю кошелька Playerok вручную."
)
QUANTITY_ITEM_NOTICE = (
    "Количественный товар: цена указана за минимальный заказ. "
    "Меняйте цену, копируйте и перевыставляйте такие товары напрямую в Playerok."
)


class QuantityItemError(ClientValidationError):
    def __init__(self):
        super().__init__(QUANTITY_ITEM_NOTICE)


def is_quantity_item(item: dict | None) -> bool:
    # Zero and malformed markers still signal an unsupported pricing model.
    return item is not None and item.get("quantity") is not None


def require_standard_item(item: dict) -> None:
    if is_quantity_item(item):
        raise QuantityItemError()


# https://playerok.com/terms-of-sale — a remote draft also creates a listing.
LISTING_POLICY_NOTICE = (
    "Правила Playerok запрещают программное создание (включая черновики), "
    "пересоздание и удаление карточек. Проверьте карточки "
    "вручную на playerok.com."
)


class ListingPolicyError(PermissionError):
    def __init__(self):
        super().__init__(LISTING_POLICY_NOTICE)
