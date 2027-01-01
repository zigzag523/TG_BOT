from __future__ import annotations
from tests.foxreload_fixture import save_fox

import asyncio
from typing import Any

import httpx
import pytest

from modules.plugin_manager import FoxReloadClient, FoxReloadProviderPlugin, PluginError


class _FakeAsyncClient:
    calls: list[tuple[str, str, dict[str, Any], dict[str, str]]] = []
    status_code = 200
    response_body: Any = {}
    response_headers: dict[str, str] = {}

    def __init__(self, *, timeout: float, follow_redirects: bool = False):
        self.timeout = timeout
        self.follow_redirects = follow_redirects

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url: str, *, params: dict[str, Any] | None, headers: dict[str, str]):
        self.calls.append(("GET", url, dict(params or {}), dict(headers)))
        path = url.split("public-api.foxreload.com", 1)[-1]
        body = self.response_body
        if path == "/api/access/me":
            body = {"id": "user-1", "isActive": True, "isVerified": True, "wholesaleTier": "standard",
                    "apiKey": "must-not-escape"}
        elif path == "/api/categories/":
            name = (params or {}).get("name")
            body = {"items": ([{"id": "cat-pubg", "name": "PUBG Mobile"}] if name == "PUBG Mobile" else []),
                    "nextCursor": None}
        elif path == "/api/products/":
            if (params or {}).get("cursor") == "page-2":
                body = {"items": [{"id": "p-2", "name": "PUBG Mobile 325 UC", "price": "300", "quantity": 4,
                                   "currency": "RUB", "deliveryType": "code"}], "nextCursor": None}
            else:
                body = {"items": [{"id": "p-1", "name": "PUBG Mobile 60 UC", "price": "60", "quantity": 8,
                                   "currency": "RUB", "deliveryType": "code"}], "nextCursor": "page-2"}
        request = httpx.Request("GET", url)
        return httpx.Response(self.status_code, json=body, headers=self.response_headers,
                              request=request)


def _patch_client(monkeypatch) -> None:
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.status_code = 200
    _FakeAsyncClient.response_headers = {}
    monkeypatch.setattr("modules.plugin_manager.httpx.AsyncClient", _FakeAsyncClient)


def test_foxreload_requires_nonblank_key() -> None:
    with pytest.raises(ValueError):
        FoxReloadClient("bad key")
    with pytest.raises(ValueError):
        FoxReloadClient("short")


def test_foxreload_me_uses_get_x_api_key_and_filters_secret(monkeypatch) -> None:
    _patch_client(monkeypatch)
    profile = asyncio.run(FoxReloadClient("fox_private_api_key_123").me())
    assert profile == {"id": "user-1", "isActive": True, "isVerified": True, "wholesaleTier": "standard"}
    method, url, _, headers = _FakeAsyncClient.calls[0]
    assert method == "GET"
    assert url.endswith("/api/access/me")
    assert headers["X-API-Key"] == "fox_private_api_key_123"
    assert headers["X-Currency"] == "rub"
    assert headers["X-Language"] == "ru"


def test_foxreload_fetches_only_target_categories_and_follows_product_cursor(monkeypatch) -> None:
    _patch_client(monkeypatch)
    result = asyncio.run(FoxReloadClient("fox_private_api_key_123").game_catalog())
    assert result["currency"] == "RUB"
    assert result["product_count"] == 2
    assert [row["id"] for row in result["products"]] == ["p-1", "p-2"]
    assert all(row["_pa_game"] == "PUBG Mobile" for row in result["products"])
    product_calls = [call for call in _FakeAsyncClient.calls if call[1].endswith("/api/products/")]
    assert len(product_calls) == 2
    assert product_calls[0][2]["includeDescendants"] == "true"
    assert product_calls[0][2]["limit"] == 200
    assert product_calls[1][2]["cursor"] == "page-2"
    assert all(call[0] == "GET" for call in _FakeAsyncClient.calls)




