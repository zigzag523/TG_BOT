from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from modules.plugin_manager import PluginError, ReSellCodesClient, ReSellCodesProviderPlugin

API_KEY = "rsc_live_" + "a" * 48


class _FakeAsyncClient:
    calls: list[tuple[str, str, dict[str, Any], dict[str, str]]] = []

    def __init__(self, *, timeout: float, follow_redirects: bool = False):
        self.timeout = timeout
        self.follow_redirects = follow_redirects

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url: str, *, params: dict[str, Any] | None, headers: dict[str, str]):
        params = dict(params or {})
        self.calls.append(("GET", url, params, dict(headers)))
        path = url.split("https://resell.codes/api/v1", 1)[-1]
        if path == "/me":
            body = {"nickname": "seller", "status": "ACTIVE", "balance_usd": "0.0000", "api_key": "do-not-return"}
        elif path == "/top-ups/brands":
            if params.get("q") == "PUBG Mobile":
                body = {"object": "list", "data": [{"brand": "PUBG Mobile", "subcategories": [
                    {"category_id": "pubg_mobile_auto", "name": "PUBG Mobile (Auto)", "region": "GLOBAL", "variant": "Auto"},
                    {"category_id": "pubg_mobile_fast", "name": "PUBG Mobile (Fast)", "region": "GLOBAL", "variant": "Fast"},
                ]}]}
            else:
                body = {"object": "list", "data": []}
        elif path.endswith("/offers"):
            body = {"object": "top_up_offers", "fields": [{"key": "player_id", "label": "Player ID"}],
                    "offers": [{"offer_id": "60_uc", "name": "60 UC", "price_usd": "0.9161"}]}
        elif path == "/gift-cards/categories":
            body = {"object": "list", "data": [{"category_id": "roblox_ru", "name": "Roblox (RU)"}]}
        elif path.endswith("/cards"):
            body = {"object": "gift_card_offers", "offers": [
                {"card_id": "199_robux", "name": "199 Robux", "price_usd": "2.8100", "stock": 5}
            ]}
        else:
            body = {"object": "list", "data": []}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))


def _patch_client(monkeypatch) -> None:
    _FakeAsyncClient.calls = []
    monkeypatch.setattr("modules.plugin_manager.httpx.AsyncClient", _FakeAsyncClient)
    async def no_wait(_fingerprint: str) -> None:
        return None
    monkeypatch.setattr("modules.plugin_manager._resellcodes_wait_rate_slot", no_wait)


def test_resellcodes_key_format_and_profile_sanitization(monkeypatch) -> None:
    _patch_client(monkeypatch)
    with pytest.raises(ValueError):
        ReSellCodesClient("not-a-real-key")
    profile = asyncio.run(ReSellCodesClient(API_KEY).me())
    assert profile == {"nickname": "seller", "status": "ACTIVE", "balance_usd": "0.0000"}
    method, url, _, headers = _FakeAsyncClient.calls[0]
    assert method == "GET"
    assert url.endswith("/me")
    assert headers["Authorization"] == f"Bearer {API_KEY}"
    assert all(call[0] == "GET" for call in _FakeAsyncClient.calls)


def test_resellcodes_catalog_keeps_region_mode_currency_and_separate_fulfillment(monkeypatch) -> None:
    _patch_client(monkeypatch)
    result = asyncio.run(ReSellCodesClient(API_KEY).game_catalog())
    assert result["currency"] == "USD"
    assert result["game_count"] == 2
    assert result["sku_count"] == 3
    pubg = next(row for row in result["offers"] if row["game"] == "PUBG Mobile")
    assert pubg["region"] == "GLOBAL"
    assert pubg["variant"] == "Auto"
    assert pubg["fulfillment_type"] == "direct_topup"
    assert pubg["price_usd"] == "0.9161"
    roblox = next(row for row in result["offers"] if row["game"] == "Roblox")
    assert roblox["fulfillment_type"] == "gift_card_code"
    assert roblox["stock"] == 5
    assert all(call[0] == "GET" for call in _FakeAsyncClient.calls)
    assert not any("/order" in call[1] for call in _FakeAsyncClient.calls)


def test_resellcodes_provider_refuses_all_non_read_actions() -> None:
    provider = ReSellCodesProviderPlugin(lambda _ctx: ReSellCodesClient(API_KEY))
    with pytest.raises(PluginError, match="отключены"):
        asyncio.run(provider.execute(object(), "create_order", {}, "read-only"))
    with pytest.raises(PluginError):
        asyncio.run(provider.execute(object(), "catalog_read", {"category_id": "x"}, "read-only"))


