"""Static allow-list for provider plugin metadata; no dynamic code loading."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderSpec:
    key: str
    title: str
    description: str
    category: str
    capabilities: tuple[str, ...]
    public_read_only: bool = False


COMPARISON_PROVIDERS = tuple(
    ProviderSpec(key, title, "Цены только для чтения в сравнении поставщиков.",
                 "digital_goods", ("catalog_read", "comparison"))
    for key, title in (("ogpixelpay", "OGPixelPay"), ("shop2topup", "SHOP2TOPUP"), ("gamesdrop", "GamesDrop"),
                       ("bulkepin", "Bulk Epin"), ("gtd", "Game TopUp Distribution"), ("steamru", "Steam.ru"),
                       ("topix", "Topix"), ("digiflazz", "Digiflazz"), ("reloadly", "Reloadly"))
)

PROVIDERS = (
    *COMPARISON_PROVIDERS,
    ProviderSpec(
        "kosell_rentals",
        "KOSell Rentals",
        "Каталог, аренда, продление, выдача доступа и Steam Guard.",
        "accounts",
        ("balance", "catalog", "price_quote", "rent", "active_rentals", "extend", "terminate", "credentials", "guard"),
    ),
    ProviderSpec(
        "yupay_reseller",
        "YuPay Reseller",
        "Оптовый каталог и цены PUBG Mobile, Mobile Legends, Free Fire и Roblox (только чтение).",
        "digital_goods",
        ("balance_read", "catalog_read"),
    ),
    ProviderSpec(
        "foxreload_rest",
        "FoxReload REST",
        "Каталог и оптовые цены PUBG Mobile, Mobile Legends, Free Fire, Roblox и Genshin Impact (только чтение).",
        "digital_goods",
        ("profile_read", "catalog_read", "stock_read"),
    ),
    ProviderSpec(
        "resellcodes_rest",
        "ReSellCodes REST",
        "Каталог PUBG Mobile, Mobile Legends, Free Fire и Roblox с USD-ценами, регионами и режимами выдачи (только чтение).",
        "digital_goods",
        ("profile_read", "balance_read", "catalog_read", "stock_read"),
    ),
    ProviderSpec(
        "g2bulk_public",
        "G2Bulk Public Catalog",
        "Публичный каталог игровых номиналов без API-ключа; только чтение цен.",
        "digital_goods",
        ("catalog_read",),
        True,
    ),
)


class ProviderRegistry:
    def __init__(self, specs: tuple[ProviderSpec, ...] = PROVIDERS):
        self._specs = {spec.key: spec for spec in specs}

    def get(self, key: str) -> ProviderSpec | None:
        return self._specs.get(str(key))

    def all(self) -> tuple[ProviderSpec, ...]:
        return tuple(self._specs.values())


registry = ProviderRegistry()