def test_foxreload_expands_nested_category_tree(monkeypatch) -> None:
    client = FoxReloadClient("fox_private_api_key_123")

    async def roots(self, name):
        return [{"id": "root-pubg", "name": "PUBG Mobile"}]

    async def tree(self, path, *, params=None):
        assert path == "/api/categories/tree"
        assert params == {"parentId": "root-pubg", "depth": 3}
        return {"items": [{"id": "global", "slug": "pubg-global", "name": "Global",
                           "parentId": "root-pubg", "hasProducts": True, "inStockCount": 12,
                           "tags": ["GLOBAL"], "children": [
                               {"id": "uc-auto", "slug": "pubg-uc-auto", "name": "UC Auto",
                                "parentId": "global", "hasProducts": True, "inStockCount": 8,
                                "tags": ["UC", "DIRECT_TOPUP"], "children": []}
                           ]}]}

    monkeypatch.setattr(FoxReloadClient, "_categories_by_name", roots)
    monkeypatch.setattr(FoxReloadClient, "_get", tree)
    categories = asyncio.run(client.categories_for_game("PUBG Mobile"))
    assert [row["id"] for row in categories] == ["root-pubg", "global", "uc-auto"]
    assert categories[2]["path"] == "PUBG Mobile / Global / UC Auto"
    assert categories[2]["tags"] == ["UC", "DIRECT_TOPUP"]

def test_foxreload_rate_limit_uses_retry_after(monkeypatch) -> None:
    _patch_client(monkeypatch)
    _FakeAsyncClient.status_code = 429
    _FakeAsyncClient.response_headers = {"Retry-After": "17"}
    with pytest.raises(PluginError) as error:
        asyncio.run(FoxReloadClient("fox_private_api_key_123").me())
    assert error.value.code == "rate_limited"
    assert error.value.retry_after == 17


def test_foxreload_provider_rejects_write_actions(monkeypatch) -> None:
    client = FoxReloadClient("fox_private_api_key_123")
    provider = FoxReloadProviderPlugin(lambda _ctx: client)
    with pytest.raises(PluginError, match="только для чтения"):
        asyncio.run(provider.execute(object(), "create_order", {"product_id": "x"}, "operation"))
    with pytest.raises(PluginError):
        asyncio.run(provider.execute(object(), "create_order", {}, "operation"))


def test_foxreload_manager_connects_with_encrypted_user_scoped_secret_and_disconnects():
    from pathlib import Path
    from cryptography.fernet import Fernet
    from core.permissions import Feature
    from core.secret_store import EncryptedFileSecretStore, SecretNotFound
    from database.models import Plan
    from modules.plugin_manager import PluginManager
    from tests.base import A, B, Base

    class Case(Base):
        pass

    case = Case(methodName="runTest")
    case.setUp()
    try:
        case.give(A, Plan.ULTRA)
        secrets = EncryptedFileSecretStore(Path(case.tmp.name) / "fox-secrets", Fernet.generate_key())
        manager = PluginManager(case.repo, secrets)
        ctx = case.perms.authorize(A, Feature.PLUGINS)

        async def fake_me(self):
            return {"id": "fox-user", "isActive": True, "isVerified": False}

        from unittest.mock import patch
        with patch("modules.plugin_manager.FoxReloadClient.me", fake_me):
            result = asyncio.run(manager.connect_foxreload(ctx, "foxreload-private-key-123", reauthorize=lambda: case.perms.authorize(A, Feature.PLUGINS, audit=False)))
        assert result["connected"] is True
        row = case.repo.get_plugin_connection(ctx.user_id, "foxreload_rest")
        assert row is not None
        assert secrets.get(row["secret_ref"], ctx.user_id) == "foxreload-private-key-123"
        other_user = case.repo.find_user_by_telegram_id(B)
        assert other_user is not None
        assert case.repo.get_plugin_connection(other_user.id, "foxreload_rest") is None
        assert manager.disconnect(ctx, "foxreload_rest", reauthorize=lambda: case.perms.authorize(A, Feature.PLUGINS, audit=False)) is True
        with pytest.raises(SecretNotFound):
            secrets.get(row["secret_ref"], ctx.user_id)
    finally:
        case.tearDown()


def test_foxreload_rate_limit_is_shared_across_client_instances(monkeypatch) -> None:
    import time

    calls_at: list[float] = []

    class TimedAsyncClient(_FakeAsyncClient):
        async def get(self, url: str, *, params: dict[str, Any] | None, headers: dict[str, str]):
            calls_at.append(time.monotonic())
            request = httpx.Request("GET", url)
            return httpx.Response(200, json={"id": "profile"}, request=request)

    monkeypatch.setattr("modules.plugin_manager.httpx.AsyncClient", TimedAsyncClient)

    async def run() -> None:
        await asyncio.gather(
            FoxReloadClient("fox_private_api_key_123").me(),
            FoxReloadClient("fox_private_api_key_456").me(),
        )

    asyncio.run(run())
    assert len(calls_at) == 2
    assert abs(calls_at[1] - calls_at[0]) >= 0.19