def test_resellcodes_connect_uses_encrypted_user_scoped_secret_and_disconnects(monkeypatch) -> None:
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
        secrets = EncryptedFileSecretStore(Path(case.tmp.name) / "resell-secrets", Fernet.generate_key())
        manager = PluginManager(case.repo, secrets)
        ctx = case.perms.authorize(A, Feature.PLUGINS)
        _patch_client(monkeypatch)
        result = asyncio.run(manager.connect_resellcodes(ctx, API_KEY, reauthorize=lambda: case.perms.authorize(A, Feature.PLUGINS, audit=False)))
        assert result["connected"] is True
        row = case.repo.get_plugin_connection(ctx.user_id, "resellcodes_rest")
        assert row is not None
        assert secrets.get(row["secret_ref"], ctx.user_id) == API_KEY
        other_user = case.repo.find_user_by_telegram_id(B)
        assert other_user is not None
        assert case.repo.get_plugin_connection(other_user.id, "resellcodes_rest") is None
        assert manager.disconnect(ctx, "resellcodes_rest", reauthorize=lambda: case.perms.authorize(A, Feature.PLUGINS, audit=False)) is True
        with pytest.raises(SecretNotFound):
            secrets.get(row["secret_ref"], ctx.user_id)
    finally:
        case.tearDown()


def test_resellcodes_lazy_categories_do_not_expand_entire_catalog(monkeypatch) -> None:
    _patch_client(monkeypatch)
    client = ReSellCodesClient(API_KEY)
    categories = asyncio.run(client.categories_for_game("PUBG Mobile"))
    assert [row["category_id"] for row in categories] == ["pubg_mobile_auto", "pubg_mobile_fast"]
    assert categories[0]["region"] == "GLOBAL"
    assert categories[0]["variant"] == "Auto"
    assert all(call[0] == "GET" for call in _FakeAsyncClient.calls)
    assert len(_FakeAsyncClient.calls) == 1


def test_resellcodes_lazy_categories_accept_bare_pubg_brand(monkeypatch) -> None:
    _patch_client(monkeypatch)
    client = ReSellCodesClient(API_KEY)
    queries = []

    async def list_brands(_path: str, *, query: str):
        queries.append(query)
        if query == "PUBG":
            return [{"brand": "PUBG", "subcategories": [{
                "category_id": "pubg_uc_global", "name": "PUBG UC Global Auto",
            }]}]
        return []

    client._list_all = list_brands
    categories = asyncio.run(client.categories_for_game("PUBG Mobile"))
    assert queries == ["PUBG Mobile", "PUBG"]
    assert len(categories) == 1
    assert categories[0]["game"] == "PUBG Mobile"
    assert categories[0]["category_id"] == "pubg_uc_global"
    assert categories[0]["region"] == "GLOBAL"


def test_resellcodes_pubg_alias_rejects_desktop_brand() -> None:
    from modules.plugin_manager import _resellcodes_brand_matches
    assert _resellcodes_brand_matches("PUBG Mobile", "PUBG")
    assert _resellcodes_brand_matches("PUBG Mobile", "PUBG Mobile")
    assert not _resellcodes_brand_matches("PUBG Mobile", "PUBG PC")
    assert not _resellcodes_brand_matches("PUBG Mobile", "PUBG Steam")


def test_resellcodes_fetches_offers_only_for_selected_category(monkeypatch) -> None:
    _patch_client(monkeypatch)
    client = ReSellCodesClient(API_KEY)
    offers = asyncio.run(client.category_offers("pubg_mobile_auto"))
    assert offers["currency"] == "USD"
    assert offers["offers"] == [{"offer_id": "60_uc", "name": "60 UC", "price_usd": "0.9161", "stock": None}]
    assert len(_FakeAsyncClient.calls) == 1
    assert _FakeAsyncClient.calls[0][1].endswith("/top-ups/categories/pubg_mobile_auto/offers")
    assert all(call[0] == "GET" for call in _FakeAsyncClient.calls)


def test_resellcodes_category_id_is_validated_before_request(monkeypatch) -> None:
    _patch_client(monkeypatch)
    client = ReSellCodesClient(API_KEY)
    with pytest.raises(ValueError):
        asyncio.run(client.category_offers("../../orders"))
    assert _FakeAsyncClient.calls == []


def test_resellcodes_manager_caches_categories_and_selected_offers_per_user(monkeypatch) -> None:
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
        secrets = EncryptedFileSecretStore(Path(case.tmp.name) / "resell-secrets", Fernet.generate_key())
        manager = PluginManager(case.repo, secrets)
        ctx = case.perms.authorize(A, Feature.PLUGINS)
        _patch_client(monkeypatch)
        asyncio.run(manager.connect_resellcodes(ctx, API_KEY, reauthorize=lambda: case.perms.authorize(A, Feature.PLUGINS, audit=False)))

        games = asyncio.run(manager.resellcodes_catalog(ctx))
        assert games["supported_games"] == ["PUBG Mobile", "Mobile Legends", "Free Fire", "Roblox", "Genshin Impact"]
        categories = asyncio.run(manager.resellcodes_catalog(ctx, game="PUBG Mobile"))
        assert len(categories["categories"]) == 2
        offers = asyncio.run(manager.resellcodes_category_offers(ctx, "pubg_mobile_auto"))
        assert offers["offers"][0]["name"] == "60 UC"

        cached = ctx.scope.get_provider_catalog_cache("resellcodes_rest")
        payload = cached["payload"]
        assert "topups:PUBG Mobile" in payload["categories_by_game"]
        assert "topups:pubg_mobile_auto" in payload["offers_by_category"]
        assert all(call[0] == "GET" for call in _FakeAsyncClient.calls)
    finally:
        case.tearDown()
