from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from database.engine import Database
from database.repository import Repository
from modules.plugin_manager import PluginError, YuPayClient, YuPayProviderPlugin


class _FakeAsyncClient:
    calls: list[tuple[str, str, dict[str, str]]] = []
    response_body: Any = {}
    status_code = 200

    def __init__(self, *, timeout: float):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url: str, *, headers: dict[str, str]):
        self.calls.append(("GET", url, headers))
        request = httpx.Request("GET", url)
        return httpx.Response(self.status_code, json=self.response_body, request=request)


def test_yupay_client_requires_new_api_key() -> None:
    with pytest.raises(ValueError):
        YuPayClient("ypm_old_key")


def test_yupay_client_accepts_new_api_key() -> None:
    client = YuPayClient("ypk_example_key_123456")
    assert client.base_url == "https://api.yupay.uz"


def test_yupay_me_uses_bearer_get_and_filters_profile(monkeypatch) -> None:
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.status_code = 200
    _FakeAsyncClient.response_body = {
        "balance_usd": "12.30", "merchant_id": 42, "status": "active", "title": "Shop",
        "api_key": "must_not_escape",
    }
    monkeypatch.setattr("modules.plugin_manager.httpx.AsyncClient", _FakeAsyncClient)

    result = asyncio.run(YuPayClient("ypk_private_test_key").me())

    assert result == {"balance_usd": "12.30", "merchant_id": 42, "status": "active", "title": "Shop"}
    method, url, headers = _FakeAsyncClient.calls[0]
    assert method == "GET"
    assert url == "https://api.yupay.uz/merchant/v1/me"
    assert headers["Authorization"] == "Bearer ypk_private_test_key"


def test_yupay_catalog_validates_nested_shape(monkeypatch) -> None:
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.status_code = 200
    _FakeAsyncClient.response_body = {
        "brands": [{"name": "PUBG Mobile", "products": [
            {"name": "UC", "skus": [{"name": "60 UC", "price_usd": "0.50"}]}
        ]}]
    }
    monkeypatch.setattr("modules.plugin_manager.httpx.AsyncClient", _FakeAsyncClient)

    result = asyncio.run(YuPayClient("ypk_example_key_123456").catalog())
    assert result["brands"][0]["products"][0]["skus"][0]["price_usd"] == "0.50"
    assert _FakeAsyncClient.calls[0][0] == "GET"
    assert _FakeAsyncClient.calls[0][1].endswith("/merchant/v1/catalog")

    _FakeAsyncClient.response_body = {"brands": [{"products": [{"skus": ["not-a-sku"]}]}]}
    with pytest.raises(PluginError, match="некорректную структуру SKU"):
        asyncio.run(YuPayClient("ypk_example_key_123456").catalog())


def test_yupay_rate_limit_and_redirect_are_rejected(monkeypatch) -> None:
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.status_code = 429
    _FakeAsyncClient.response_body = {"error": "rate limit"}
    monkeypatch.setattr("modules.plugin_manager.httpx.AsyncClient", _FakeAsyncClient)
    with pytest.raises(PluginError) as rate_error:
        asyncio.run(YuPayClient("ypk_example_key_123456").me())
    assert rate_error.value.code == "rate_limited"
    assert rate_error.value.retry_after == 5

    _FakeAsyncClient.status_code = 302
    with pytest.raises(PluginError) as redirect_error:
        asyncio.run(YuPayClient("ypk_example_key_123456").me())
    assert redirect_error.value.code == "unexpected_redirect"


def test_yupay_provider_rejects_all_write_actions() -> None:
    client = YuPayClient("ypk_example_key_123456")
    provider = YuPayProviderPlugin(lambda _ctx: client)
    with pytest.raises(PluginError) as error:
        asyncio.run(provider.execute(object(), "order_create", {}, "operation"))
    assert error.value.code == "read_only"
    with pytest.raises(PluginError):
        asyncio.run(provider.execute(object(), "catalog_read", {"unexpected": True}, "operation"))


def test_provider_catalog_cache_is_user_scoped_and_keeps_last_good_snapshot(tmp_path) -> None:
    db = Database(tmp_path / "cache.sqlite")
    db.migrate()
    repo = Repository(db)
    user_a = repo.get_or_create_user(910001)
    user_b = repo.get_or_create_user(910002)
    scope_a = repo.scope(user_a.id)
    scope_b = repo.scope(user_b.id)

    saved = scope_a.save_provider_catalog_cache("yupay_reseller", {"brands": [{"name": "PUBG"}]})
    assert saved["sync_status"] == "ok"
    failed = scope_a.mark_provider_catalog_sync_error("yupay_reseller", "upstream_error")
    assert failed["sync_status"] == "error"
    assert failed["last_success_at"] == saved["last_success_at"]
    assert failed["payload"] == {"brands": [{"name": "PUBG"}]}
    assert scope_b.get_provider_catalog_cache("yupay_reseller") is None