def test_foxreload_falls_back_to_public_root_tree_when_name_filter_is_empty(monkeypatch) -> None:
    client = FoxReloadClient("fox_private_api_key_123")

    async def roots(self, name):
        return []

    calls = []
    async def tree(self, path, *, params=None):
        calls.append((path, params))
        if params == {"depth": 1}:
            return {"items": [{"id": "root-pubg", "slug": "pubg-mobile",
                               "name": "PUBG Mobile", "parentId": None,
                               "hasProducts": True, "inStockCount": 10, "tags": ["PUBG"]}]}
        return {"items": [{"id": "global", "slug": "global", "name": "Global",
                           "parentId": "root-pubg", "hasProducts": True,
                           "inStockCount": 10, "tags": ["GLOBAL"], "children": []}]}

    monkeypatch.setattr(FoxReloadClient, "_categories_by_name", roots)
    monkeypatch.setattr(FoxReloadClient, "_get", tree)
    categories = asyncio.run(client.categories_for_game("PUBG Mobile"))
    assert [row["id"] for row in categories] == ["root-pubg", "global"]
    assert calls[0] == ("/api/categories/tree", {"depth": 1})


def test_foxreload_lazy_category_tree_and_single_category_products(monkeypatch) -> None:
    _patch_client(monkeypatch)
    client = FoxReloadClient("fox_private_api_key_123")
    categories = asyncio.run(client.categories_for_game("PUBG Mobile"))
    assert len(categories) == 1
    assert categories[0]["id"] == "cat-pubg"
    assert categories[0]["game"] == "PUBG Mobile"
    assert categories[0]["path"] == "PUBG Mobile"
    products = asyncio.run(client.products_for_selected_category(
        "cat-pubg", game="PUBG Mobile", category_name="PUBG Mobile"))
    assert products["product_count"] == 2
    assert all(row["_pa_game"] == "PUBG Mobile" for row in products["products"])
    assert all(call[0] == "GET" for call in _FakeAsyncClient.calls)


def test_foxreload_manager_caches_category_tree_and_selected_products() -> None:
    from pathlib import Path
    from unittest.mock import patch
    from cryptography.fernet import Fernet
    from core.permissions import Feature
    from core.secret_store import EncryptedFileSecretStore
    from database.models import Plan
    from modules.plugin_manager import PluginManager
    from tests.base import A, Base

    class Case(Base):
        pass

    case = Case(methodName="runTest")
    case.setUp()
    try:
        case.give(A, Plan.ULTRA)
        secrets = EncryptedFileSecretStore(Path(case.tmp.name) / "fox-secrets", Fernet.generate_key())
        manager = PluginManager(case.repo, secrets)
        ctx = case.perms.authorize(A, Feature.PLUGINS)

        async def fake_me(self):
            return {"id": "fox-user", "isActive": True, "isVerified": True}

        async def fake_categories(self, game):
            return [{"id": "cat-pubg", "game": game, "name": "PUBG Mobile Global"}]

        async def fake_products(self, category_id, *, game, category_name):
            return {"currency": "RUB", "game": game, "category": {"id": category_id, "name": category_name},
                    "products": [{"id": "60uc", "name": "60 UC", "_pa_game": game,
                                  "_pa_category": category_name}], "product_count": 1}

        with patch("modules.plugin_manager.FoxReloadClient.me", fake_me):
            asyncio.run(manager.connect_foxreload(ctx, "fox_private_api_key_123", reauthorize=lambda: case.perms.authorize(A, Feature.PLUGINS, audit=False)))
        from datetime import datetime, timezone
        fresh = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Simulate Stage103 caches: recent timestamps, but no normalized tree metadata version.
        save_fox(ctx.scope, {
            "categories_by_game": {"PUBG Mobile": {"categories": [{"id": "cat-pubg",
                "game": "PUBG Mobile", "name": "Old category row"}], "loaded_at": fresh}},
            "products_by_category": {"cat-pubg": {"data": {"currency": "RUB",
                "game": "PUBG Mobile", "category": {"id": "cat-pubg", "name": "Old category row"},
                "products": [{"id": "old", "name": "old"}]}, "loaded_at": fresh}},
        })
        with patch("modules.plugin_manager.FoxReloadClient.categories_for_game", fake_categories), \
             patch("modules.plugin_manager.FoxReloadClient.products_for_selected_category", fake_products):
            categories = asyncio.run(manager.foxreload_catalog(ctx, game="PUBG Mobile"))
            products = asyncio.run(manager.foxreload_category_products(ctx, "cat-pubg"))
            assert categories["categories"][0]["id"] == "cat-pubg"
            assert products["products"][0]["name"] == "60 UC"
            cached = ctx.scope.get_provider_catalog_cache("foxreload_rest")["payload"]
            assert cached["categories_by_game"]["PUBG Mobile"]["tree_schema_version"] == 3
            assert cached["products_by_category"]["cat-pubg"]["metadata_schema_version"] == 2
    finally:
        case.tearDown()


