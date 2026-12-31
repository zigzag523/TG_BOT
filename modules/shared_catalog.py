"""Operator-managed mock prices. No provider client, account or purchase capability."""
from typing import Protocol

from core.permissions import Feature, PermissionService


NOTICE = "Тестовые цены в условных единицах TEST. Покупка недоступна."


class SharedCatalogPort(Protocol):
    def sources(self, *, published_only: bool) -> list[tuple[str, bool, int]]: ...

    def configure(self, source: str, enabled: bool, price_minor: int | None) -> None: ...


class SharedCatalog:
    def __init__(self, perms: PermissionService, store: SharedCatalogPort):
        self.perms = perms
        self.store = store

    def prices(self, telegram_id: int) -> dict:
        self.perms.authorize(telegram_id, Feature.PLUGINS)
        return {"mock": True, "notice": NOTICE, "items": [
            {"mock": True, "source": source, "product": "demo-60",
             "price_minor": price, "currency": "TEST"}
            for source, _, price in self.store.sources(published_only=True)
        ]}

    def registry(self, telegram_id: int) -> dict:
        self.perms.require_owner(telegram_id)
        return {"mock": True, "notice": NOTICE, "sources": [
            {"source": source, "enabled": enabled, "price_minor": price,
             "product": "demo-60", "currency": "TEST", "mock": True}
            for source, enabled, price in self.store.sources(published_only=False)
        ]}

    def configure(self, telegram_id: int, source: str, body: dict) -> None:
        self.perms.require_owner(telegram_id)
        if (body.keys() - {"mock", "enabled", "price_minor"} or body.get("mock") is not True
                or type(body.get("enabled")) is not bool):
            raise ValueError("invalid_mock_source")
        price = body.get("price_minor")
        if "price_minor" in body and (type(price) is not int or not 1 <= price <= 999_999_999):
            raise ValueError("invalid_mock_price")
        self.store.configure(source, body["enabled"], price)
