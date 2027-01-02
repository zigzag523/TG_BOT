from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from modules.plugin_manager import G2BulkClient, G2BulkPublicProviderPlugin, PluginError


class _FakeAsyncClient:
    calls: list[tuple[str, str, dict[str, str]]] = []
    status_code = 200
    response_headers: dict[str, str] = {}

    def __init__(self, *, timeout: float, follow_redirects: bool = False):
        self.timeout = timeout
        self.follow_redirects = follow_redirects

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url: str, *, headers: dict[str, str]):
        self.calls.append(("GET", url, dict(headers)))
        if url.endswith("/v1/games"):
            body: Any = {"success": True, "games": [
                {"code": "pubgm", "name": "PUBG"},
                {"code": "mlbb", "name": "Mobile Legends"},
                {"code": "freefire_europe", "name": "Freefire Europe"},
                {"code": "roblox", "name": "Roblox"},
                {"code": "genshin", "name": "Genshin Impact"},
                {"code": "pubg_new_state", "name": "PUBG: New State"},
                {"code": "mla", "name": "Mobile Legends Adventure"},
                {"code": "ffmax", "name": "Free Fire MAX"},
            ]}
        elif url.endswith("/v1/category"):
            body = {"success": True, "categories": [{"id": 1, "title": "PUBG Mobile UC Vouchers",
                    "product_count": 11}]}
        elif url.endswith("/v1/products"):
            body = {"success": True, "products": [{"id": 10, "title": "60 UC Voucher",
                    "category_id": 1, "category_title": "PUBG Mobile UC Vouchers",
                    "unit_price": 0.84, "stock": 1006}]}
        else:
            code = url.rsplit("/", 2)[-2]
            body = {"success": True, "game": {"code": code, "name": code},
                    "catalogues": [{"id": 1, "name": "60 UC", "amount": 0.88}]}
        request = httpx.Request("GET", url)
        return httpx.Response(self.status_code, json=body, headers=self.response_headers, request=request)


def _patch_client(monkeypatch) -> None:
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.status_code = 200
    _FakeAsyncClient.response_headers = {}
    monkeypatch.setattr("modules.plugin_manager.httpx.AsyncClient", _FakeAsyncClient)


def test_g2bulk_catalog_is_public_get_only_and_targets_supported_games(monkeypatch) -> None:
    _patch_client(monkeypatch)
    result = asyncio.run(G2BulkClient().game_catalog())
    assert result["game_count"] == 5
    assert result["sku_count"] == 5
    assert result["currency"] is None
    assert result["stock_available"] is False
    assert result["catalog_schema_version"] == 3
    assert result["category_count"] == 1
    assert result["categories"][0]["title"] == "PUBG Mobile UC Vouchers"
    assert result["product_count"] == 1
    assert result["products"][0]["title"] == "60 UC Voucher"
    assert result["games"][0]["target_game"] == "PUBG Mobile"
    assert result["games"][0]["code"] == "pubgm"
    assert result["products"][0]["stock"] == 1006
    assert result["products"][0]["currency"] == "USD"
    assert all(item["currency"] == "USD" for game in result["games"] for item in game["catalogues"])
    assert all(game["code"] not in ("mla","ffmax") for game in result["games"])
    assert "PUBG: New State" not in str(result)
    assert all(method == "GET" for method, _, _ in _FakeAsyncClient.calls)
    assert all("X-API-Key" not in headers for _, _, headers in _FakeAsyncClient.calls)
    assert _FakeAsyncClient.calls[0][1] == "https://api.g2bulk.com/v1/games"
    assert "https://api.g2bulk.com/v1/category" in [url for _, url, _ in _FakeAsyncClient.calls]
    assert "https://api.g2bulk.com/v1/products" in [url for _, url, _ in _FakeAsyncClient.calls]
    assert all(url.startswith("https://api.g2bulk.com/v1/games/") and url.endswith("/catalogue")
               for _, url, _ in _FakeAsyncClient.calls if "/catalogue" in url)




def test_g2bulk_preserves_explicit_catalogue_currency() -> None:
    client = G2BulkClient()

    async def get(path: str):
        if path == "/v1/games":
            return {"success": True, "games": [{"code": "pubgm", "name": "PUBG Mobile"}]}
        if path == "/v1/category":
            return {"success": True, "categories": []}
        if path == "/v1/products":
            return {"success": True, "products": []}
        return {"success": True, "currency": "usd", "game": {"name": "PUBG Mobile", "code": "pubgm"},
                "catalogues": [{"id": 1, "name": "60 UC", "amount": 0.88}]}

    client._get = get
    result = asyncio.run(client.game_catalog())
    assert result["games"][0]["currency"] == "USD"
    assert result["games"][0]["catalogues"][0]["currency"] == "USD"

def test_g2bulk_rejects_bad_catalogue_amount(monkeypatch) -> None:
    _patch_client(monkeypatch)
    original = _FakeAsyncClient.get

    async def invalid_amount(self, url: str, *, headers: dict[str, str]):
        response = await original(self, url, headers=headers)
        if url.endswith("/catalogue"):
            response = httpx.Response(200, json={"success": True, "game": {"code": "pubgm", "name": "PUBG Mobile"},
                "catalogues": [{"id": 1, "name": "bad", "amount": "NaN"}]},
                request=httpx.Request("GET", url))
        return response

    monkeypatch.setattr(_FakeAsyncClient, "get", invalid_amount)
    with pytest.raises(PluginError, match="некорректную цену"):
        asyncio.run(G2BulkClient().game_catalog())


@pytest.mark.parametrize("conflict", ["wrong_game_code", "wrong_game_name", "topup_currency", "wallet_currency",
                                      "voucher_currency"])
def test_g2bulk_rejects_conflicting_identity_or_documented_currency(conflict):
    client = G2BulkClient()
    async def get(path):
        if path == "/v1/games":
            return {"success": True, "games": [{"code": "mlbb", "name": "Mobile Legends"}]}
        if path == "/v1/category":
            return {"success": True, "categories": []}
        if path == "/v1/products":
            return {"success": True, "products": [{"id": 1, "unit_price": 1, "currency": "RUB"}]
                    if conflict == "voucher_currency" else []}
        game = {"name": "Mobile Legends", "code": "mlbb"}
        item = {"id": 2, "name": "60 Diamonds", "amount": 0.88}
        response = {"success": True, "game": game, "catalogues": [item]}
        if conflict == "wrong_game_code":
            game["code"] = "other"
        elif conflict == "wrong_game_name":
            game["name"] = "Mobile Legends Adventure"
        elif conflict == "topup_currency":
            item["currency"] = "EUR"
        elif conflict == "wallet_currency":
            response["currency"] = "RUB"
        return response
    client._get = get
    with pytest.raises(PluginError) as err:
        asyncio.run(client.game_catalog())
    assert err.value.code == ("game_mismatch" if conflict.startswith("wrong") else "currency_conflict")


def test_g2bulk_public_provider_has_no_write_actions() -> None:
    provider = G2BulkPublicProviderPlugin()
    with pytest.raises(PluginError, match="только для чтения"):
        asyncio.run(provider.execute(object(), "create_order", {}, "read-only"))
    with pytest.raises(PluginError):
        asyncio.run(provider.execute(object(), "catalog_read", {"game": "pubgm"}, "read-only"))
