"""Public evidence of order contract maturity, not runtime purchase authority.

No provider is enabled for shared live procurement by this registry. Personal
specialized KOSell operations retain their existing separate permission checks.
"""
from __future__ import annotations

# Distinguish documented ordering from actual account permissions, and expose
# only operator-curated reason codes/text; never return provider errors or keys.
_EVIDENCE = {
    "yupay_reseller": ("documented", "Нужно подтвердить доступ к API заказов и тестовый режим.",
                      "https://reseller.yupay.uz/en/docs/reference"),
    "shop2topup": ("documented", "Нужно проверить создание, лимит цены и результат заказа.",
                  "https://www.shop2topup.com/en/reseller-api/docs/orders"),
    "ogpixelpay": ("documented", "Нужен разрешённый тестовый ключ и проверка лимита цены.",
                  "https://ogpixelpay.com/en/partners/wholesale/docs"),
    "gamesdrop": ("documented", "Нужно проверить актуальную котировку и факт отдельной выдачи.",
                  "https://gamesdrop.io/en/docs/partner-api"),
    "gtd": ("documented", "Нужно подтвердить цену котировки и условия отмены.",
            "https://www.gametopupdistribution.com/docs/"),
    "bulkepin": ("conditional", "Пока не доказано ограничение фактически списываемой суммы.",
                 "https://bulkepin.com/reseller-api"),
    "foxreload_rest": ("conditional", "Нужно подтвердить защиту от повторного заказа и изменение цены.",
                       "https://foxreload.com/ru/docs/api"),
    "resellcodes_rest": ("conditional", "Не подтверждены жёсткий лимит цены и защита от дубля.",
                        "https://resell.codes/docs"),
    "topix": ("conditional", "Нужно подтвердить лимит цены и сверку отложенного результата.",
              "https://topix.one/topix-api-docs.pdf"),
    "reloadly": ("conditional", "Пока не подтверждена итоговая сумма с комиссиями и защита от дубля.",
                 "https://docs.reloadly.com/gift-cards/Orders/Order-Gift-Card"),
    "steamru": ("conditional", "Описаны заказы; нужно подтвердить лимит цены, защиту от дубля и сверку.",
                 "https://docs.steam.ru/"),
    "g2bulk_public": ("conditional", "Описаны заказы; нужно подтвердить доступ и защиту цены выбранного типа товара.",
                      "https://g2bulk.com/docs"),
    "digiflazz": ("deferred", "Закупки у поставщика отложены; сохранённые подключения не меняются.",
                  "https://developer.digiflazz.com/api/buyer/topup/"),
    "kosell_rentals": ("specialized_personal", "Существующие личные инструменты аренды находятся отдельно. Общие закупки не подключены.", None),
}


def public_procurement_readiness(key: str) -> dict:
    """Return informational metadata; this never grants purchase permissions."""
    state, message, source = _EVIDENCE.get(
        key, ("unverified", "Контракт закупок ещё не подтверждён.", None)
    )
    return {
        "contract_state": state,
        "shared_live_order_enabled": False,
        "next_step": message,
        "documentation_url": source,
    }
