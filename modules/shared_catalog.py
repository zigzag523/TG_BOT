"""Operator-managed mock prices. No provider client, account or purchase capability."""
from typing import Protocol

from modules.procurement_preview import PRODUCTS, TARIFFS, catalog_offers
from core.permissions import Feature, PermissionService


NOTICE = "Тестовые цены в условных единицах TEST. Реальные деньги не списываются."


class SharedCatalogPort(Protocol):
    def snapshot(self) -> dict[str, tuple[int, int]]: ...

    def registry(self) -> list[tuple[str, bool, int]]: ...

    def configure(self, source: str, enabled: bool, price_minor: int | None) -> None: ...


class SharedCatalog:
    def __init__(self, perms: PermissionService, store: SharedCatalogPort):
        self.perms = perms
        self.store = store

    def prices(self, telegram_id: int) -> dict:
        self.perms.authorize(telegram_id, Feature.PLUGINS)
        published = self.store.snapshot()
        now = int(self.perms.repo.clock().timestamp())
        items = []
        for name in PRODUCTS:
            for offer in catalog_offers(name, now, published):
                items.append(dict(mock=True, source=TARIFFS[name][offer.provider, offer.sku][0], product=name,
                                  provider=offer.provider, sku=offer.sku, price_minor=offer.total,
                                  currency="TEST", expires_at=offer.expires_at))
        return {"mock": True, "notice": NOTICE, "items": items}

    def registry(self, telegram_id: int) -> dict:
        self.perms.require_owner(telegram_id)
        return {"mock": True, "notice": NOTICE, "sources": [
            {"source": source, "enabled": enabled, "price_minor": price,
             "routes": [dict(product=name, provider=provider, sku=sku, price_minor=fixed or price)
                        for name, routes in TARIFFS.items()
                        for (provider, sku), (key, _, _, fixed) in routes.items() if key == source],
             "product": "demo-60", "currency": "TEST", "mock": True}
            for source, enabled, price in self.store.registry()
        ]}

    def configure(self, telegram_id: int, source: str, body: dict) -> None:
        self.perms.require_owner(telegram_id)
        if (body.keys() - {"mock", "enabled", "price_minor"} or body.get("mock") is not True
                or type(body.get("enabled")) is not bool):
            raise ValueError("invalid_mock_source")
        price = body.get("price_minor")
        if "price_minor" in body and (type(price) is not int or not 1 <= price <= 999_999_999):
            raise ValueError("invalid_mock_price")
        for key, fee, markup, _ in TARIFFS["demo-60"].values():
            if key == source and price is not None and price <= fee + markup:
                raise ValueError("invalid_mock_price")
        self.store.configure(source, body["enabled"], price)