def test_foxreload_lazy_categories_accept_bare_pubg_root(monkeypatch) -> None:
    client = FoxReloadClient("fox_private_api_key_123")
    searches: list[str] = []

    async def roots(self, name):
        searches.append(name)
        if name == "PUBG":
            return [{"id": "root-pubg", "name": "PUBG", "tags": ["UC", "Mobile"]}]
        return []

    async def tree(self, path, *, params=None):
        return {"items": [{"id": "uc-global", "name": "Global UC", "parentId": "root-pubg",
                           "hasProducts": True, "children": []}]}

    monkeypatch.setattr(FoxReloadClient, "_categories_by_name", roots)
    monkeypatch.setattr(FoxReloadClient, "_get", tree)
    rows = asyncio.run(client.categories_for_game("PUBG Mobile"))
    assert searches == ["PUBG Mobile", "PUBG"]
    assert [row["id"] for row in rows] == ["root-pubg", "uc-global"]


def test_foxreload_game_catalog_accepts_bare_pubg_but_rejects_new_state(monkeypatch) -> None:
    client = FoxReloadClient("fox_private_api_key_123")
    searches: list[str] = []

    async def roots(self, name):
        searches.append(name)
        if name == "PUBG":
            return [
                {"id": "pubg", "name": "PUBG", "tags": ["Mobile"]},
                {"id": "new-state", "name": "PUBG: New State"},
            ]
        return []

    async def products(self, category_id):
        return [{"id": f"product-{category_id}", "name": "60 UC", "price": "1"}]

    monkeypatch.setattr(FoxReloadClient, "_categories_by_name", roots)
    monkeypatch.setattr(FoxReloadClient, "_products_for_category", products)
    result = asyncio.run(client.game_catalog())
    assert {row["id"] for row in result["matched_categories"]} == {"pubg"}
    assert {row["id"] for row in result["products"]} == {"product-pubg"}
    assert searches[:2] == ["PUBG Mobile", "PUBG"]


def test_foxreload_discovers_game_inside_generic_folder_after_empty_or_irrelevant_filter(monkeypatch):
    """Recorded public schema: root tree items with nested children (depth up to 3)."""
    client = FoxReloadClient("synthetic_key_never_sent")
    async def roots(self, name):
        return [{"id":"generic","name":"Игровые пополнения","slug":"games"}]
    async def tree(self, path, *, params=None):
        assert path == "/api/categories/tree"
        if params == {"depth": 1}:
            return {"items":[{"id":"generic","name":"Игры","slug":"games"}]}
        if params == {"depth": 3}:
            return {"items":[{"id":"generic","name":"Игры","children":[
                {"id":"roblox","name":"Роблокс","slug":"roblox","children":[
                    {"id":"global","name":"Глобальный","hasProducts":True}
                ]},{"id":"unrelated","name":"Steam","slug":"steam"}
            ]}]}
        if params == {"parentId":"roblox","depth":3}:
            return {"items":[{"id":"global","name":"Глобальный","hasProducts":True}]}
        pytest.fail(f"unexpected read {path} params={params}")
    monkeypatch.setattr(FoxReloadClient, "_categories_by_name", roots)
    monkeypatch.setattr(FoxReloadClient, "_get", tree)
    rows = asyncio.run(client.categories_for_game("Roblox"))
    assert [row["id"] for row in rows] == ["roblox","global"]
    assert all(row["game"] == "Roblox" for row in rows)


def test_foxreload_matches_hyphen_slug_and_localized_game(monkeypatch):
    client=FoxReloadClient("synthetic_key_never_sent")
    async def roots(self,name):
        return [{"id":"ml","name":"Мобильные легенды","slug":"mobile-legends"}]
    async def tree(self,path,*,params=None):
        return {"items":[]}
    monkeypatch.setattr(FoxReloadClient,"_categories_by_name",roots)
    monkeypatch.setattr(FoxReloadClient,"_get",tree)
    rows=asyncio.run(client.categories_for_game("Mobile Legends"))
    assert [row["id"] for row in rows]==["ml"]
