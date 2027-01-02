"""External plugin integration layer. Credentials are encrypted in SecretStore; modules use UserContext."""
from __future__ import annotations

import asyncio
import hashlib
import uuid
import json
import re
import threading
import time
import weakref
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Callable
from urllib.parse import quote

import httpx

from core.deal_safety import QUANTITY_REVIEW, requires_manual_delivery
from core.permissions import UserContext
from core.provider_owner import supplier_owner_guard
from core.identifiers import is_uuid
from core.connections import SecretStore
from core.secret_store import SecretStoreError
from plugins.contracts import ProviderPlugin
from plugins.g2bulk_steam import SteamGifts
from plugins.g2bulk_fields import enrich_topups
from modules.steamru_gifts import SteamRuGifts
from modules.platform_vouchers import GIFT_QUERIES, brand_of
from plugins.registry import registry as provider_registry
from plugins.procurement_readiness import public_procurement_readiness
from modules.partner_catalogs import PROVIDERS as PARTNERS, scoped_key

KOSell_BASE_URL = "https://ru.kosell.store/api/v1"

# Переиспользуемые HTTP-клиенты на event loop: keep-alive и TLS-сессия вместо
# нового handshake на каждый запрос каталога поставщика.
_HTTP_POOLS: "weakref.WeakKeyDictionary[object, dict]" = weakref.WeakKeyDictionary()


def _shared_http_client(*, timeout: float, follow_redirects: bool = False) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    pool = _HTTP_POOLS.get(loop)
    if pool is None:
        pool = {}
        _HTTP_POOLS[loop] = pool
    key = (httpx.AsyncClient, float(timeout), bool(follow_redirects))
    client = pool.get(key)
    if client is None or getattr(client, "is_closed", False):
        if follow_redirects:
            client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        else:
            client = httpx.AsyncClient(timeout=timeout)
        pool[key] = client
    return client


async def _catalog_cache_get(scope, key: str):
    return await asyncio.to_thread(scope.get_provider_catalog_cache, key)


async def _catalog_cache_save(scope, key: str, payload: dict):
    return await asyncio.to_thread(scope.save_provider_catalog_cache, key, payload)


async def _catalog_cache_error(scope, key: str, code: str):
    return await asyncio.to_thread(scope.mark_provider_catalog_sync_error, key, code)


class PluginError(RuntimeError):
    def __init__(self, code: str, message: str = "Внешний плагин временно недоступен.", *, status: int | None = None,
                 retry_after: int | None = None):
        super().__init__(message)
        self.code, self.status, self.retry_after = code, status, retry_after


def _kosell_store_revision(ctx: UserContext, row: dict | None, *, bound_background: bool) -> str:
    """Bind credentials to a concrete store, without retiming operation UUIDs."""
    row = row if row is not None else ctx.scope.get_plugin_connection("kosell_rentals")
    if not row or row.get("status") != "active" or not row.get("secret_ref"):
        raise PluginError("not_connected", "Сначала подключите KOSell API ключ.")
    if not bound_background:
        selected = ctx.scope.get_settings().get("active_connection_id")
        if selected is not None and selected != ctx.scope.connection_id:
            raise PluginError("connection_changed", "Активный магазин изменился.")
    store = ctx.scope.get_connection(ctx.scope.connection_id) if ctx.scope.connection_id is not None else None
    if ctx.scope.connection_id is not None and store is None:
        raise PluginError("connection_changed", "Магазин больше недоступен.")
    if bound_background and (ctx.scope.user_id != ctx.user_id or row.get("user_id") != ctx.user_id
            or not store or store.user_id != ctx.user_id or store.status != "active"
            or not store.playerok_account_id or not store.credentials_ref):
        raise PluginError("connection_changed", "Подключение магазина больше не подтверждено.")
    identity = [ctx.user_id, ctx.scope.connection_id, getattr(store, "playerok_account_id", None),
                getattr(store, "credentials_ref", None), row["secret_ref"]]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def kosell_connection_revision(ctx: UserContext, row: dict | None = None) -> str:
    """Manual UI binding: the selected store must still match."""
    return _kosell_store_revision(ctx, row, bound_background=False)


def _kosell_background_revision(ctx: UserContext, row: dict | None = None) -> str:
    """Scheduler/listener binding: exact bound authenticated store, not the UI selection."""
    return _kosell_store_revision(ctx, row, bound_background=True)


def normalize_kosell_cap(value: str) -> str:
    """Explicit maximum debit in the selected wallet. Never round up."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,4})?", value):
        raise ValueError("Укажите максимальное списание (до 4 десятичных знаков).")
    amount = Decimal(value)
    if amount <= 0:
        raise ValueError("Максимальное списание должно быть больше нуля.")
    return format(amount.normalize(), "f")


def _catalog_entry_fresh(entry: Any, *, minutes: int) -> bool:
    if not isinstance(entry, dict):
        return False
    raw = entry.get("loaded_at")
    if not isinstance(raw, str):
        return False
    try:
        loaded = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    return datetime.now(timezone.utc) - loaded < timedelta(minutes=minutes)


PLUGIN_SPECS = provider_registry.all()

YUPAY_BASE_URL = "https://api.yupay.uz"


class YuPayClient:
    """Read-only YuPay Merchant API adapter. No order/write endpoints are exposed."""

    def __init__(self, api_key: str, *, base_url: str = YUPAY_BASE_URL, timeout: float = 20.0):
        if not isinstance(api_key, str) or not api_key.startswith("ypk_") or any(ch.isspace() for ch in api_key):
            raise ValueError("Ожидается новый API-ключ YuPay формата ypk_…")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)

    async def _get(self, path: str) -> dict:
        try:
            client = _shared_http_client(timeout=self.timeout)
            response = await client.get(
                f"{self.base_url}{path}",
                headers={"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"},
            )
        except httpx.RequestError as exc:
            raise PluginError("network_error", "YuPay временно недоступен.") from exc
        if 300 <= response.status_code < 400:
            raise PluginError("unexpected_redirect", "YuPay вернул неожиданный redirect.", status=response.status_code)
        if len(response.content) > 20 * 1024 * 1024:
            raise PluginError("response_too_large", "Ответ YuPay превышает допустимый размер.", status=response.status_code)
        if response.status_code == 429:
            try:
                retry_after = max(1, int(response.headers.get("Retry-After", "5")))
            except ValueError:
                retry_after = 5
            raise PluginError("rate_limited", "YuPay ограничил частоту запросов.", status=429,
                              retry_after=retry_after)
        if response.status_code in (401, 403):
            raise PluginError("auth_failed", "YuPay отклонил API-ключ или доступ к каталогу.",
                              status=response.status_code)
        if response.status_code >= 500:
            raise PluginError("upstream_error", "Ошибка сервера YuPay.", status=response.status_code)
        try:
            data = response.json()
        except ValueError as exc:
            raise PluginError("invalid_response", "YuPay вернул некорректный JSON.") from exc
        if response.status_code >= 400:
            raise PluginError("request_rejected", "YuPay отклонил запрос.", status=response.status_code)
        if not isinstance(data, dict):
            raise PluginError("invalid_response", "YuPay вернул неожиданный формат ответа.")
        return data

    async def roblox_evidence(self) -> dict:
        from modules.yupay_readiness import inspect_catalog
        return await inspect_catalog(self._api_key)

    async def me(self) -> dict:
        data = await self._get("/merchant/v1/me")
        return {key: data.get(key) for key in ("balance_usd", "merchant_id", "status", "title")}

    async def catalog(self) -> dict:
        data = await self._get("/merchant/v1/catalog")
        brands = data.get("brands")
        if not isinstance(brands, list):
            raise PluginError("invalid_catalog", "YuPay вернул каталог без списка brands.")
        normalized_brands: list[dict[str, Any]] = []
        for brand in brands:
            if not isinstance(brand, dict) or not isinstance(brand.get("products", []), list):
                raise PluginError("invalid_catalog", "YuPay вернул некорректную структуру бренда.")
            normalized_brand = dict(brand)
            normalized_products: list[dict[str, Any]] = []
            for product in brand.get("products", []):
                if not isinstance(product, dict) or not isinstance(product.get("skus", []), list):
                    raise PluginError("invalid_catalog", "YuPay вернул некорректную структуру товара.")
                normalized_product = dict(product)
                normalized_skus: list[dict[str, Any]] = []
                for sku in product.get("skus", []):
                    if not isinstance(sku, dict):
                        raise PluginError("invalid_catalog", "YuPay вернул некорректную структуру SKU.")
                    normalized_skus.append(dict(sku))
                normalized_product["skus"] = normalized_skus
                normalized_products.append(normalized_product)
            normalized_brand["products"] = normalized_products
            normalized_brands.append(normalized_brand)
        return {"brands": normalized_brands}

    async def catalog_v2(self, *, game: str, prior=None) -> dict:
        from modules.yupay_catalog import read_catalog
        from modules.yupay_readiness import _Unavailable
        try:
            return await read_catalog(self._api_key, self.base_url, self.timeout, game, prior=prior)
        except _Unavailable as exc:
            code = "auth_failed" if str(exc) == "access_denied" else str(exc)
            raise PluginError(code, "Каталог YuPay недоступен.") from exc
        except (TimeoutError, httpx.HTTPError) as exc:
            raise PluginError("network_error", "YuPay временно недоступен.") from exc
        except (ValueError, RecursionError, OverflowError) as exc:
            raise PluginError("invalid_catalog", "Не удалось подтвердить каталог YuPay.") from exc


class YuPayProviderPlugin(ProviderPlugin):
    """ProviderPlugin adapter exposing strictly read-only YuPay actions."""
    key = "yupay_reseller"
    title = "YuPay Reseller"

    def __init__(self, client_factory):
        self._client_factory = client_factory

    async def health(self, ctx: UserContext) -> dict[str, Any]:
        return await self._client_factory(ctx).me()

    async def execute(self, ctx: UserContext, action: str, payload: dict[str, Any],
                      operation_key: str) -> dict[str, Any]:
        if action == "catalog_read" and isinstance(payload, dict) and set(payload) == {"game", "prior"}:
            return await self._client_factory(ctx).catalog_v2(game=payload["game"], prior=payload["prior"])
        if payload not in ({}, None):
            raise PluginError("read_only", "YuPay поддерживает только чтение каталога и профиля.")
        client = self._client_factory(ctx)
        if action == "profile_read":
            return await client.me()
        if action == "catalog_read":
            return await client.catalog()
        raise PluginError("read_only", "Заказы и другие изменяющие действия YuPay отключены.")


def _provider_game_name_matches(game: str, value: Any) -> bool:
    """Match provider catalogue names while keeping PUBG Mobile separate from PUBG PC/New State."""
    if not isinstance(value, str) or not value.strip():
        return False
    if game == "PUBG Mobile":
        normalized = re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
        tokens = set(normalized.split())
        compact = normalized.replace(" ", "")
        if {"pc", "steam", "desktop", "new", "state"} & tokens:
            return False
        return "pubg" in tokens or compact in {"pubgm", "pubgmobile"}
    aliases = {
        "Mobile Legends": ("mobile legends", "mlbb", "мобильные легенды"),
        "Free Fire": ("free fire", "фри фаер", "фри файер"),
        "Roblox": ("roblox", "robux", "роблокс", "робукс", "робуксы"),
        "Genshin Impact": ("genshin impact", "геншин импакт", "genshin"),
    }
    words = " " + re.sub(r"[^\w]+", " ", value.casefold()).replace("_", " ").strip() + " "
    return any(" " + alias + " " in words for alias in aliases.get(game, (game.casefold(),)))


FOXRELOAD_BASE_URL = "https://public-api.foxreload.com"
FOXRELOAD_GAME_QUERIES: tuple[tuple[str, str], ...] = (
    ("PUBG Mobile", "PUBG Mobile"),
    ("Mobile Legends", "Mobile Legends"),
    ("Free Fire", "Free Fire"),
    ("Roblox", "Roblox"),
    ("Genshin Impact", "Genshin Impact"),
)

_FOXRELOAD_RATE_LOCK = threading.Lock()
_FOXRELOAD_NEXT_REQUEST_AT = 0.0


async def _foxreload_wait_global_rate_slot() -> None:
    """Reserve process-wide request slots so several user clients share FoxReload's IP limit."""
    global _FOXRELOAD_NEXT_REQUEST_AT
    with _FOXRELOAD_RATE_LOCK:
        now = time.monotonic()
        delay = max(0.0, _FOXRELOAD_NEXT_REQUEST_AT - now)
        _FOXRELOAD_NEXT_REQUEST_AT = max(now, _FOXRELOAD_NEXT_REQUEST_AT) + 0.21
    if delay > 0:
        await asyncio.sleep(delay)


class FoxReloadClient:
    """FoxReload public API adapter. Only GET methods are intentionally exposed."""

    def __init__(self, api_key: str, *, base_url: str = FOXRELOAD_BASE_URL, timeout: float = 25.0):
        if not isinstance(api_key, str) or not 8 <= len(api_key.strip()) <= 512 or any(ch.isspace() for ch in api_key):
            raise ValueError("Некорректный API-ключ FoxReload.")
        self._api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.before_send = None

    async def _get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        if not path.startswith("/api/") or ".." in path:
            raise PluginError("invalid_endpoint", "Недопустимый адрес FoxReload API.")
        # FoxReload documents an edge limit of 5 requests/second per IP.
        # The limiter is shared across users/clients because the provider sees one server IP.
        await _foxreload_wait_global_rate_slot()
        if self.before_send is not None:
            self.before_send()
        try:
            client = _shared_http_client(timeout=self.timeout, follow_redirects=False)
            response = await client.get(
                f"{self.base_url}{path}", params=params,
                headers={"X-API-Key": self._api_key, "X-Language": "ru", "X-Currency": "rub",
                         "Accept": "application/json"},
            )
        except httpx.RequestError as exc:
            raise PluginError("network_error", "FoxReload временно недоступен.") from exc
        if 300 <= response.status_code < 400:
            raise PluginError("unexpected_redirect", "FoxReload вернул неожиданный redirect.", status=response.status_code)
        if len(response.content) > 20 * 1024 * 1024:
            raise PluginError("response_too_large", "Ответ FoxReload превышает допустимый размер.", status=response.status_code)
        if response.status_code == 429:
            raw = response.headers.get("Retry-After", "5")
            try:
                retry_after = max(1, min(3600, int(raw)))
            except (TypeError, ValueError):
                retry_after = 5
            raise PluginError("rate_limited", "FoxReload ограничил частоту запросов.", status=429,
                              retry_after=retry_after)
        if response.status_code in (401, 403):
            raise PluginError("auth_failed", "FoxReload отклонил API-ключ или доступ к каталогу.",
                              status=response.status_code)
        if response.status_code >= 500:
            raise PluginError("upstream_error", "Ошибка сервера FoxReload.", status=response.status_code)
        try:
            data = response.json()
        except ValueError as exc:
            raise PluginError("invalid_response", "FoxReload вернул некорректный JSON.") from exc
        if response.status_code >= 400:
            raise PluginError("request_rejected", "FoxReload отклонил запрос.", status=response.status_code)
        return data

    async def me(self) -> dict[str, Any]:
        data = await self._get("/api/access/me")
        if not isinstance(data, dict):
            raise PluginError("invalid_profile", "FoxReload вернул некорректный профиль.")
        allowed = ("id", "name", "isActive", "isVerified", "wholesaleTier", "email")
        return {key: data[key] for key in allowed if key in data}

    @staticmethod
    def _category_rows(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            rows = data.get("items", data.get("categories", []))
        else:
            rows = []
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise PluginError("invalid_categories", "FoxReload вернул некорректный список категорий.")
        return rows

    @staticmethod
    def _product_page(data: Any) -> tuple[list[dict[str, Any]], str | None]:
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise PluginError("invalid_catalog", "FoxReload вернул некорректную страницу каталога.")
        items = data["items"]
        if any(not isinstance(item, dict) for item in items):
            raise PluginError("invalid_catalog", "FoxReload вернул некорректный товар.")
        cursor = data.get("nextCursor")
        if cursor is not None and (not isinstance(cursor, str) or not cursor or len(cursor) > 512):
            raise PluginError("invalid_catalog", "FoxReload вернул некорректный курсор каталога.")
        return items, cursor

    async def _categories_by_name(self, name: str) -> list[dict[str, Any]]:
        cursor: str | None = None
        seen: set[str] = set()
        rows: list[dict[str, Any]] = []
        for _ in range(20):
            params: dict[str, Any] = {"name": name, "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = await self._get("/api/categories/", params=params)
            if not isinstance(data, dict):
                raise PluginError("invalid_categories", "FoxReload вернул некорректную страницу категорий.")
            rows.extend(self._category_rows(data))
            next_cursor = data.get("nextCursor")
            if next_cursor is None:
                return rows
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen:
                raise PluginError("invalid_pagination", "FoxReload вернул повторяющийся курсор категорий.")
            seen.add(next_cursor)
            cursor = next_cursor
        raise PluginError("pagination_limit", "Превышен лимит страниц категорий FoxReload.")

    async def _products_for_category(self, category_id: str) -> list[dict[str, Any]]:
        cursor: str | None = None
        seen: set[str] = set()
        rows: list[dict[str, Any]] = []
        for _ in range(100):
            params: dict[str, Any] = {"categoryId": category_id, "includeDescendants": "true", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = await self._get("/api/products/", params=params)
            items, next_cursor = self._product_page(data)
            rows.extend(items)
            if next_cursor is None:
                return rows
            if next_cursor in seen:
                raise PluginError("invalid_pagination", "FoxReload вернул повторяющийся курсор товаров.")
            seen.add(next_cursor)
            cursor = next_cursor
        raise PluginError("pagination_limit", "Каталог FoxReload превысил защитный лимит страниц.")

    async def categories_for_game(self, game: str) -> list[dict[str, Any]]:
        """Return the matching game root and its real nested product categories."""
        query = next((query for label, query in FOXRELOAD_GAME_QUERIES if label == game), None)
        if query is None:
            raise ValueError("Неизвестная игра FoxReload.")
        roots = await self._categories_by_name(query)
        if game == "PUBG Mobile" and not any(
            _provider_game_name_matches(game, " ".join(str(value) for value in (
                row.get("name"), row.get("slug"), *(row.get("tags") if isinstance(row.get("tags"), list) else [])
            ) if value)) for row in roots
        ):
            # A provider may expose the canonical root as "PUBG" without "Mobile".
            roots = await self._categories_by_name("PUBG")
        def matching_nodes(nodes: list[dict[str, Any]], remaining: int = 3) -> list[dict[str, Any]]:
            matches = []
            for node in nodes:
                name = node.get("name") or node.get("slug")
                context = " ".join(str(v) for v in (name, node.get("slug"),
                    *(node.get("tags") if isinstance(node.get("tags"), list) else [])) if v)
                if (node.get("id") or node.get("slug")) and name and _provider_game_name_matches(game, context):
                    matches.append(node)
                    continue  # The selected game root owns its nested categories.
                children = node.get("children", node.get("items", []))
                if remaining and isinstance(children, list):
                    matches.extend(matching_nodes([child for child in children if isinstance(child, dict)], remaining - 1))
            return matches

        roots = matching_nodes(roots)
        # Stored name filtering can return an unrelated folder or no rows; the
        # documented tree supports depth 1..3. Look inside generic folders rather
        # than assuming every game is a root. Never treat a generic folder as a game.
        if not roots:
            tree = await self._get("/api/categories/tree", params={"depth": 1})
            roots = matching_nodes(self._category_rows(tree))
        if not roots:
            tree = await self._get("/api/categories/tree", params={"depth": 3})
            roots = matching_nodes(self._category_rows(tree))
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add_node(node: dict[str, Any], *, parent_path: str, depth: int) -> None:
            category_id = node.get("id") or node.get("slug")
            name = node.get("name") or node.get("slug")
            if category_id is None or not str(category_id).strip() or not name:
                return
            category_id = str(category_id)
            path = " / ".join(part for part in (parent_path, str(name)) if part)
            if category_id not in seen:
                rows.append({
                    "id": category_id, "game": game, "name": str(name),
                    "slug": str(node.get("slug") or ""), "parent_id": str(node.get("parentId") or "") or None,
                    "path": path, "depth": depth, "has_products": bool(node.get("hasProducts")),
                    "in_stock_count": node.get("inStockCount"),
                    "tags": node.get("tags") if isinstance(node.get("tags"), list) else [],
                })
                seen.add(category_id)
            children = node.get("children", node.get("items", []))
            if depth < 3 and isinstance(children, list):
                for child in children:
                    if isinstance(child, dict):
                        add_node(child, parent_path=path, depth=depth + 1)

        for root in roots:
            root_id = root.get("id") or root.get("slug")
            root_name = root.get("name") or root.get("slug")
            root_context = " ".join(str(value) for value in (root_name, root.get("slug"),
                              *(root.get("tags") if isinstance(root.get("tags"), list) else [])) if value)
            if root_id is None or not root_name or not _provider_game_name_matches(game, root_context):
                continue
            add_node(root, parent_path="", depth=0)
            # The tree endpoint is authoritative for children whose labels do not
            # contain the game name (e.g. Global / Europe / UC denominations).
            try:
                tree_data = await self._get("/api/categories/tree", params={
                    "parentId": str(root_id), "depth": 3,
                })
            except PluginError:
                tree_data = None
            if isinstance(tree_data, dict):
                tree_rows = self._category_rows(tree_data)
                for child in tree_rows:
                    add_node(child, parent_path=str(root_name), depth=1)
        return rows

    async def products_for_selected_category(self, category_id: str, *, game: str,
                                              category_name: str) -> dict[str, Any]:
        if not isinstance(category_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", category_id):
            raise ValueError("Некорректный ID категории FoxReload.")
        products = await self._products_for_category(category_id)
        normalized = []
        for product in products:
            product_id = str(product.get("id") or product.get("slug") or "")
            if not product_id:
                raise PluginError("invalid_catalog", "FoxReload вернул товар без ID.")
            normalized.append({**product, "_pa_game": game, "_pa_category": category_name})
        payload = {"currency": "RUB", "game": game, "category": {"id": category_id, "name": category_name},
                   "products": normalized, "product_count": len(normalized)}
        if len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 18 * 1024 * 1024:
            raise PluginError("catalog_too_large", "Категория FoxReload превышает безопасный размер снимка.")
        return payload

    async def game_catalog(self) -> dict[str, Any]:
        """Fetch only the five target games; does not request any order or payment resource."""
        products_by_id: dict[str, dict[str, Any]] = {}
        matched_categories: list[dict[str, str]] = []
        for game, query in FOXRELOAD_GAME_QUERIES:
            categories = await self._categories_by_name(query)
            if game == "PUBG Mobile" and not any(
                _provider_game_name_matches(game, " ".join(str(value) for value in (
                    row.get("name"), row.get("slug"), *(row.get("tags") if isinstance(row.get("tags"), list) else [])
                ) if value)) for row in categories
            ):
                categories = await self._categories_by_name("PUBG")
            for category in categories:
                category_id = category.get("id") or category.get("slug")
                category_name = category.get("name") or category.get("slug")
                if category_id is None or not str(category_id).strip():
                    continue
                # The API name filter can be substring-based; validate canonical game identity locally.
                category_context = " ".join(str(value) for value in (
                    category_name, category.get("slug"),
                    *(category.get("tags") if isinstance(category.get("tags"), list) else []),
                ) if value)
                if not _provider_game_name_matches(game, category_context):
                    continue
                category_id = str(category_id)
                matched_categories.append({"game": game, "id": category_id, "name": str(category_name)})
                for product in await self._products_for_category(category_id):
                    product_id = str(product.get("id") or product.get("slug") or "")
                    if not product_id:
                        raise PluginError("invalid_catalog", "FoxReload вернул товар без ID.")
                    normalized = dict(product)
                    normalized["_pa_game"] = game
                    normalized["_pa_category"] = str(category_name)
                    products_by_id.setdefault(product_id, normalized)
        payload = {"currency": "RUB", "products": list(products_by_id.values()),
                   "matched_categories": matched_categories, "product_count": len(products_by_id)}
        if len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 18 * 1024 * 1024:
            raise PluginError("catalog_too_large", "Каталог FoxReload превышает безопасный размер снимка.")
        return payload


class FoxReloadProviderPlugin(ProviderPlugin):
    """ProviderPlugin adapter exposing strictly read-only FoxReload actions."""
    key = "foxreload_rest"
    title = "FoxReload REST"

    def __init__(self, client_factory):
        self._client_factory = client_factory

    async def health(self, ctx: UserContext) -> dict[str, Any]:
        return await self._client_factory(ctx).me()

    async def execute(self, ctx: UserContext, action: str, payload: dict[str, Any],
                      operation_key: str) -> dict[str, Any]:
        if payload not in ({}, None):
            raise PluginError("read_only", "FoxReload подключён только для чтения каталога и профиля.")
        client = self._client_factory(ctx)
        if action == "profile_read":
            return await client.me()
        if action == "catalog_read":
            return await client.game_catalog()
        raise PluginError("read_only", "Создание заказов, оплата и другие изменяющие действия FoxReload отключены.")


G2BULK_BASE_URL = "https://api.g2bulk.com"
G2BULK_CATALOG_SCHEMA = 3


def _g2bulk_game(name):
    # Reuse the comparison's edition-aware identity, not a broad brand substring.
    from modules.provider_comparison import normalize_game
    target = normalize_game(name)
    if target == "PUBG Mobile" and not _provider_game_name_matches(target, name):
        return None
    return target


def _g2bulk_documented_usd(*currencies):
    """The documented exact amount/unit_price fields are USD; conflicts fail closed."""
    if any(value is not None and (not isinstance(value, str) or value.strip().upper() != "USD")
           for value in currencies):
        raise PluginError("currency_conflict", "Валюта цены G2Bulk не соответствует документации USD.")
    return "USD"


class G2BulkClient:
    """Public G2Bulk catalog adapter. No API key or account balance is needed for GET catalogs."""

    def __init__(self, *, base_url: str = G2BULK_BASE_URL, timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)

    async def _get(self, path: str) -> Any:
        if not path.startswith("/v1/") or ".." in path:
            raise PluginError("invalid_endpoint", "Недопустимый адрес G2Bulk API.")
        try:
            client = _shared_http_client(timeout=self.timeout, follow_redirects=False)
            response = await client.get(f"{self.base_url}{path}",
                                        headers={"Accept": "application/json"})
        except httpx.RequestError as exc:
            raise PluginError("network_error", "Публичный каталог G2Bulk временно недоступен.") from exc
        if 300 <= response.status_code < 400:
            raise PluginError("unexpected_redirect", "G2Bulk вернул неожиданный redirect.", status=response.status_code)
        if len(response.content) > 15 * 1024 * 1024:
            raise PluginError("response_too_large", "Ответ G2Bulk превышает допустимый размер.", status=response.status_code)
        if response.status_code == 429:
            try:
                retry_after = max(1, min(3600, int(response.headers.get("Retry-After", "5"))))
            except (TypeError, ValueError):
                retry_after = 5
            raise PluginError("rate_limited", "G2Bulk ограничил частоту запросов.", status=429,
                              retry_after=retry_after)
        if response.status_code >= 500:
            raise PluginError("upstream_error", "Ошибка сервера G2Bulk.", status=response.status_code)
        try:
            data = response.json()
        except ValueError as exc:
            raise PluginError("invalid_response", "G2Bulk вернул некорректный JSON.") from exc
        if response.status_code >= 400:
            raise PluginError("request_rejected", "G2Bulk отклонил запрос.", status=response.status_code)
        if not isinstance(data, dict) or data.get("success") is False:
            raise PluginError("invalid_response", "G2Bulk вернул ответ без успешного результата.")
        return data

    async def game_catalog(self) -> dict[str, Any]:
        games_response = await self._get("/v1/games")
        games = games_response.get("games")
        if not isinstance(games, list):
            raise PluginError("invalid_games", "G2Bulk вернул каталог без списка games.")
        # G2Bulk exposes two separate public catalogues: game top-ups under
        # /games/:code/catalogue and redeemable voucher products under /products.
        # Read both so one provider is not silently absent from the comparison UI.
        categories_response = await self._get("/v1/category")
        categories = categories_response.get("categories")
        if not isinstance(categories, list) or any(not isinstance(row, dict) for row in categories):
            raise PluginError("invalid_categories", "G2Bulk вернул некорректный список категорий.")
        if len(categories) > 5000:
            raise PluginError("catalog_too_large", "Список категорий G2Bulk превышает безопасный лимит.")
        categories_by_id = {str(row.get("id")): row for row in categories if row.get("id") is not None}
        products_response = await self._get("/v1/products")
        products = products_response.get("products")
        if not isinstance(products, list) or any(not isinstance(row, dict) for row in products):
            raise PluginError("invalid_products", "G2Bulk вернул некорректный список продуктов.")
        if len(products) > 20000:
            raise PluginError("catalog_too_large", "Каталог продуктов G2Bulk превышает безопасный лимит.")
        products_currency = products_response.get("currency")
        normalized_products: list[dict[str, Any]] = []
        for product in products:
            price = product.get("unit_price", product.get("price", product.get("amount")))
            try:
                parsed_price = Decimal(str(price))
            except (InvalidOperation, TypeError, ValueError):
                raise PluginError("invalid_products", "G2Bulk вернул продукт с некорректной ценой.")
            if not parsed_price.is_finite() or parsed_price < 0:
                raise PluginError("invalid_products", "G2Bulk вернул продукт с некорректной ценой.")
            category = categories_by_id.get(str(product.get("category_id")), {})
            category_title = product.get("category_title") or product.get("category_name") or category.get("title") or category.get("name")
            normalized = {**product, "unit_price": format(parsed_price, "f"),
                          "api_unit_price": product.get("unit_price") is not None,
                          "category_region": category.get("region") or category.get("country")}
            if category_title and not normalized.get("category_title"):
                normalized["category_title"] = str(category_title)
            product_currency = product.get("currency") or products_currency
            # Only the actual documented unit_price is USD. Legacy fallback
            # price/amount fields retain their previous currency semantics.
            if normalized["api_unit_price"]:
                product_currency = _g2bulk_documented_usd(product.get("currency"), products_currency)
            if product_currency:
                normalized["currency"] = str(product_currency).upper()
            normalized_products.append(normalized)
        matched: list[dict[str, Any]] = []
        seen_codes: set[str] = set()
        for game in games:
            if not isinstance(game, dict):
                raise PluginError("invalid_games", "G2Bulk вернул некорректную запись игры.")
            code, name = game.get("code"), game.get("name")
            if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", code):
                continue
            if not isinstance(name, str) or not name.strip():
                continue
            target = _g2bulk_game(name)
            if target is None or code in seen_codes:
                continue
            seen_codes.add(code)
            catalogue_response = await self._get(f"/v1/games/{quote(code, safe='')}/catalogue")
            catalogues = catalogue_response.get("catalogues")
            if not isinstance(catalogues, list):
                raise PluginError("invalid_catalogue", "G2Bulk вернул некорректный список номиналов.")
            game_info = catalogue_response.get("game")
            if (not isinstance(game_info, dict) or game_info.get("code") != code
                    or _g2bulk_game(game_info.get("name")) != target):
                raise PluginError("game_mismatch", "G2Bulk вернул каталог другой игры.")
            catalogue_currency = _g2bulk_documented_usd(catalogue_response.get("currency"),
                                                        game_info.get("currency"))
            offers: list[dict[str, Any]] = []
            for item in catalogues:
                if not isinstance(item, dict):
                    raise PluginError("invalid_catalogue", "G2Bulk вернул некорректный номинал.")
                amount = item.get("amount")
                try:
                    parsed_amount = Decimal(str(amount))
                except (InvalidOperation, TypeError, ValueError):
                    raise PluginError("invalid_catalogue", "G2Bulk вернул некорректную цену.")
                if not parsed_amount.is_finite() or parsed_amount < 0:
                    raise PluginError("invalid_catalogue", "G2Bulk вернул некорректную цену.")
                offer_currency = _g2bulk_documented_usd(item.get("currency"), catalogue_currency)
                normalized_item = {**item, "amount": format(parsed_amount, "f")}
                if offer_currency:
                    normalized_item["currency"] = str(offer_currency).upper()
                offers.append(normalized_item)
            # A conflicting game-level restriction must not be lost when
            # projecting the catalogue to the cached comparison snapshot.
            regions = [row["region"] for row in (game, game_info, catalogue_response) if "region" in row]
            for offer in offers:
                if any(not isinstance(region, str) or region != offer.get("region") for region in regions):
                    offer["region"] = None
            matched.append({"target_game": target, "code": code,
                            "name": str(game_info.get("name") or name),
                            "currency": str(catalogue_currency).upper() if catalogue_currency else None,
                            "catalogues": offers})
        return {"catalog_schema_version": G2BULK_CATALOG_SCHEMA, "games": matched, "game_count": len(matched),
                "sku_count": sum(len(game["catalogues"]) for game in matched),
                "categories": categories, "category_count": len(categories),
                "products": normalized_products, "product_count": len(normalized_products),
                "products_currency": str(products_currency).upper() if products_currency else None,
                "currency": None, "stock_available": False}


class G2BulkPublicProviderPlugin(ProviderPlugin):
    """Public read-only provider; only its game catalog endpoints are exposed."""
    key = "g2bulk_public"
    title = "G2Bulk Public Catalog"

    def __init__(self, *, fields_transport=None):
        self.fields_transport = fields_transport

    async def health(self, ctx: UserContext) -> dict[str, Any]:
        return {"public_catalog": True, "credentials_required": False}

    async def execute(self, ctx: UserContext, action: str, payload: dict[str, Any],
                      operation_key: str) -> dict[str, Any]:
        if payload not in ({}, None) or action != "catalog_read":
            raise PluginError("read_only", "G2Bulk доступен только для чтения публичного каталога.")
        catalog = await G2BulkClient().game_catalog()
        await enrich_topups(catalog["games"], self.fields_transport)
        return catalog


RESELLCODES_BASE_URL = "https://resell.codes/api/v1"
RESELLCODES_GAME_QUERIES: tuple[tuple[str, str], ...] = (
    ("PUBG Mobile", "PUBG Mobile"),
    ("Mobile Legends", "Mobile Legends"),
    ("Free Fire", "Free Fire"),
    ("Roblox", "Roblox"),
    ("Genshin Impact", "Genshin Impact"),
)


def _resellcodes_brand_matches(game: str, brand_name: Any) -> bool:
    """Match abbreviated ReSellCodes brands without mixing PUBG Mobile with PC/New State."""
    return _provider_game_name_matches(game, brand_name)

_RESELLCODES_RATE_LOCK = threading.Lock()
_RESELLCODES_NEXT_REQUEST_AT: dict[str, float] = {}


async def _resellcodes_wait_rate_slot(account_fingerprint: str) -> None:
    """Keep each ReSellCodes account below its documented 30 requests/minute budget."""
    with _RESELLCODES_RATE_LOCK:
        now = time.monotonic()
        if len(_RESELLCODES_NEXT_REQUEST_AT) > 256:
            for fingerprint, allowed_at in list(_RESELLCODES_NEXT_REQUEST_AT.items()):
                if allowed_at < now - 60.0:
                    _RESELLCODES_NEXT_REQUEST_AT.pop(fingerprint, None)
        next_at = _RESELLCODES_NEXT_REQUEST_AT.get(account_fingerprint, 0.0)
        delay = max(0.0, next_at - now)
        _RESELLCODES_NEXT_REQUEST_AT[account_fingerprint] = max(now, next_at) + 2.05
    if delay > 0:
        await asyncio.sleep(delay)


class ReSellCodesClient:
    """Read-only ReSellCodes adapter for game top-ups and gift-card offers."""

    def __init__(self, api_key: str, *, base_url: str = RESELLCODES_BASE_URL, timeout: float = 20.0):
        if not isinstance(api_key, str) or not re.fullmatch(r"rsc_live_[0-9a-fA-F]{48}", api_key.strip()):
            raise ValueError("Ожидается API-ключ ReSellCodes формата rsc_live_…")
        self._api_key = api_key.strip()
        self._account_fingerprint = hashlib.sha256(self._api_key.encode("utf-8")).hexdigest()
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)

    async def _get(self, path: str, *, params: dict[str, Any] | None = None,
                   before_send: Callable[[], None] | None = None) -> dict[str, Any]:
        if not path.startswith("/") or ".." in path or path.startswith("//"):
            raise PluginError("invalid_endpoint", "Недопустимый адрес ReSellCodes API.")
        await _resellcodes_wait_rate_slot(self._account_fingerprint)
        try:
            client = _shared_http_client(timeout=self.timeout, follow_redirects=False)
            # The account rate slot can await while credentials or grants change.
            if before_send is not None:
                before_send()
            response = await client.get(
                f"{self.base_url}{path}", params=params,
                headers={"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"},
            )
        except httpx.RequestError as exc:
            raise PluginError("network_error", "ReSellCodes временно недоступен.") from exc
        if 300 <= response.status_code < 400:
            raise PluginError("unexpected_redirect", "ReSellCodes вернул неожиданный redirect.",
                              status=response.status_code)
        if len(response.content) > 12 * 1024 * 1024:
            raise PluginError("response_too_large", "Ответ ReSellCodes превышает допустимый размер.",
                              status=response.status_code)
        if response.status_code == 429:
            try:
                retry_after = max(1, min(3600, int(response.headers.get("Retry-After", "5"))))
            except (TypeError, ValueError):
                retry_after = 5
            raise PluginError("rate_limited", "ReSellCodes ограничил частоту запросов.", status=429,
                              retry_after=retry_after)
        if response.status_code in (401, 403):
            raise PluginError("auth_failed", "ReSellCodes отклонил API-ключ или доступ к аккаунту.",
                              status=response.status_code)
        if response.status_code >= 500:
            raise PluginError("upstream_error", "Ошибка сервера ReSellCodes.", status=response.status_code)
        try:
            data = response.json()
        except ValueError as exc:
            raise PluginError("invalid_response", "ReSellCodes вернул некорректный JSON.") from exc
        if response.status_code >= 400:
            raise PluginError("request_rejected", "ReSellCodes отклонил запрос.", status=response.status_code)
        if not isinstance(data, dict):
            raise PluginError("invalid_response", "ReSellCodes вернул неожиданный формат ответа.")
        return data

    async def me(self) -> dict[str, Any]:
        data = await self._get("/me")
        return {key: data[key] for key in ("nickname", "status", "balance_usd") if key in data}

    async def _list_all(self, path: str, *, query: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(5):
            params: dict[str, Any] = {"q": query, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            data = await self._get(path, params=params)
            page = data.get("data")
            if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
                raise PluginError("invalid_catalog", "ReSellCodes вернул некорректную страницу каталога.")
            rows.extend(page)
            next_cursor = data.get("next_cursor")
            has_more = bool(data.get("has_more"))
            if not has_more and not next_cursor:
                return rows
            if not isinstance(next_cursor, (str, int)) or str(next_cursor) in seen:
                raise PluginError("invalid_pagination", "ReSellCodes вернул некорректный курсор каталога.")
            cursor = str(next_cursor)
            seen.add(cursor)
        raise PluginError("pagination_limit", "Превышен лимит страниц каталога ReSellCodes.")

    @staticmethod
    def _price_usd(raw: Any) -> str:
        if raw is None or len(str(raw)) > 64:
            raise PluginError("invalid_catalog", "ReSellCodes вернул некорректную цену.")
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise PluginError("invalid_catalog", "ReSellCodes вернул некорректную цену.") from exc
        if not value.is_finite() or value < 0 or value.adjusted() > 12 or value.as_tuple().exponent < -8:
            raise PluginError("invalid_catalog", "ReSellCodes вернул некорректную цену.")
        return format(value, "f")

    async def categories_for_game(self, game: str, *, family: str = "topups") -> list[dict[str, Any]]:
        """Load only one game's category tree; offers are fetched on demand after a category is chosen."""
        if family == "topups":
            query = next((query for title, query in RESELLCODES_GAME_QUERIES if title == game), None)
            if query is None:
                raise ValueError("Неизвестная игра ReSellCodes.")
            brands = await self._list_all("/top-ups/brands", query=query)
            if game == "PUBG Mobile" and not any(
                _resellcodes_brand_matches(game, row.get("brand")) for row in brands if isinstance(row, dict)
            ):
                # Some accounts expose the canonical brand as PUBG, without Mobile.
                brands = await self._list_all("/top-ups/brands", query="PUBG")
            rows: list[dict[str, Any]] = []
            for brand in brands:
                brand_name = brand.get("brand")
                subcategories = brand.get("subcategories")
                if not _resellcodes_brand_matches(game, brand_name):
                    continue
                if not isinstance(subcategories, list):
                    continue
                for category in subcategories:
                    if not isinstance(category, dict):
                        continue
                    category_id = category.get("category_id")
                    if not isinstance(category_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", category_id):
                        continue
                    rows.append({
                        "category_id": category_id,
                        "game": game,
                        "brand": brand_name,
                        "name": str(category.get("name") or brand_name),
                        # ReSellCodes documents GLOBAL as the default top-up region
                        # when a subcategory response omits its region field.
                        "region": str(category.get("region") or "GLOBAL"),
                        "variant": str(category.get("variant") or "") or None,
                        "fulfillment_type": "direct_topup",
                    })
            return rows
        if family == "gift_cards":
            if game not in GIFT_QUERIES:
                raise ValueError("Неизвестный бренд подарочных карт.")
            rows = {}
            for query in GIFT_QUERIES[game]:
                for category in await self._list_all("/gift-cards/categories", query=query):
                    category_id, name = category.get("category_id"), category.get("name")
                    if not isinstance(name, str) or not isinstance(category_id, str) or not re.fullmatch(
                            r"[A-Za-z0-9._-]{1,120}", category_id):
                        continue
                    if ("roblox" in name.casefold() if game == "Roblox" else brand_of(name) == game):
                        rows[category_id] = {"category_id": category_id, "game": game, "brand": game,
                                             "name": name, "region": category.get("region"),
                                             "variant": "gift_card_code", "fulfillment_type": "gift_card_code"}
            return list(rows.values())
        raise ValueError("Неизвестный тип каталога ReSellCodes.")

    async def category_offers(self, category_id: str, *, family: str = "topups") -> dict[str, Any]:
        if not isinstance(category_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", category_id):
            raise ValueError("Некорректный ID категории ReSellCodes.")
        if family == "topups":
            data = await self._get(f"/top-ups/categories/{quote(category_id, safe='')}/offers")
            offers = data.get("offers")
            if not isinstance(offers, list) or any(not isinstance(row, dict) for row in offers):
                raise PluginError("invalid_catalog", "ReSellCodes вернул некорректный список предложений.")
            normalized = []
            for row in offers:
                offer_id = row.get("offer_id")
                if not isinstance(offer_id, str) or not offer_id:
                    raise PluginError("invalid_catalog", "Предложение ReSellCodes не содержит offer_id.")
                normalized.append({"offer_id": offer_id, "name": str(row.get("name") or offer_id),
                                   "price_usd": self._price_usd(row.get("price_usd")),
                                   "stock": row.get("stock")})
            return {"category_id": category_id, "family": family, "currency": "USD",
                    "fields": data.get("fields", []) if isinstance(data.get("fields", []), list) else [],
                    "offers": normalized}
        if family == "gift_cards":
            data = await self._get(f"/gift-cards/categories/{quote(category_id, safe='')}/cards")
            offers = data.get("offers")
            if not isinstance(offers, list) or any(not isinstance(row, dict) for row in offers):
                raise PluginError("invalid_catalog", "ReSellCodes вернул некорректный список подарочных карт.")
            normalized = []
            for row in offers:
                offer_id = row.get("card_id")
                if not isinstance(offer_id, str) or not offer_id:
                    raise PluginError("invalid_catalog", "Gift-card ReSellCodes не содержит card_id.")
                evidence = {key: row[key] for key in ("region", "country", "face_value", "face_currency",
                            "value_currency", "type", "fulfillment_type", "delivery_type") if key in row}
                normalized.append({**evidence, "offer_id": offer_id, "name": str(row.get("name") or offer_id),
                                   "price_usd": self._price_usd(row.get("price_usd")),
                                   "stock": row.get("stock"), "min_quantity": row.get("min_quantity"),
                                   "max_quantity": row.get("max_quantity")})
            return {"category_id": category_id, "family": family, "currency": "USD", "fields": [],
                    "offers": normalized}
        raise ValueError("Неизвестный тип каталога ReSellCodes.")

    async def game_catalog(self) -> dict[str, Any]:
        offers: list[dict[str, Any]] = []
        matched_categories: dict[str, dict[str, Any]] = {}
        category_ids_seen: set[str] = set()
        categories_truncated = False

        for game, query in RESELLCODES_GAME_QUERIES:
            brands = await self._list_all("/top-ups/brands", query=query)
            if game == "PUBG Mobile" and not any(
                _resellcodes_brand_matches(game, row.get("brand")) for row in brands if isinstance(row, dict)
            ):
                brands = await self._list_all("/top-ups/brands", query="PUBG")
            for brand in brands:
                brand_name = brand.get("brand")
                subcategories = brand.get("subcategories")
                if not _resellcodes_brand_matches(game, brand_name):
                    continue
                if not isinstance(subcategories, list):
                    continue
                for category in subcategories:
                    if not isinstance(category, dict):
                        continue
                    category_id = category.get("category_id")
                    if not isinstance(category_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", category_id):
                        continue
                    if category_id in category_ids_seen:
                        continue
                    if len(category_ids_seen) >= 25:
                        categories_truncated = True
                        break
                    category_ids_seen.add(category_id)
                    category_meta = {
                        "game": game,
                        "category_id": category_id,
                        "category_name": str(category.get("name") or brand_name),
                        # ReSellCodes documents GLOBAL as the default top-up region
                        # when a subcategory response omits its region field.
                        "region": str(category.get("region") or "GLOBAL"),
                        "variant": str(category.get("variant") or "") or None,
                        "fulfillment_type": "direct_topup",
                    }
                    matched_categories[category_id] = category_meta
                    detail = await self._get(f"/top-ups/categories/{quote(category_id, safe='')}/offers")
                    item_offers = detail.get("offers")
                    if not isinstance(item_offers, list) or any(not isinstance(item, dict) for item in item_offers):
                        raise PluginError("invalid_catalog", "ReSellCodes вернул некорректные предложения категории.")
                    required_fields = detail.get("fields") if isinstance(detail.get("fields"), list) else []
                    for item in item_offers:
                        offer_id = item.get("offer_id")
                        if not isinstance(offer_id, str) or not offer_id:
                            raise PluginError("invalid_catalog", "ReSellCodes вернул предложение без offer_id.")
                        offers.append({
                            **category_meta,
                            "offer_id": offer_id,
                            "name": str(item.get("name") or offer_id),
                            "price_usd": self._price_usd(item.get("price_usd")),
                            "stock": item.get("stock"),
                            "required_fields": required_fields,
                        })
                if categories_truncated:
                    break
            if categories_truncated:
                break

        # Roblox gift-card codes are a distinct fulfillment type and are not mixed with direct top-ups.
        gift_categories = await self._list_all("/gift-cards/categories", query="Roblox")
        for category in gift_categories:
            category_id = category.get("category_id")
            name = category.get("name")
            if not isinstance(category_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", category_id):
                continue
            if not isinstance(name, str) or "roblox" not in name.casefold():
                continue
            detail = await self._get(f"/gift-cards/categories/{quote(category_id, safe='')}/cards")
            cards = detail.get("offers")
            if not isinstance(cards, list):
                raise PluginError("invalid_catalog", "ReSellCodes вернул некорректные Roblox gift cards.")
            for card in cards:
                if not isinstance(card, dict):
                    raise PluginError("invalid_catalog", "ReSellCodes вернул некорректную gift card.")
                card_id = card.get("card_id")
                if not isinstance(card_id, str) or not card_id:
                    raise PluginError("invalid_catalog", "ReSellCodes вернул gift card без card_id.")
                offers.append({
                    "game": "Roblox", "category_id": category_id, "category_name": name,
                    "region": None, "variant": "gift_card_code", "fulfillment_type": "gift_card_code",
                    "offer_id": card_id, "name": str(card.get("name") or card_id),
                    "price_usd": self._price_usd(card.get("price_usd")), "stock": card.get("stock"),
                    "required_fields": [],
                })

        games = sorted({row["game"] for row in offers})
        payload = {"currency": "USD", "offers": offers, "categories": list(matched_categories.values()),
                   "game_count": len(games), "sku_count": len(offers), "categories_truncated": categories_truncated}
        if len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 10 * 1024 * 1024:
            raise PluginError("catalog_too_large", "Каталог ReSellCodes превышает безопасный размер снимка.")
        return payload


class ReSellCodesProviderPlugin(ProviderPlugin):
    """ReSellCodes adapter limited to account and catalogue reads."""
    key = "resellcodes_rest"
    title = "ReSellCodes REST"

    def __init__(self, client_factory):
        self._client_factory = client_factory

    async def health(self, ctx: UserContext) -> dict[str, Any]:
        return await self._client_factory(ctx).me()

    async def execute(self, ctx: UserContext, action: str, payload: dict[str, Any],
                      operation_key: str) -> dict[str, Any]:
        if payload not in ({}, None):
            raise PluginError("read_only", "ReSellCodes подключён только для чтения каталога и профиля.")
        client = self._client_factory(ctx)
        if action == "profile_read":
            return await client.me()
        if action == "catalog_read":
            return await client.game_catalog()
        raise PluginError("read_only", "Покупки и другие изменяющие действия ReSellCodes отключены.")


class KOSellClient:
    """Small async API client based on KOSell official developer docs. Never retries paid writes blindly."""
    def __init__(self, api_key: str, *, base_url: str = KOSell_BASE_URL, timeout: float = 20.0):
        if not api_key or len(api_key) < 8:
            raise ValueError("Некорректный API ключ KOSell.")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)

    async def _request(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                       idempotency_key: str | None = None) -> dict:
        headers = {"X-API-Key": self._api_key, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            client = _shared_http_client(timeout=self.timeout)
            response = await client.request(method, f"{self.base_url}{path}", params=params, json=body, headers=headers)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise PluginError("network_unknown", "Нет подтверждения от KOSell. Проверьте статус операции перед повтором.") from exc
        if response.status_code == 429:
            raw = response.headers.get("Retry-After", "")
            try:
                retry_after = max(1, int(raw))
            except ValueError:
                retry_after = 5
            raise PluginError("rate_limited", "KOSell ограничил частоту запросов.", status=429, retry_after=retry_after)
        if response.status_code == 401:
            raise PluginError(
                "invalid_api_key",
                "KOSell вернул HTTP 401: API-ключ отсутствует, неверен или отозван. Проверяется именно ключ из раздела API KOSell; ключ от другого приложения/плагина не подойдёт.",
                status=401,
            )
        if response.status_code == 403:
            # Keep the provider's machine-readable reason when available. Do not expose
            # an arbitrary response body: it may contain account-specific information.
            remote_code = ""
            try:
                error_body = response.json()
                detail = error_body.get("detail", error_body.get("code", "")) if isinstance(error_body, dict) else ""
                if isinstance(detail, dict):
                    detail = detail.get("code") or detail.get("type") or ""
                remote_code = re.sub(r"[^A-Za-z0-9_.-]", "_", str(detail))[:64]
            except (TypeError, ValueError):
                remote_code = ""
            suffix = f" Код KOSell: {remote_code}." if remote_code else ""
            raise PluginError(
                "permission_denied",
                "KOSell вернул HTTP 403: сервер отклонил доступ к этому API-разделу. "
                "Документация KOSell относит 403 к недостаточным правам или подписке; "
                "это не ошибка формата ключа. Проверьте доступ к Rentals API в аккаунте "
                "или попросите поддержку KOSell включить этот раздел." + suffix,
                status=403,
            )
        if response.status_code >= 500:
            message = (
                f"KOSell вернул HTTP {response.status_code} на GET {path}. Это ошибка сервера/прокси поставщика, "
                "а не доказательство неверного API-ключа. Ключ проверяется отдельно запросом GET /account/balance. "
                "Для каталога будет использован последний сохранённый снимок, если он есть."
                if method.upper() == "GET"
                else f"Сервер KOSell вернул HTTP {response.status_code}. Проверьте статус операции перед повтором."
            )
            raise PluginError("upstream_error", message, status=response.status_code)
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code >= 400:
            if response.status_code == 409 and isinstance(data, dict):
                detail = data.get("detail")
                remote = data.get("code") or (detail.get("code") if isinstance(detail, dict) else detail)
                if remote == "price_changed":
                    raise PluginError("price_changed", "Цена превысила подтверждённый лимит. По контракту KOSell списания нет.", status=409)
                if remote == "idempotency_conflict":
                    raise PluginError("idempotency_conflict", "UUID уже использован. Сверьте операцию в KOSell.", status=409)
            code = data.get("detail", data.get("code", "request_rejected")) if isinstance(data, dict) else "request_rejected"
            code = re.sub(r"[^A-Za-z0-9_.-]", "_", str(code))[:80] or "request_rejected"
            raise PluginError(code, "KOSell отклонил запрос.", status=response.status_code)
        if not isinstance(data, dict):
            raise PluginError("invalid_response", "KOSell вернул неожиданный ответ.")
        return data

    async def _get_with_retry(self, path: str, *, params: dict | None = None) -> dict:
        """Retry idempotent KOSell reads once on transient upstream 502/503/504 only."""
        try:
            return await self._request("GET", path, params=params)
        except PluginError as exc:
            if exc.status not in {502, 503, 504} and exc.code != "network_unknown":
                raise
            await asyncio.sleep(0.35)
            return await self._request("GET", path, params=params)

    async def balance(self) -> dict:
        data = await self._get_with_retry("/account/balance")
        return {k: data[k] for k in ("profile", "rub", "usd", "balance", "wallets") if k in data}

    async def catalog(self, search: str = "", currency: str = "RUB") -> dict:
        if currency not in {"RUB", "USD"}:
            raise ValueError("currency должен быть RUB или USD.")
        params = {"currency": currency}
        if search:
            params["search"] = str(search)[:100]
        return await self._get_with_retry("/rental/products", params=params)

    async def quote(self, product_id: int, hours: int) -> dict:
        if int(product_id) <= 0 or not 1 <= int(hours) <= 720:
            raise ValueError("Некорректный товар или длительность аренды.")
        return await self._request("POST", "/rental/calculate-price", body={"product_id": int(product_id), "hours": int(hours)})

    async def rent(self, product_id: int, hours: int, currency: str, operation_key: str, *, max_price: str | None = None) -> dict:
        if currency not in {"RUB", "USD"} or int(product_id) <= 0 or not 1 <= int(hours) <= 720:
            raise ValueError("Некорректные параметры аренды.")
        if not is_uuid(operation_key):
            raise ValueError("operation_key должен быть UUID.")
        body = {"product_id": int(product_id), "duration_hours": int(hours),
                "currency": currency, "verify_before_issue": True}
        if max_price is not None:
            body["max_price"] = normalize_kosell_cap(max_price)
            return await self._request("POST", "/rental/rent-capped", body=body, idempotency_key=operation_key)
        # Legacy auto-rental path is unchanged by the manual cap feature.
        return await self._request("POST", "/rental/rent", body=body, idempotency_key=operation_key)

    async def active_rentals(self) -> dict:
        return await self._request("GET", "/rental/active")

    async def delivery(self, rental_uid: str) -> dict:
        return await self._request("GET", f"/rental/delivery/{quote(str(rental_uid), safe='')}")

    async def credentials(self, rental_uid: str) -> dict:
        return await self._request("GET", f"/rental/{quote(str(rental_uid), safe='')}/credentials")

    async def extend_quote(self, rental_uid: str, hours: int) -> dict:
        if not 1 <= int(hours) <= 720:
            raise ValueError("Продление должно быть от 1 до 720 часов.")
        return await self._request("POST", "/rental/calculate-extend-price", body={"rental_uid": str(rental_uid), "hours": int(hours)})

    async def extend(self, rental_uid: str, hours: int, currency: str, *,
                     max_price: str | None = None, operation_key: str | None = None) -> dict:
        if currency not in {"RUB", "USD"} or not 1 <= int(hours) <= 720:
            raise ValueError("Некорректные параметры продления.")
        body = {"hours": int(hours), "currency": currency}
        path = f"/rental/{quote(str(rental_uid), safe='')}"
        if max_price is not None or operation_key is not None:
            if not is_uuid(operation_key):
                raise ValueError("Для продления с лимитом нужен UUID.")
            body["max_price"] = normalize_kosell_cap(max_price)
            return await self._request("POST", f"{path}/extend-once", body=body, idempotency_key=operation_key)
        return await self._request("POST", f"{path}/extend", body=body)

    async def terminate(self, rental_uid: str) -> dict:
        return await self._request("POST", f"/rental/{quote(str(rental_uid), safe='')}/terminate")

    async def guard_code(self, rental_uid: str) -> dict:
        return await self._request("GET", f"/rental/{quote(str(rental_uid), safe='')}/code")

    async def rotate_password(self, rental_uid: str) -> dict:
        return await self._request("POST", f"/rental/{quote(str(rental_uid), safe='')}/rotate-password")

    async def rotate_password_status(self, rental_uid: str) -> dict:
        return await self._request("GET", f"/rental/{quote(str(rental_uid), safe='')}/rotate-password/status")

    async def full_logout(self, rental_uid: str) -> dict:
        return await self._request("POST", f"/rental/{quote(str(rental_uid), safe='')}/full-logout")

    async def full_logout_status(self, rental_uid: str) -> dict:
        return await self._request("GET", f"/rental/{quote(str(rental_uid), safe='')}/full-logout/status")

    async def rockstar_code(self, rental_uid: str) -> dict:
        return await self._request("POST", f"/rental/{quote(str(rental_uid), safe='')}/rockstar-code")

    # KOSell Offline API: customer scope is explicit and payment/issue writes are idempotent.
    @staticmethod
    def _buyer_ref(value: str | None) -> str | None:
        if value is None or value == "":
            return None
        value = str(value)
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value):
            raise ValueError("buyer_ref должен содержать 1–128 символов A-Z, a-z, 0-9, . _ : -")
        return value

    async def offline_catalog(self, buyer_ref: str | None = None, search: str = "") -> dict:
        params = {}
        scope = self._buyer_ref(buyer_ref)
        if scope: params["buyer_ref"] = scope
        if search: params["search"] = str(search)[:100]
        return await self._request("GET", "/offline/catalog", params=params)

    async def offline_subscription(self) -> dict:
        return await self._request("GET", "/offline/subscription")

    async def offline_subscription_quote(self, currency: str = "RUB") -> dict:
        if currency not in {"RUB", "USD"}: raise ValueError("currency должен быть RUB или USD.")
        return await self._request("POST", "/offline/subscription/quote", body={"currency": currency})

    async def offline_subscription_purchase(self, quote_id: str, operation_key: str) -> dict:
        if not quote_id or len(str(quote_id)) > 200 or not is_uuid(operation_key):
            raise ValueError("Некорректный quote_id или operation_key UUID.")
        return await self._request("POST", "/offline/subscription/purchase",
                                   body={"quote_id": str(quote_id)}, idempotency_key=operation_key)

    async def offline_subscription_auto_renew(self, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            raise ValueError("enabled должен быть bool.")
        return await self._request("POST", "/offline/subscription/auto-renew", body={"enabled": enabled})

    async def offline_subscription_attempt(self, operation_key: str) -> dict:
        if not is_uuid(operation_key):
            raise ValueError("operation_key должен быть UUID.")
        return await self._request("GET", f"/offline/subscription/attempts/{operation_key}")

    async def offline_buyers(self, *, search: str = "", limit: int = 30, before: int | None = None) -> dict:
        if not 1 <= int(limit) <= 100:
            raise ValueError("limit должен быть от 1 до 100.")
        params: dict[str, Any] = {"limit": int(limit)}
        if search: params["search"] = str(search)[:128]
        if before is not None:
            if int(before) <= 0: raise ValueError("before должен быть положительным.")
            params["before"] = int(before)
        return await self._request("GET", "/offline/buyers", params=params)

    async def offline_issue(self, product_id: int, buyer_ref: str, operation_key: str) -> dict:
        scope = self._buyer_ref(buyer_ref)
        if not scope or int(product_id) <= 0 or not is_uuid(operation_key):
            raise ValueError("Нужны product_id, buyer_ref и UUID операции.")
        return await self._request("POST", f"/offline/games/{int(product_id)}/issue",
                                   params={"buyer_ref": scope}, idempotency_key=operation_key)

    async def offline_replace(self, product_id: int, issue_id: int, buyer_ref: str,
                              operation_key: str) -> dict:
        scope = self._buyer_ref(buyer_ref)
        if not scope or int(product_id) <= 0 or int(issue_id) <= 0 or not is_uuid(operation_key):
            raise ValueError("Нужны product_id, issue_id, buyer_ref и UUID операции.")
        return await self._request("POST", f"/offline/games/{int(product_id)}/replace",
                                   params={"buyer_ref": scope}, body={"from_issue_id": int(issue_id)},
                                   idempotency_key=operation_key)

    async def offline_issue_attempt(self, operation_key: str, buyer_ref: str) -> dict:
        scope = self._buyer_ref(buyer_ref)
        if not is_uuid(operation_key) or not scope: raise ValueError("Некорректный UUID или buyer_ref.")
        return await self._request("GET", f"/offline/issues/attempts/{operation_key}",
                                   params={"buyer_ref": scope})

    async def offline_issue_details(self, issue_id: int, buyer_ref: str) -> dict:
        scope = self._buyer_ref(buyer_ref)
        if int(issue_id) <= 0 or not scope: raise ValueError("Некорректный issue_id или buyer_ref.")
        return await self._request("GET", f"/offline/issues/{int(issue_id)}", params={"buyer_ref": scope})

    async def offline_account(self, product_id: int, buyer_ref: str) -> dict:
        scope = self._buyer_ref(buyer_ref)
        if int(product_id) <= 0 or not scope: raise ValueError("Некорректный product_id или buyer_ref.")
        return await self._request("GET", f"/offline/games/{int(product_id)}/account", params={"buyer_ref": scope})

    async def offline_library(self, buyer_ref: str | None = None, *, product_id: int | None = None,
                              limit: int = 30, before: int | None = None) -> dict:
        if not 1 <= int(limit) <= 100: raise ValueError("limit должен быть от 1 до 100.")
        params: dict[str, Any] = {"limit": int(limit)}
        scope = self._buyer_ref(buyer_ref)
        if scope: params["buyer_ref"] = scope
        if product_id is not None:
            if int(product_id) <= 0: raise ValueError("product_id должен быть положительным.")
            params["product_id"] = int(product_id)
        if before is not None:
            if int(before) <= 0: raise ValueError("before должен быть положительным.")
            params["before"] = int(before)
        return await self._request("GET", "/offline/library", params=params)

    async def offline_library_games(self, buyer_ref: str | None = None, *, search: str = "",
                                    limit: int = 30, before: int | None = None) -> dict:
        if not 1 <= int(limit) <= 100: raise ValueError("limit должен быть от 1 до 100.")
        params: dict[str, Any] = {"limit": int(limit)}
        scope = self._buyer_ref(buyer_ref)
        if scope: params["buyer_ref"] = scope
        if search: params["search"] = str(search)[:100]
        if before is not None:
            if int(before) <= 0: raise ValueError("before должен быть положительным.")
            params["before"] = int(before)
        return await self._request("GET", "/offline/library/games", params=params)

    async def offline_guard_rules(self, issue_id: int, buyer_ref: str) -> dict:
        scope = self._buyer_ref(buyer_ref)
        if int(issue_id) <= 0 or not scope: raise ValueError("Некорректный issue_id или buyer_ref.")
        return await self._request("GET", f"/offline/issues/{int(issue_id)}/guard-rules",
                                   params={"buyer_ref": scope})

    async def offline_guard(self, issue_id: int, buyer_ref: str, operation_key: str) -> dict:
        scope = self._buyer_ref(buyer_ref)
        if int(issue_id) <= 0 or not scope or not is_uuid(operation_key):
            raise ValueError("Нужны issue_id, buyer_ref и UUID операции.")
        return await self._request("POST", f"/offline/issues/{int(issue_id)}/guard",
                                   params={"buyer_ref": scope}, idempotency_key=operation_key)


class PluginManager:
    def __init__(self, repo, secrets: SecretStore, notify=None):
        self.repo, self.secrets = repo, secrets
        self.notify = notify
        self.yupay_provider: ProviderPlugin = YuPayProviderPlugin(self._yupay)
        self.foxreload_provider: ProviderPlugin = FoxReloadProviderPlugin(self._foxreload)
        self.steam_gifts: ProviderPlugin = SteamGifts()
        self.steamru_gifts = SteamRuGifts(secrets)
        self.g2bulk_provider: ProviderPlugin = G2BulkPublicProviderPlugin()
        self.resellcodes_provider: ProviderPlugin = ReSellCodesProviderPlugin(self._resellcodes)

    def list_for_user(self, ctx: UserContext) -> list[dict]:
        connected = {row["plugin_key"]: row for row in ctx.scope.list_plugin_connections()}
        for provider in PARTNERS:
            row = connected.get(scoped_key(ctx.scope, provider))
            if row and row["status"] == "active":
                connected[provider] = row
        return [{"key": spec.key, "title": spec.title, "description": spec.description,
                 "capabilities": list(spec.capabilities), "connected": not spec.public_read_only and spec.key in connected,
                 "procurement_readiness": public_procurement_readiness(spec.key),
                 "status": "public_read_only" if spec.public_read_only else connected.get(spec.key, {}).get("status", "disconnected")}
                for spec in PLUGIN_SPECS]

    async def connect_kosell(self, ctx: UserContext, api_key: str) -> dict:
        api_key = str(api_key or "").strip()
        if not 8 <= len(api_key) <= 512 or any(ch.isspace() for ch in api_key):
            raise ValueError("KOSell API key имеет некорректный формат.")
        ref = self.secrets.put(ctx.user_id, api_key)
        try:
            client = KOSellClient(self.secrets.get(ref, ctx.user_id))
            balance = await client.balance()
        except Exception:
            self.secrets.delete(ref, ctx.user_id)
            raise
        previous_row = ctx.scope.get_plugin_connection("kosell_rentals")
        previous = previous_row.get("secret_ref") if previous_row else None
        try:
            ctx.scope.save_plugin_connection("kosell_rentals", ref, "{}")
        except Exception:
            self.secrets.delete(ref, ctx.user_id)
            raise
        if previous and previous != ref:
            try:
                self.secrets.delete(previous, ctx.user_id)
            except SecretStoreError:
                pass
        return {"connected": True, "plugin": "kosell_rentals", "balance": balance}

    def _require_yupay_owner(self, ctx):
        # Seller's own identity, not just the global service owner or an operator
        # with a delegated PLUGINS grant.
        actor = self.repo.find_user_by_telegram_id(ctx.telegram_id)
        if ctx.team_role or not actor or actor.id != ctx.user_id or actor.status != "active":
            raise PluginError("owner_required", "Управлять ключом YuPay может только владелец магазина.", status=403)

    @staticmethod
    def _yupay_context_identity(ctx):
        return (ctx.user_id, ctx.telegram_id, ctx.team_role, ctx.scope.connection_id)

    async def connect_yupay(self, ctx: UserContext, api_key: str, *, reauthorize) -> dict:
        self._require_yupay_owner(ctx)
        api_key = str(api_key or "").strip()
        if not 8 <= len(api_key) <= 512 or not api_key.startswith("ypk_") or any(ch.isspace() for ch in api_key):
            raise ValueError("Некорректный API-ключ YuPay: ожидается формат ypk_…")
        previous_row = ctx.scope.get_plugin_connection("yupay_reseller")
        previous = previous_row.get("secret_ref") if previous_row else None

        def check_actor():
            current = reauthorize()
            self._require_yupay_owner(current)
            if self._yupay_context_identity(current) != self._yupay_context_identity(ctx):
                raise PluginError("connection_changed", "Контекст магазина изменился.", status=409)
            if ctx.scope.get_plugin_connection("yupay_reseller") != previous_row:
                raise PluginError("connection_changed", "Подключение YuPay изменилось.", status=409)

        # Validate only the proposed key via reads; leave the old secret and
        # snapshots untouched until one atomic compare-and-swap commits.
        client = YuPayClient(api_key)
        profile = await client.me()
        check_actor()
        catalog = await client.catalog()
        check_actor()
        ref = self.secrets.put(ctx.user_id, api_key)
        try:
            sync = ctx.scope.replace_yupay_connection(ctx.telegram_id, previous, ref, catalog)
        except BaseException:
            current = ctx.scope.get_plugin_connection("yupay_reseller")
            if not current or current["secret_ref"] != ref:
                try:
                    self.secrets.delete(ref, ctx.user_id)
                except SecretStoreError:
                    pass
            raise
        if previous and previous != ref:
            try:
                self.secrets.delete(previous, ctx.user_id)
            except SecretStoreError:
                pass
        product_count = sum(len(product.get("skus", [])) for brand in catalog["brands"]
                            if isinstance(brand, dict) for product in brand.get("products", [])
                            if isinstance(product, dict) and isinstance(product.get("skus", []), list))
        ctx.scope.log("plugin_yupay_connect", "ok", f"brands={len(catalog['brands'])};skus={product_count}")
        return {"connected": True, "plugin": "yupay_reseller", "profile": profile,
                "brands": len(catalog["brands"]), "skus": product_count,
                "sync": self._yupay_sync_meta(sync)}

    @staticmethod
    def _yupay_sync_meta(cache: dict | None) -> dict[str, Any]:
        cache = cache or {}
        return {"status": cache.get("sync_status", "never"),
                "last_attempt_at": cache.get("last_attempt_at"),
                "last_success_at": cache.get("last_success_at"),
                "last_error_code": cache.get("last_error_code")}

    def _yupay(self, ctx: UserContext) -> YuPayClient:
        row = ctx.scope.get_plugin_connection("yupay_reseller")
        if row is None or row["status"] != "active":
            raise PluginError("not_connected", "Сначала подключите YuPay API-ключ.")
        try:
            key = self.secrets.get(row["secret_ref"], ctx.user_id)
        except SecretStoreError as exc:
            raise PluginError("secret_unavailable", "API-ключ YuPay недоступен; переподключите интеграцию.") from exc
        return YuPayClient(key)

    async def owner_yupay_evidence(self, ctx: UserContext) -> dict:
        from modules.yupay_readiness import unknown
        if not ctx.is_owner or ctx.team_role or ctx.scope.user_id != ctx.user_id:
            return unknown("owner_required")
        row = ctx.scope.get_plugin_connection("yupay_reseller")
        if not row or row["user_id"] != ctx.user_id or row["status"] != "active":
            return unknown("owner_connection_missing")
        try:
            client = self._yupay(ctx)
        except (PluginError, ValueError, OSError):
            return unknown("owner_secret_unavailable")
        if row != ctx.scope.get_plugin_connection("yupay_reseller"):
            return unknown("connection_changed")
        result = await client.roblox_evidence()
        if row != ctx.scope.get_plugin_connection("yupay_reseller"):
            return unknown("connection_changed")
        return result

    @staticmethod
    def _yupay_revision(ctx):
        row = ctx.scope.get_plugin_connection("yupay_reseller")
        if not row or row.get("status") != "active":
            raise PluginError("not_connected", "Сначала подключите YuPay API-ключ.")
        return row["secret_ref"]

    @classmethod
    def _check_yupay_revision(cls, ctx, expected):
        try:
            matches = cls._yupay_revision(ctx) == expected
        except PluginError:
            matches = False
        if not matches:
            raise PluginError("connection_changed", "Подключение YuPay изменилось; откройте каталог повторно.", status=409)

    async def yupay_me(self, ctx: UserContext) -> dict:
        self._require_yupay_owner(ctx)
        expected = self._yupay_revision(ctx)
        result = await self.yupay_provider.health(ctx)
        self._check_yupay_revision(ctx, expected)
        return result

    def _reauthorize_yupay_read(self, ctx, reauthorize):
        if reauthorize is not None and self._yupay_context_identity(reauthorize()) != self._yupay_context_identity(ctx):
            raise PluginError("connection_changed", "Контекст магазина изменился; откройте каталог повторно.", status=409)

    async def yupay_catalog(self, ctx: UserContext, *, force_refresh: bool = False, game: str | None = None,
                            reauthorize=None) -> dict:
        if game is not None:
            return await self._yupay_game_catalog(ctx, game, force_refresh=force_refresh, reauthorize=reauthorize)
        expected = self._yupay_revision(ctx)
        cached = await _catalog_cache_get(ctx.scope, "yupay_reseller")
        self._check_yupay_revision(ctx, expected)
        self._reauthorize_yupay_read(ctx, reauthorize)
        if cached and cached.get("last_success_at"):
            try:
                updated = datetime.fromisoformat(str(cached["last_success_at"]).replace("Z", "+00:00"))
                fresh = datetime.now(timezone.utc) - updated < timedelta(minutes=10)
            except (TypeError, ValueError):
                fresh = False
            if (fresh and not force_refresh and cached.get("sync_status") == "ok"
                    and isinstance(cached.get("payload"), dict) and cached["payload"].get("credential_bound") is True):
                return {**cached["payload"], "sync": self._yupay_sync_meta(cached), "cached": True}
        try:
            catalog = await self.yupay_provider.execute(ctx, "catalog_read", {}, "read-only")
        except PluginError as error:
            self._check_yupay_revision(ctx, expected)
            self._reauthorize_yupay_read(ctx, reauthorize)
            failed = await asyncio.to_thread(ctx.scope.mark_provider_catalog_sync_error, "yupay_reseller", error.code,
                                             expected_ref=expected)
            self._check_yupay_revision(ctx, expected)
            ctx.scope.log("plugin_yupay_catalog_sync", "fail", error.code)
            if (failed.get("last_success_at") and isinstance(failed.get("payload"), dict)
                    and failed["payload"].get("credential_bound") is True):
                return {**failed["payload"], "sync": self._yupay_sync_meta(failed), "stale": True}
            raise
        self._check_yupay_revision(ctx, expected)
        self._reauthorize_yupay_read(ctx, reauthorize)
        catalog = {**catalog, "credential_bound": True}
        saved = await asyncio.to_thread(ctx.scope.save_provider_catalog_cache, "yupay_reseller", catalog,
                                       expected_ref=expected)
        self._check_yupay_revision(ctx, expected)
        brand_count = len(catalog.get("brands", []))
        sku_count = sum(len(product.get("skus", [])) for brand in catalog["brands"]
                        for product in brand.get("products", []))
        ctx.scope.log("plugin_yupay_catalog_sync", "ok", f"brands={brand_count};skus={sku_count}")
        return {**catalog, "sync": self._yupay_sync_meta(saved)}

    async def _yupay_game_catalog(self, ctx, game, *, force_refresh=False, reauthorize=None):
        from modules.yupay_catalog import game_cache_key
        key = game_cache_key(game)
        row = ctx.scope.get_plugin_connection("yupay_reseller")
        if not row or row["status"] != "active":
            raise PluginError("not_connected", "Сначала подключите YuPay API-ключ.")
        def check_revision():
            self._reauthorize_yupay_read(ctx, reauthorize)
            current = ctx.scope.get_plugin_connection("yupay_reseller")
            if not current or current["status"] != "active" or current["secret_ref"] != row["secret_ref"]:
                raise PluginError("connection_changed", "Подключение YuPay изменилось; откройте каталог повторно.")
        cached = await _catalog_cache_get(ctx.scope, key) or {}
        check_revision()
        if not force_refresh and _catalog_entry_fresh({"loaded_at": cached.get("last_success_at")},
                minutes=1 if (cached.get("payload") or {}).get("partial") else 10) and cached.get("sync_status") == "ok":
            return {**cached["payload"], "sync": self._yupay_sync_meta(cached), "cached": True}
        try:
            result = await self.yupay_provider.execute(ctx, "catalog_read",
                {"game": game, "prior": cached.get("payload")}, "read-only")
            check_revision()
            saved = await asyncio.to_thread(ctx.scope.save_provider_catalog_cache, key, result,
                                            expected_ref=row["secret_ref"])
        except PluginError as error:
            check_revision()
            failed = await asyncio.to_thread(ctx.scope.mark_provider_catalog_sync_error, key, error.code,
                                             expected_ref=row["secret_ref"])
            if failed.get("last_success_at") and isinstance(failed.get("payload"), dict):
                check_revision()
                return {**failed["payload"], "sync": self._yupay_sync_meta(failed), "stale": True}
            raise
        check_revision()
        return {**result, "sync": self._yupay_sync_meta(saved)}

    async def connect_foxreload(self, ctx: UserContext, api_key: str, *, reauthorize) -> dict:
        guard = supplier_owner_guard(ctx, reauthorize)
        api_key = str(api_key or "").strip()
        if not 8 <= len(api_key) <= 512 or any(ch.isspace() for ch in api_key):
            raise ValueError("Некорректный API-ключ FoxReload.")
        previous_row = ctx.scope.get_plugin_connection("foxreload_rest")
        previous = previous_row.get("secret_ref") if previous_row else None
        profile = await FoxReloadClient(api_key).me()
        guard()
        if profile.get("isActive") is False:
            raise PluginError("account_inactive", "Аккаунт FoxReload не активен.")
        ref = self.secrets.put(ctx.user_id, api_key)
        try:
            ctx.scope.save_plugin_connection("foxreload_rest", ref, "{}", expected_ref=previous,
                                             reauthorize=guard)
        except Exception:
            self.secrets.delete(ref, ctx.user_id)
            raise
        if previous and previous != ref:
            try:
                self.secrets.delete(previous, ctx.user_id)
            except SecretStoreError:
                pass
        ctx.scope.log("plugin_foxreload_connect", "ok", "profile_verified_read_only")
        return {"connected": True, "plugin": "foxreload_rest", "profile": profile}

    @staticmethod
    def _foxreload_ref(ctx, expected=None):
        row = ctx.scope.get_plugin_connection("foxreload_rest")
        ref = row.get("secret_ref") if row and row["status"] == "active" else None
        if expected is not None and ref != expected:
            raise PluginError("connection_changed", "Подключение FoxReload изменилось.", status=409)
        if not ref:
            raise PluginError("not_connected", "Сначала подключите API-ключ FoxReload.")
        return ref

    async def _foxreload_snapshot(self, ctx):
        ref = self._foxreload_ref(ctx)
        cached = await _catalog_cache_get(ctx.scope, "foxreload_rest") or {}
        self._foxreload_ref(ctx, ref)
        return ref, cached

    async def _foxreload_publish(self, ctx, ref, value, *, failed=False):
        write = ctx.scope.mark_provider_catalog_sync_error if failed else ctx.scope.save_provider_catalog_cache
        try:
            result = await asyncio.to_thread(write, "foxreload_rest", value, expected_ref=ref)
        except ValueError:
            self._foxreload_ref(ctx, ref)
            raise
        self._foxreload_ref(ctx, ref)
        return result

    def _foxreload(self, ctx: UserContext, expected=None) -> FoxReloadClient:
        ref = self._foxreload_ref(ctx, expected)
        try:
            key = self.secrets.get(ref, ctx.user_id)
        except SecretStoreError as exc:
            raise PluginError("secret_unavailable", "API-ключ FoxReload недоступен; переподключите интеграцию.") from exc
        client = FoxReloadClient(key)
        client.before_send = lambda: self._foxreload_ref(ctx, ref)
        return client

    async def foxreload_me(self, ctx: UserContext) -> dict:
        ref = self._foxreload_ref(ctx)
        profile = await self._foxreload(ctx, ref).me()
        self._foxreload_ref(ctx, ref)
        return profile

    @staticmethod
    def _foxreload_sync_meta(cache: dict | None) -> dict[str, Any]:
        cache = cache or {}
        return {"status": cache.get("sync_status", "never"),
                "last_attempt_at": cache.get("last_attempt_at"),
                "last_success_at": cache.get("last_success_at"),
                "last_error_code": cache.get("last_error_code")}

    async def foxreload_catalog(self, ctx: UserContext, *, game: str | None = None,
                                force_refresh: bool = False) -> dict:
        supported_games = [label for label, _ in FOXRELOAD_GAME_QUERIES]
        if game is None:
            return {"supported_games": supported_games, "categories": [],
                    "sync": self._foxreload_sync_meta(await _catalog_cache_get(ctx.scope, "foxreload_rest"))}
        if game not in supported_games:
            raise ValueError("Выбранная игра не поддерживается FoxReload.")
        ref, cached = await self._foxreload_snapshot(ctx)
        payload = cached.get("payload") if isinstance(cached.get("payload"), dict) else {}
        categories_map = payload.get("categories_by_game") if isinstance(payload.get("categories_by_game"), dict) else {}
        entry = categories_map.get(game) if isinstance(categories_map.get(game), dict) else None
        if (entry and entry.get("tree_schema_version") == 3 and not force_refresh
                and _catalog_entry_fresh(entry, minutes=10)):
            return {"game": game, "categories": entry.get("categories", []),
                    "sync": self._foxreload_sync_meta(cached), "cached": True}
        try:
            categories = await self._foxreload(ctx, ref).categories_for_game(game)
        except PluginError as error:
            failed = await self._foxreload_publish(ctx, ref, error.code, failed=True)
            ctx.scope.log("plugin_foxreload_categories_sync", "fail", error.code)
            if entry:
                return {"game": game, "categories": entry.get("categories", []), "stale": True,
                        "sync": self._foxreload_sync_meta(failed)}
            raise
        categories_map[game] = {"categories": categories, "tree_schema_version": 3,
                                "loaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        payload["categories_by_game"] = categories_map
        payload.setdefault("products_by_category", {})
        saved = await self._foxreload_publish(ctx, ref, payload)
        ctx.scope.log("plugin_foxreload_categories_sync", "ok", f"game={game};categories={len(categories)}")
        return {"game": game, "categories": categories, "sync": self._foxreload_sync_meta(saved)}

    async def foxreload_category_products(self, ctx: UserContext, category_id: str, *,
                                           force_refresh: bool = False) -> dict:
        if not isinstance(category_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", category_id):
            raise ValueError("Некорректный ID категории FoxReload.")
        ref, cached = await self._foxreload_snapshot(ctx)
        payload = cached.get("payload") if isinstance(cached.get("payload"), dict) else {}
        category_meta = None
        for entry in (payload.get("categories_by_game", {}) or {}).values():
            if not isinstance(entry, dict):
                continue
            category_meta = next((row for row in entry.get("categories", [])
                                  if isinstance(row, dict) and row.get("id") == category_id), None)
            if category_meta:
                break
        if not category_meta:
            raise ValueError("Сначала выбери категорию из каталога FoxReload.")
        products_cache = payload.get("products_by_category") if isinstance(payload.get("products_by_category"), dict) else {}
        saved_entry = products_cache.get(category_id) if isinstance(products_cache.get(category_id), dict) else None
        if (saved_entry and saved_entry.get("metadata_schema_version") == 2 and not force_refresh
                and _catalog_entry_fresh(saved_entry, minutes=10)):
            return {**saved_entry.get("data", {}), "sync": self._foxreload_sync_meta(cached), "cached": True}
        try:
            data = await self._foxreload(ctx, ref).products_for_selected_category(
                category_id, game=str(category_meta["game"]), category_name=str(category_meta.get("path") or category_meta["name"]))
            # Enrich descendant products with their actual nested category metadata.
            category_index: dict[str, dict[str, Any]] = {}
            for game_entry in (payload.get("categories_by_game", {}) or {}).values():
                if isinstance(game_entry, dict):
                    for row in game_entry.get("categories", []):
                        if isinstance(row, dict) and row.get("id") is not None:
                            category_index[str(row["id"])] = row
            enriched_products = []
            for product in data.get("products", []):
                if not isinstance(product, dict):
                    continue
                product_category_id = product.get("categoryId") or product.get("category_id")
                product_category = category_index.get(str(product_category_id)) if product_category_id is not None else None
                product_category = product_category or category_meta
                tags = product_category.get("tags") if isinstance(product_category.get("tags"), list) else []
                enriched_products.append({
                    **product,
                    "_pa_game": str(category_meta["game"]),
                    "_pa_category": str(product_category.get("name") or category_meta["name"]),
                    "_pa_category_path": str(product_category.get("path") or product_category.get("name") or category_meta.get("path") or category_meta["name"]),
                    "_pa_category_tags": tags,
                    "_pa_region": product_category.get("region") or product.get("region"),
                })
            data["products"] = enriched_products
        except PluginError as error:
            failed = await self._foxreload_publish(ctx, ref, error.code, failed=True)
            ctx.scope.log("plugin_foxreload_products_sync", "fail", error.code)
            if saved_entry and isinstance(saved_entry.get("data"), dict):
                return {**saved_entry["data"], "stale": True, "sync": self._foxreload_sync_meta(failed)}
            raise
        products_cache[category_id] = {"data": data, "metadata_schema_version": 2,
                                       "loaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        payload["products_by_category"] = products_cache
        saved = await self._foxreload_publish(ctx, ref, payload)
        ctx.scope.log("plugin_foxreload_products_sync", "ok",
                      f"category={category_id};products={data.get('product_count', 0)}")
        return {**data, "sync": self._foxreload_sync_meta(saved)}

    async def g2bulk_catalog(self, ctx: UserContext, *, force_refresh: bool = False) -> dict:
        cached = await _catalog_cache_get(ctx.scope, "g2bulk_public")
        last_success = cached.get("last_success_at") if cached else None
        if last_success:
            try:
                updated = datetime.fromisoformat(str(last_success).replace("Z", "+00:00"))
                fresh = datetime.now(timezone.utc) - updated < timedelta(minutes=5)
            except (TypeError, ValueError):
                fresh = False
            payload_version_ok = isinstance(cached.get("payload"), dict) and cached["payload"].get("catalog_schema_version") == G2BULK_CATALOG_SCHEMA
            if payload_version_ok and fresh:
                result = {**cached["payload"], "sync": self._foxreload_sync_meta(cached), "cached": True}
                if force_refresh:
                    result["refresh_limited"] = True
                return result
        try:
            catalog = await self.g2bulk_provider.execute(ctx, "catalog_read", {}, "read-only")
        except PluginError as error:
            failed = await _catalog_cache_error(ctx.scope, "g2bulk_public", error.code)
            ctx.scope.log("plugin_g2bulk_catalog_sync", "fail", error.code)
            if failed.get("last_success_at") and isinstance(failed.get("payload"), dict):
                return {**failed["payload"], "sync": self._foxreload_sync_meta(failed), "stale": True}
            raise
        saved = await _catalog_cache_save(ctx.scope, "g2bulk_public", catalog)
        ctx.scope.log("plugin_g2bulk_catalog_sync", "ok",
                      f"games={catalog.get('game_count', 0)};skus={catalog.get('sku_count', 0)}")
        return {**catalog, "sync": self._foxreload_sync_meta(saved)}

    async def connect_resellcodes(self, ctx: UserContext, api_key: str, *, reauthorize) -> dict:
        guard = supplier_owner_guard(ctx, reauthorize)
        api_key = str(api_key or "").strip()
        if not re.fullmatch(r"rsc_live_[0-9a-fA-F]{48}", api_key):
            raise ValueError("Некорректный API-ключ ReSellCodes.")
        previous_row = ctx.scope.get_plugin_connection("resellcodes_rest")
        previous = previous_row.get("secret_ref") if previous_row else None
        profile = await ReSellCodesClient(api_key).me()
        guard()
        if str(profile.get("status", "")).upper() != "ACTIVE":
            raise PluginError("account_inactive", "Аккаунт ReSellCodes не активен.")
        ref = self.secrets.put(ctx.user_id, api_key)
        try:
            ctx.scope.save_plugin_connection("resellcodes_rest", ref, "{}", expected_ref=previous,
                                             reauthorize=guard)
        except Exception:
            self.secrets.delete(ref, ctx.user_id)
            raise
        if previous and previous != ref:
            try:
                self.secrets.delete(previous, ctx.user_id)
            except SecretStoreError:
                pass
        ctx.scope.log("plugin_resellcodes_connect", "ok", "profile_verified_read_only")
        return {"connected": True, "plugin": "resellcodes_rest", "profile": profile}

    @staticmethod
    def _resellcodes_ref(ctx, expected=None):
        row = ctx.scope.get_plugin_connection("resellcodes_rest")
        ref = row.get("secret_ref") if row and row["status"] == "active" else None
        if expected is not None and ref != expected:
            raise PluginError("connection_changed", "Подключение ReSellCodes изменилось.", status=409)
        if not ref:
            raise PluginError("not_connected", "Сначала подключите API-ключ ReSellCodes.")
        return ref

    async def _resellcodes_snapshot(self, ctx):
        ref = self._resellcodes_ref(ctx)
        cached = await _catalog_cache_get(ctx.scope, "resellcodes_rest") or {}
        self._resellcodes_ref(ctx, ref)
        return ref, cached

    async def _resellcodes_publish(self, ctx, ref, value, *, failed=False):
        write = ctx.scope.mark_provider_catalog_sync_error if failed else ctx.scope.save_provider_catalog_cache
        try:
            result = await asyncio.to_thread(write, "resellcodes_rest", value, expected_ref=ref)
        except ValueError:
            self._resellcodes_ref(ctx, ref)
            raise
        self._resellcodes_ref(ctx, ref)
        return result

    def _resellcodes(self, ctx: UserContext, expected=None) -> ReSellCodesClient:
        ref = self._resellcodes_ref(ctx, expected)
        try:
            key = self.secrets.get(ref, ctx.user_id)
        except SecretStoreError as exc:
            raise PluginError("secret_unavailable", "API-ключ ReSellCodes недоступен; переподключите интеграцию.") from exc
        return ReSellCodesClient(key)

    async def resellcodes_me(self, ctx: UserContext) -> dict:
        return await self.resellcodes_provider.health(ctx)

    @staticmethod
    def _resellcodes_sync_meta(cache: dict | None) -> dict[str, Any]:
        cache = cache or {}
        return {"status": cache.get("sync_status", "never"),
                "last_attempt_at": cache.get("last_attempt_at"),
                "last_success_at": cache.get("last_success_at"),
                "last_error_code": cache.get("last_error_code")}

    async def resellcodes_catalog(self, ctx: UserContext, *, game: str | None = None,
                                  family: str = "topups", force_refresh: bool = False) -> dict:
        """Return one small category tree, never crawl every game's offers in one HTTP request."""
        supported_games = [game_name for game_name, _ in RESELLCODES_GAME_QUERIES]
        if family not in {"topups", "gift_cards"}:
            raise ValueError("Некорректный тип каталога ReSellCodes.")
        if family == "gift_cards":
            supported_games = list(GIFT_QUERIES)
        if game is None:
            return {"currency": "USD", "supported_games": supported_games,
                    "supported_families": ["topups", "gift_cards"], "categories": [],
                    "sync": self._resellcodes_sync_meta(await _catalog_cache_get(ctx.scope, "resellcodes_rest"))}
        if game not in supported_games:
            raise ValueError("Выбранная игра не поддерживается каталогом ReSellCodes.")

        ref, cached = await self._resellcodes_snapshot(ctx)
        payload = cached.get("payload") if isinstance(cached.get("payload"), dict) else {}
        category_key = f"{family}:{game}"
        categories_cache = payload.get("categories_by_game") if isinstance(payload.get("categories_by_game"), dict) else {}
        saved_entry = categories_cache.get(category_key) if isinstance(categories_cache.get(category_key), dict) else None
        if saved_entry and not force_refresh and _catalog_entry_fresh(saved_entry, minutes=5):
            return {"currency": "USD", "game": game, "family": family,
                    "categories": saved_entry.get("categories", []),
                    "sync": self._resellcodes_sync_meta(cached), "cached": True}

        try:
            categories = await self._resellcodes(ctx, ref).categories_for_game(game, family=family)
        except PluginError as error:
            failed = await self._resellcodes_publish(ctx, ref, error.code, failed=True)
            ctx.scope.log("plugin_resellcodes_categories_sync", "fail", error.code)
            previous = categories_cache.get(category_key) if isinstance(categories_cache, dict) else None
            if isinstance(previous, dict):
                return {"currency": "USD", "game": game, "family": family,
                        "categories": previous.get("categories", []), "stale": True,
                        "sync": self._resellcodes_sync_meta(failed)}
            raise

        categories_cache[category_key] = {
            "categories": categories,
            "loaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        payload["categories_by_game"] = categories_cache
        payload.setdefault("offers_by_category", {})
        saved = await self._resellcodes_publish(ctx, ref, payload)
        ctx.scope.log("plugin_resellcodes_categories_sync", "ok", f"game={game};categories={len(categories)}")
        return {"currency": "USD", "game": game, "family": family,
                "categories": categories, "sync": self._resellcodes_sync_meta(saved)}

    async def resellcodes_category_offers(self, ctx: UserContext, category_id: str, *,
                                          family: str = "topups", force_refresh: bool = False) -> dict:
        if family not in {"topups", "gift_cards"}:
            raise ValueError("Некорректный тип каталога ReSellCodes.")
        if not isinstance(category_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", category_id):
            raise ValueError("Некорректный ID категории ReSellCodes.")
        ref, cached = await self._resellcodes_snapshot(ctx)
        payload = cached.get("payload") if isinstance(cached.get("payload"), dict) else {}
        category_meta = None
        by_game = payload.get("categories_by_game", {})
        if isinstance(by_game, dict):
            for entry in by_game.values():
                if not isinstance(entry, dict):
                    continue
                category_meta = next((row for row in entry.get("categories", [])
                                      if isinstance(row, dict) and row.get("category_id") == category_id
                                      and (row.get("fulfillment_type") == "gift_card_code") == (family == "gift_cards")), None)
                if category_meta:
                    break
        if not category_meta or (family == "gift_cards") != (category_meta.get("fulfillment_type") == "gift_card_code"):
            raise ValueError("Сначала выберите категорию из каталога ReSellCodes.")

        offers_cache = payload.get("offers_by_category") if isinstance(payload.get("offers_by_category"), dict) else {}
        cache_key = f"{family}:{category_id}"
        cached_entry = offers_cache.get(cache_key) if isinstance(offers_cache.get(cache_key), dict) else None
        if cached_entry and not force_refresh and _catalog_entry_fresh(cached_entry, minutes=5):
            return {**cached_entry.get("data", {}), "category": category_meta,
                    "sync": self._resellcodes_sync_meta(cached), "cached": True}

        try:
            offers = await self._resellcodes(ctx, ref).category_offers(category_id, family=family)
        except PluginError as error:
            failed = await self._resellcodes_publish(ctx, ref, error.code, failed=True)
            ctx.scope.log("plugin_resellcodes_offers_sync", "fail", error.code)
            if cached_entry and isinstance(cached_entry.get("data"), dict):
                return {**cached_entry["data"], "category": category_meta, "stale": True,
                        "sync": self._resellcodes_sync_meta(failed)}
            raise

        offers_cache[cache_key] = {"data": offers,
                                   "loaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        payload["offers_by_category"] = offers_cache
        saved = await self._resellcodes_publish(ctx, ref, payload)
        ctx.scope.log("plugin_resellcodes_offers_sync", "ok",
                      f"category={category_id};offers={len(offers.get('offers', []))}")
        return {**offers, "category": category_meta, "sync": self._resellcodes_sync_meta(saved)}

    def disconnect(self, ctx: UserContext, plugin_key: str, *, reauthorize=None) -> bool:
        if plugin_key == "yupay_reseller":
            self._require_yupay_owner(ctx)
            previous = ctx.scope.get_plugin_connection(plugin_key)
            row = ctx.scope.delete_yupay_connection(ctx.telegram_id, previous["secret_ref"] if previous else None)
        elif plugin_key in {"resellcodes_rest", "foxreload_rest"}:
            if reauthorize is None:
                raise ValueError("Необходимо проверить права владельца.")
            guard = supplier_owner_guard(ctx, reauthorize)
            previous = ctx.scope.get_plugin_connection(plugin_key)
            row = ctx.scope.delete_plugin_connection(plugin_key,
                expected_ref=previous["secret_ref"] if previous else None, reauthorize=guard)
        else:
            row = ctx.scope.delete_plugin_connection(plugin_key)
        if row:
            try:
                self.secrets.delete(row["secret_ref"], ctx.user_id)
            except SecretStoreError:
                pass
            if plugin_key == "yupay_reseller":
                ctx.scope.log("plugin_yupay_disconnect", "ok", "credentials_removed")
            elif plugin_key == "foxreload_rest":
                ctx.scope.log("plugin_foxreload_disconnect", "ok", "credentials_removed")
            elif plugin_key == "resellcodes_rest":
                ctx.scope.log("plugin_resellcodes_disconnect", "ok", "credentials_removed")
        return bool(row)

    def _kosell(self, ctx: UserContext, *, expected_revision: str | None = None,
                bound_background: bool = False) -> KOSellClient:
        row = ctx.scope.get_plugin_connection("kosell_rentals")
        if row is None or row["status"] != "active":
            raise PluginError("not_connected", "Сначала подключите KOSell API ключ.")
        revision = _kosell_background_revision if bound_background else kosell_connection_revision
        if expected_revision is not None and revision(ctx, row) != expected_revision:
            raise PluginError("connection_changed", "Подключение KOSell или магазин изменились. Ничего не отправлено.")
        try:
            key = self.secrets.get(row["secret_ref"], ctx.user_id)
        except SecretStoreError as exc:
            raise PluginError("secret_unavailable", "API ключ KOSell недоступен; переподключите плагин.") from exc
        return KOSellClient(key)

    async def kosell_balance(self, ctx: UserContext) -> dict:
        return await self._kosell(ctx).balance()

    async def kosell_catalog(self, ctx: UserContext, search: str = "", currency: str = "RUB",
                            force_refresh: bool = False) -> dict:
        """Return KOSell rental products from a user-scoped cache, falling back to stale data on outages."""
        if currency not in {"RUB", "USD"}:
            raise ValueError("currency должен быть RUB или USD.")
        client = self._kosell(ctx)  # Validate the active, user-scoped connection before serving cached catalogue data.
        cache_key = "kosell_rentals"
        cached = await _catalog_cache_get(ctx.scope, cache_key) or {}
        cached_payload = cached.get("payload") if isinstance(cached.get("payload"), dict) else {}
        last_success_at = cached.get("last_success_at")
        fresh = False
        if last_success_at and not force_refresh:
            try:
                loaded = datetime.fromisoformat(str(last_success_at).replace("Z", "+00:00"))
                fresh = datetime.now(timezone.utc) - loaded < timedelta(minutes=5)
            except ValueError:
                fresh = False
        if fresh and cached_payload:
            return {**cached_payload, "products": self._kosell_catalog_products(cached_payload),
                    "sync": {"status": "ok", "last_success_at": last_success_at,
                             "cached": True, "stale": False}}
        try:
            catalog = await client.catalog("", currency)
            if not isinstance(catalog, dict):
                raise PluginError("invalid_response", "KOSell вернул неожиданный формат каталога.")
            products = self._kosell_catalog_products(catalog)
            if not products:
                # Preserve the provider's original body but expose a normalized empty list for the UI.
                catalog = {**catalog, "products": []}
            else:
                catalog = {**catalog, "products": products}
            saved = await _catalog_cache_save(ctx.scope, cache_key, catalog)
            ctx.scope.log("plugin_kosell_catalog_sync", "ok", f"products={len(products)};currency={currency}")
            return {**catalog, "sync": {"status": "ok", "last_success_at": saved.get("last_success_at"),
                                         "cached": False, "stale": False}}
        except PluginError as exc:
            failed = await _catalog_cache_error(ctx.scope, cache_key, f"{exc.code}_{exc.status or 0}")
            if cached_payload and self._kosell_catalog_products(cached_payload):
                ctx.scope.log("plugin_kosell_catalog_sync", "stale", f"error={exc.code};http={exc.status or 0}")
                return {**cached_payload, "products": self._kosell_catalog_products(cached_payload),
                        "sync": {"status": "error", "stale": True,
                                 "last_success_at": failed.get("last_success_at"),
                                 "last_error_code": f"HTTP_{exc.status}" if exc.status else exc.code}}
            raise

    @staticmethod
    def _kosell_catalog_products(payload: dict) -> list[dict]:
        """Normalize documented/legacy product collection envelopes without discarding source fields."""
        for key in ("products", "items", "results", "games", "rental_products", "available_products"):
            value = payload.get(key)
            if isinstance(value, list):
                return [dict(row) for row in value if isinstance(row, dict)]
        for wrapper in ("data", "result", "response", "catalog"):
            nested = payload.get(wrapper)
            if isinstance(nested, dict):
                rows = PluginManager._kosell_catalog_products(nested)
                if rows:
                    return rows
            if isinstance(nested, list):
                return [dict(row) for row in nested if isinstance(row, dict)]
        return []

    async def kosell_quote(self, ctx: UserContext, product_id: int, hours: int) -> dict:
        return await self._kosell(ctx).quote(product_id, hours)

    async def kosell_rent(self, ctx: UserContext, product_id: int, hours: int, currency: str,
                           operation_key: str, *, expected_revision: str | None = None,
                           max_price: str | None = None) -> dict:
        cap = normalize_kosell_cap(max_price) if max_price is not None else None
        if not is_uuid(operation_key):
            raise ValueError("operation_key должен быть UUID.")
        revision = kosell_connection_revision(ctx)
        if expected_revision is not None and revision != expected_revision:
            raise PluginError("connection_changed", "Подключение KOSell или магазин изменились.")
        base_action = f"rent:{int(product_id)}:{int(hours)}:{currency}"
        action = f"{base_action}:{revision}" + (f":{cap}" if cap is not None else "")
        pending = await asyncio.to_thread(self.repo.list_plugin_operations, ctx.user_id, "kosell_rentals", 100)
        if any((op.get("action") == base_action or str(op.get("action")).startswith(base_action + ":"))
               and op.get("status") in {"started", "unknown"}
               and op.get("operation_key") != operation_key for op in pending):
            raise PluginError("unresolved_same_rent", "Есть аренда с неизвестным исходом для этих параметров. Сначала проверьте её с прежним UUID в журнале.")
        row, created = await asyncio.to_thread(self.repo.begin_plugin_operation, ctx.user_id, "kosell_rentals", operation_key, action)
        if not created and row["status"] == "succeeded":
            return json.loads(row["result_json"] or "{}") | {"reused": True}
        if not created and row["status"] == "failed":
            raise PluginError("previous_failed", "Эта попытка завершилась ошибкой. Создайте новый UUID для новой аренды.")
        try:
            provider = self._kosell(ctx, expected_revision=revision)
            result = await provider.rent(product_id, hours, currency, operation_key,
                                         **({"max_price": cap} if cap is not None else {}))
        except PluginError as exc:
            state = "unknown" if exc.code in {"network_unknown", "upstream_error", "rate_limited",
                                             "idempotency_conflict", "invalid_response"} else "failed"
            self.repo.finish_plugin_operation(ctx.user_id, "kosell_rentals", operation_key, state,
                                             {"error_code": exc.code, "status": exc.status})
            raise
        # KOSell response may include delivery credentials; keep only rental identifiers and state.
        if not (result.get("rental_uid") or result.get("uid")):
            self.repo.finish_plugin_operation(ctx.user_id, "kosell_rentals", operation_key, "unknown",
                                             {"error_code": "rental_uid_missing"})
            raise PluginError("invalid_response", "KOSell не вернул ID аренды. Проверьте результат по прежнему UUID.")
        safe = {key: result[key] for key in ("rental_uid", "uid", "rental_number", "status", "delivery_status", "price", "currency") if key in result}
        self.repo.finish_plugin_operation(ctx.user_id, "kosell_rentals", operation_key, "succeeded", safe)
        return safe

    async def kosell_retry_operation(self, ctx: UserContext, operation_key: str) -> dict:
        row = await asyncio.to_thread(self.repo.get_plugin_operation, ctx.user_id, "kosell_rentals", operation_key)
        if row is None or row["status"] not in {"started", "unknown"}:
            raise PluginError("operation_not_retryable", "Повторная проверка доступна только для started/unknown операции.")
        parts = str(row["action"]).split(":")
        if len(parts) != 6 or parts[0] != "rent":
            raise PluginError("operation_not_supported", "Старая операция без проверенного лимита. Сверьте её в KOSell вручную.")
        if parts[4] != kosell_connection_revision(ctx):
            raise PluginError("connection_changed", "Подключение KOSell или магазин изменились; не повторяйте старую операцию.")
        return await self.kosell_rent(ctx, int(parts[1]), int(parts[2]), parts[3], operation_key,
                                     expected_revision=parts[4], max_price=normalize_kosell_cap(parts[5]))

    async def kosell_active(self, ctx: UserContext) -> dict:
        return await self._kosell(ctx).active_rentals()

    async def kosell_delivery(self, ctx: UserContext, rental_uid: str) -> dict:
        return await self._kosell(ctx).delivery(rental_uid)

    async def kosell_credentials(self, ctx: UserContext, rental_uid: str) -> dict:
        # Sensitive values are returned only to the validated Telegram Mini App identity; never persisted/logged.
        data = await self._kosell(ctx).credentials(rental_uid)
        return data

    async def kosell_extend_quote(self, ctx: UserContext, rental_uid: str, hours: int) -> dict:
        return await self._kosell(ctx).extend_quote(rental_uid, hours)

    async def kosell_extend(self, ctx: UserContext, rental_uid: str, hours: int, currency: str,
                            operation_key: str, *, expected_revision: str | None = None,
                            max_price: str | None = None) -> dict:
        cap = normalize_kosell_cap(max_price) if max_price is not None else None
        if not is_uuid(operation_key):
            raise ValueError("operation_key должен быть UUID.")
        revision = kosell_connection_revision(ctx)
        if expected_revision is not None and revision != expected_revision:
            raise PluginError("connection_changed", "Подключение KOSell или магазин изменились.")
        base_action = f"extend:{rental_uid}:{int(hours)}:{currency}"
        action = f"{base_action}:{revision}" + (f":{cap}" if cap is not None else "")
        pending = await asyncio.to_thread(self.repo.list_plugin_operations, ctx.user_id, "kosell_rentals", 100)
        if any((op.get("action") == base_action or str(op.get("action")).startswith(base_action + ":"))
               and op.get("status") in {"started", "unknown"}
               and op.get("operation_key") != operation_key for op in pending):
            raise PluginError("unresolved_same_extension", "Есть продление с неизвестным исходом. Сверьте аренду в KOSell.")
        row, created = await asyncio.to_thread(self.repo.begin_plugin_operation, ctx.user_id, "kosell_rentals", operation_key, action)
        if not created and row["status"] == "succeeded":
            return json.loads(row["result_json"] or "{}") | {"reused": True}
        if not created and row["status"] in {"started", "unknown"}:
            raise PluginError("unknown_operation", "Продление уже запущено или имеет неизвестный исход. Сверьте аренду в KOSell.")
        try:
            provider = self._kosell(ctx, expected_revision=revision)
            result = await provider.extend(rental_uid, hours, currency,
                                           **({"max_price": cap, "operation_key": operation_key} if cap is not None else {}))
        except PluginError as exc:
            await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                                    "unknown" if exc.code in {"network_unknown", "upstream_error", "rate_limited",
                                                              "idempotency_conflict", "invalid_response"} else "failed",
                                    {"error_code": exc.code, "status": exc.status})
            raise
        if cap is not None and str(result.get("rental_uid") or result.get("uid") or "") != str(rental_uid):
            await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                                    "unknown", {"error_code": "rental_uid_missing_or_changed"})
            raise PluginError("invalid_response", "KOSell не подтвердил аренду при продлении. Сверьте статус вручную.")
        safe = {key: result[key] for key in ("rental_uid", "rental_number", "status", "expires_at", "price", "currency") if key in result}
        await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key, "succeeded", safe)
        return safe

    async def kosell_terminate(self, ctx: UserContext, rental_uid: str, operation_key: str) -> dict:
        action = f"terminate:{rental_uid}"
        row, created = await asyncio.to_thread(self.repo.begin_plugin_operation, ctx.user_id, "kosell_rentals", operation_key, action)
        if not created and row["status"] == "succeeded":
            return json.loads(row["result_json"] or "{}") | {"reused": True}
        if not created and row["status"] in {"started", "unknown"}:
            raise PluginError("unknown_operation", "Завершение аренды уже запущено или имеет неизвестный исход. Сверьте статус в KOSell.")
        try:
            result = await self._kosell(ctx).terminate(rental_uid)
        except PluginError as exc:
            await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                                    "unknown" if exc.code in {"network_unknown", "upstream_error", "rate_limited"} else "failed",
                                    {"error_code": exc.code, "status": exc.status})
            raise
        safe = {key: result[key] for key in ("rental_uid", "rental_number", "status") if key in result}
        await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key, "succeeded", safe)
        return safe

    async def kosell_offline_subscription(self, ctx: UserContext) -> dict:
        return await self._kosell(ctx).offline_subscription()

    async def kosell_offline_catalog(self, ctx: UserContext, search: str = "") -> dict:
        return await self._kosell(ctx).offline_catalog(search=search)

    async def kosell_offline_library(self, ctx: UserContext, buyer_ref: str | None = None) -> dict:
        return await self._kosell(ctx).offline_library(buyer_ref, limit=50)

    async def kosell_offline_account(self, ctx: UserContext, product_id: int, buyer_ref: str) -> dict:
        return await self._kosell(ctx).offline_account(product_id, buyer_ref)

    async def kosell_offline_buyers(self, ctx: UserContext, search: str = "", limit: int = 50,
                                   before: int | None = None) -> dict:
        return await self._kosell(ctx).offline_buyers(search=search, limit=limit, before=before)

    async def kosell_offline_subscription_quote(self, ctx: UserContext, currency: str = "RUB") -> dict:
        return await self._kosell(ctx).offline_subscription_quote(currency)

    async def kosell_offline_subscription_purchase(self, ctx: UserContext, quote_id: str,
                                                    operation_key: str) -> dict:
        action = f"offline_subscription_purchase:{quote_id}"
        row, created = await asyncio.to_thread(self.repo.begin_plugin_operation, ctx.user_id,
            "kosell_rentals", operation_key, action)
        if not created:
            if row["status"] == "succeeded":
                return json.loads(row.get("result_json") or "{}") | {"reused": True}
            if row["status"] == "failed":
                raise PluginError("previous_failed", "Эта попытка покупки завершилась ошибкой. Получите новую котировку и используйте новый UUID.")
            if row["status"] in {"started", "unknown"}:
                attempt = await self._kosell(ctx).offline_subscription_attempt(operation_key)
                if attempt.get("committed") is True:
                    safe = {key: attempt[key] for key in ("committed", "status", "amount", "currency", "expires_at") if key in attempt}
                    await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals",
                                             operation_key, "succeeded", safe)
                    return safe | {"reconciled": True}
                if attempt.get("committed") is not False:
                    raise PluginError("unknown_operation", "Не удалось однозначно сверить покупку. Новый платёж не запускается.")
                # KOSell documents replay with the same UUID as safe when the attempt did not commit.
        try:
            result = await self._kosell(ctx).offline_subscription_purchase(quote_id, operation_key)
        except PluginError as error:
            await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                "unknown" if error.code in {"network_unknown", "upstream_error", "rate_limited"} else "failed",
                {"error_code": error.code, "status": error.status})
            raise
        safe = {key: result[key] for key in ("committed", "status", "amount", "currency", "expires_at", "subscription") if key in result}
        if result.get("committed") is False:
            safe["error_code"] = "subscription_not_committed"
            await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals",
                                     operation_key, "failed", safe)
            raise PluginError("subscription_not_committed", "KOSell не подтвердил оплату подписки. Получите новую котировку перед следующей попыткой.")
        await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                                 "succeeded", safe)
        return safe

    async def kosell_offline_auto_renew(self, ctx: UserContext, enabled: bool) -> dict:
        result = await self._kosell(ctx).offline_subscription_auto_renew(enabled)
        return {key: result[key] for key in ("auto_renew", "enabled", "status", "renewal_at") if key in result}

    async def kosell_offline_guard_rules(self, ctx: UserContext, issue_id: int, buyer_ref: str) -> dict:
        return await self._kosell(ctx).offline_guard_rules(issue_id, buyer_ref)

    async def kosell_offline_guard(self, ctx: UserContext, issue_id: int, buyer_ref: str,
                                   operation_key: str) -> dict:
        action = f"offline_guard:{int(issue_id)}"
        previous = await asyncio.to_thread(self.repo.get_latest_plugin_operation,
            ctx.user_id, "kosell_rentals", action)
        if previous and previous.get("operation_key") != operation_key and previous.get("status") in {"started", "unknown"}:
            raise PluginError("guard_operation_unknown", "Предыдущий запрос Guard имеет неизвестный исход. Сначала повторите его с тем же UUID.")
        row, created = await asyncio.to_thread(self.repo.begin_plugin_operation, ctx.user_id,
            "kosell_rentals", operation_key, action)
        if not created and row["status"] == "succeeded":
            raise PluginError("guard_attempt_completed", "Этот код уже был получен ранее. Для нового кода создайте новый запрос.")
        if not created and row["status"] == "failed":
            raise PluginError("guard_attempt_failed", "Попытка Guard уже завершилась ошибкой. Проверьте лимиты и создайте новый запрос.")
        try:
            # Reusing the same UUID after an ambiguous response returns the same attempt without consuming a new slot.
            result = await self._kosell(ctx).offline_guard(issue_id, buyer_ref, operation_key)
        except PluginError as error:
            await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                "unknown" if error.code in {"network_unknown", "upstream_error", "rate_limited"} else "failed",
                {"error_code": error.code, "status": error.status})
            raise
        safe = {key: result[key] for key in ("status", "received_at", "retry_after", "replayed") if key in result}
        await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                                 "succeeded", safe)
        return result

    async def is_kosell_mapped(self, ctx: UserContext, deal: dict) -> bool:
        if ctx.scope.connection_id is None or str(deal.get("direction", "")).upper() != "OUT":
            return False
        item_id = str(deal.get("item_id") or deal.get("itemId") or "").strip()
        deal_id = str(deal.get("playerok_deal_id") or deal.get("deal_id") or deal.get("id") or "").strip()
        if not item_id or not deal_id:
            return False
        rental = await asyncio.to_thread(self.repo.get_kosell_mapping, ctx.user_id, ctx.scope.connection_id, item_id)
        offline = await asyncio.to_thread(self.repo.get_kosell_offline_mapping, ctx.user_id, ctx.scope.connection_id, item_id)
        paid = await asyncio.to_thread(ctx.scope.get_deal_by_playerok_id, deal_id)
        if not paid or not paid.paid_at_verified or not paid.paid_at:
            return False
        # Either provider mapping is sufficient, but it must predate the verified payment.
        return any(row and row.get("enabled") and row.get("updated_at", "") <= paid.paid_at
                   for row in (rental, offline))

    @staticmethod
    def _offline_issue_id(data: dict) -> int | None:
        queue = [data]
        seen: set[int] = set()
        while queue:
            item = queue.pop(0)
            if not isinstance(item, dict) or id(item) in seen:
                continue
            seen.add(id(item))
            for key in ("issue_id", "id"):
                value = item.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    return value
                if isinstance(value, str) and value.isdigit() and int(value) > 0:
                    return int(value)
            for value in item.values():
                if isinstance(value, dict):
                    queue.append(value)
                elif isinstance(value, list):
                    queue.extend(child for child in value if isinstance(child, dict))
        return None

    @staticmethod
    def _offline_explicit_issue_id(data: dict) -> int | None:
        """Return only a provider field explicitly named issue_id, never a generic account id."""
        queue = [data]
        seen: set[int] = set()
        while queue:
            item = queue.pop(0)
            if not isinstance(item, dict) or id(item) in seen:
                continue
            seen.add(id(item))
            value = item.get("issue_id")
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
            if isinstance(value, str) and value.isdigit() and int(value) > 0:
                return int(value)
            for child in item.values():
                if isinstance(child, dict):
                    queue.append(child)
                elif isinstance(child, list):
                    queue.extend(value for value in child if isinstance(value, dict))
        return None

    @staticmethod
    def _offline_credentials(data: dict) -> tuple[str, str]:
        """Extract only explicitly named credential fields; never persist the returned source."""
        login_keys = ("login", "username", "email", "account_login", "steam_login")
        password_keys = ("password", "pass", "account_password", "steam_password")
        stack = [data]
        seen: set[int] = set()
        while stack:
            current = stack.pop(0)
            if not isinstance(current, dict) or id(current) in seen:
                continue
            seen.add(id(current))
            login = next((str(current.get(key) or "") for key in login_keys if current.get(key)), "")
            password = next((str(current.get(key) or "") for key in password_keys if current.get(key)), "")
            if login and password:
                return login, password
            for value in current.values():
                if isinstance(value, dict):
                    stack.append(value)
                elif isinstance(value, list):
                    stack.extend(x for x in value if isinstance(x, dict))
        return "", ""

    async def _kosell_offline_deliver(self, ctx: UserContext, playerok_client, row: dict,
                                     issue_id: int, provider, revision: str, *, bound_background=False) -> dict:
        connection_id = int(row["connection_id"])
        deal_id = str(row["playerok_deal_id"])
        issue_data = {}
        details_error = ""
        try:
            issue_data = await provider.offline_issue_details(issue_id, str(row["buyer_ref"]))
        except PluginError as error:
            details_error = error.code
        if self._offline_explicit_issue_id(issue_data) not in (None, issue_id):
            await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
                ctx.user_id, connection_id, deal_id, "unknown", error_code="account_issue_mismatch")
            return {"status": "unknown", "reason": "account_issue_mismatch", "issue_id": issue_id}
        login, password = self._offline_credentials(issue_data)
        if not login or not password:
            # KOSell exposes current credentials through /offline/games/{id}/account;
            # issue details may contain only issue metadata. Never persist this response.
            try:
                account_data = await provider.offline_account(int(row["kosell_product_id"]), str(row["buyer_ref"]))
                account_issue_id = self._offline_explicit_issue_id(account_data)
                if account_issue_id != issue_id:
                    await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
                        ctx.user_id, connection_id, deal_id, "unknown", issue_id=issue_id,
                        error_code="account_issue_mismatch")
                    return {"status": "unknown", "reason": "current_account_does_not_match_issue", "issue_id": issue_id}
                login, password = self._offline_credentials(account_data)
            except PluginError as error:
                await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
                    ctx.user_id, connection_id, deal_id, "waiting", issue_id=issue_id, error_code=error.code)
                return {"status": "waiting", "issue_id": issue_id, "error_code": error.code}
        if not login or not password or len(login) > 500 or len(password) > 500:
            await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
                ctx.user_id, connection_id, deal_id, "unknown", issue_id=issue_id,
                error_code="credentials_shape_unknown" if not details_error else "credentials_unavailable")
            if self.notify:
                try:
                    await self.notify(ctx.telegram_id, f"KOSell Offline: аккаунт по сделке {deal_id} получен, но поля доступа не распознаны. Проверьте карточку клиента в KOSell.")
                except Exception:
                    pass
            return {"status": "unknown", "reason": "credentials_shape_unknown", "issue_id": issue_id}
        message = (f"🎮 Ваш аккаунт\nЛогин: {login}\nПароль: {password}\n\n"
                   "Для Steam Guard напишите продавцу. Данные доступа не пересылайте третьим лицам.")
        saved = await asyncio.to_thread(self.repo.get_kosell_offline_fulfillment, ctx.user_id, connection_id, deal_id)
        if not saved or saved.get("issue_id") != issue_id:
            return {"status": "unknown", "reason": "receipt_changed"}
        claimed = await asyncio.to_thread(self.repo.claim_kosell_offline_fulfillment_send,
                                           ctx.user_id, connection_id, deal_id, issue_id)
        if not claimed:
            current = await asyncio.to_thread(self.repo.get_kosell_offline_fulfillment,
                                               ctx.user_id, connection_id, deal_id)
            return {"status": "duplicate" if current and current.get("status") == "sent" else "unknown",
                    "reason": "delivery_send_already_claimed", "issue_id": issue_id}
        blocked = await self._kosell_deal_block(ctx, playerok_client, row, revision, receipt=issue_id, sending=True,
                                                bound_background=bound_background)
        if blocked:
            return blocked
        try:
            await playerok_client.send_message(row["chat_id"], message)
        except Exception as error:  # send outcome is ambiguous; credentials are never auto-sent twice
            await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
                ctx.user_id, connection_id, deal_id, "unknown", issue_id=issue_id,
                error_code=type(error).__name__)
            if self.notify:
                try:
                    await self.notify(ctx.telegram_id, f"KOSell Offline: результат отправки аккаунта по сделке {deal_id} неизвестен. Проверьте чат Playerok вручную перед повтором.")
                except Exception:
                    pass
            return {"status": "unknown", "reason": "playerok_message_outcome_unknown", "issue_id": issue_id}
        await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
            ctx.user_id, connection_id, deal_id, "sent", issue_id=issue_id)
        if self.notify:
            try:
                await self.notify(ctx.telegram_id, f"KOSell Offline: аккаунт по сделке {deal_id} выдан покупателю.")
            except Exception:
                pass
        return {"status": "sent", "issue_id": issue_id, "deal_id": deal_id}

    @staticmethod
    def _kosell_revision(ctx, *, bound_background=False):
        try:
            return (_kosell_background_revision if bound_background else kosell_connection_revision)(ctx)
        except PluginError:
            return None

    @staticmethod
    def _kosell_buyer_ref(ctx, buyer_id):
        digest = hashlib.sha256(f"{ctx.user_id}:{ctx.scope.connection_id}:{buyer_id}".encode()).hexdigest()
        return f"po_{digest[:48]}"

    @staticmethod
    def _kosell_operation_key(ctx, paid, mapping, chat_id, revision):
        # Bind the existing unique per-deal row to the original payment, SKU and
        # credentials across restarts. Never replace an existing provider UUID.
        identity = ["kosell-v2", ctx.user_id, ctx.scope.connection_id, revision,
                    paid.playerok_deal_id, paid.item_id, paid.buyer_id, chat_id,
                    paid.id, paid.paid_at, mapping]
        return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(identity, sort_keys=True)))

    @staticmethod
    def _kosell_matches(deal, paid, chat_id, account):
        if not isinstance(deal, dict) or deal.get("direction") != "OUT" or deal.get("status") != "PAID":
            return False
        if requires_manual_delivery(deal):
            return False
        for expected, names in (
            (paid.playerok_deal_id, ("id", "playerok_deal_id", "deal_id")),
            (paid.item_id, ("item_id", "itemId")),
            (paid.buyer_id, ("buyer_id", "buyerId")),
            (chat_id, ("chat_id", "chatId")),
        ):
            values = [deal[name] for name in names if name in deal]
            if (not isinstance(expected, str) or not expected.strip() or expected != expected.strip()
                    or not values or any(value != expected for value in values)):
                return False
        return all(deal[name] == account for name in ("account_id", "playerok_account_id") if name in deal)

    async def _kosell_new_destination(self, ctx, client, deal, paid, chat_id):
        # Reject incomplete events before reserving the unique destination in the queue.
        try:
            store = await asyncio.to_thread(ctx.scope.get_connection, ctx.scope.connection_id)
            account = client.verified_account_id()
            if not store or store.status != "active" or account != store.playerok_account_id:
                return False
            fresh = await client.get_deal(paid.playerok_deal_id)
            return (account and self._kosell_matches(deal, paid, chat_id, account)
                    and self._kosell_matches(fresh, paid, chat_id, account))
        except Exception:
            return False

    def _kosell_current(self, ctx, client, row, fresh, event, revision, *, bound_background=False):
        from core.permissions import Feature, FEATURE_MIN_PLAN

        uid, cid = ctx.user_id, ctx.scope.connection_id
        required = {Feature.PLUGINS, Feature.AUTO_DELIVERY}
        if cid is None or ctx.scope.user_id != uid or not required <= ctx.enabled_features:
            return False
        user = self.repo.get_user(uid)
        if not user or user.status != "active":
            return False
        if ctx.team_role:
            member = self.repo.find_team_member_by_telegram_id(ctx.telegram_id)
            if (not member or member["owner_user_id"] != uid or member["role"] != ctx.team_role
                    or ctx.team_role == "analyst"):
                return False
        elif user.telegram_id != ctx.telegram_id:
            return False
        if not ctx.is_owner:
            sub = self.repo.current_subscription(uid)
            if not sub or any(f.value not in sub.enabled_features or sub.plan.rank < FEATURE_MIN_PLAN[f].rank
                              for f in required):
                return False
        store = ctx.scope.get_connection(cid)
        if (not store or store.status != "active" or store.user_id != uid or not store.credentials_ref
                or not store.playerok_account_id or client.verified_account_id() != store.playerok_account_id
                or (_kosell_background_revision if bound_background else kosell_connection_revision)(ctx) != revision):
            return False
        deal_id, item_id = row["playerok_deal_id"], row["playerok_item_id"]
        paid = ctx.scope.get_deal_by_playerok_id(deal_id)
        if (not paid or paid.user_id != uid or paid.status != "PAID" or not paid.paid_at_verified
                or not paid.paid_at or paid.item_id != item_id or paid.playerok_deal_id != deal_id
                or not self._kosell_matches(fresh, paid, row["chat_id"], store.playerok_account_id)
                or (event is not None and not self._kosell_matches(event, paid, row["chat_id"], store.playerok_account_id))):
            return False
        offline = "buyer_ref" in row
        lookup = self.repo.get_kosell_offline_mapping if offline else self.repo.get_kosell_mapping
        mapping = lookup(uid, cid, item_id)
        if (not mapping or not mapping["enabled"] or not mapping["updated_at"]
                or mapping["updated_at"] > paid.paid_at or mapping["playerok_item_id"] != item_id
                or row["kosell_product_id"] != mapping["kosell_product_id"]
                or row["operation_key"] != self._kosell_operation_key(ctx, paid, mapping, row["chat_id"], revision)):
            return False
        if offline:
            return row["buyer_ref"] == self._kosell_buyer_ref(ctx, paid.buyer_id)
        return all(row[k] == mapping[k] for k in ("duration_hours", "currency")) and row["buyer_id"] == paid.buyer_id

    async def _kosell_deal_block(self, ctx, client, row, revision, *, event=None, receipt=None, sending=False,
                                 bound_background=False):
        offline = "buyer_ref" in row
        get = self.repo.get_kosell_offline_fulfillment if offline else self.repo.get_kosell_fulfillment
        update = self.repo.update_kosell_offline_fulfillment if offline else self.repo.update_kosell_fulfillment
        key = (ctx.user_id, ctx.scope.connection_id, row["playerok_deal_id"])
        field = "issue_id" if offline else "rental_uid"
        current = None
        statuses = {"sending"} if sending else ({"issued", "rented", "waiting"} if receipt else {"started", "unknown"})
        try:
            fresh = await client.get_deal(key[2])
            current = await asyncio.to_thread(get, *key)
            if (current and current["status"] in statuses and current.get(field) == receipt
                    and all(current[k] == row[k] for k in ("id", "operation_key", "chat_id", "playerok_item_id"))
                    and await asyncio.to_thread(self._kosell_current, ctx, client, current, fresh, event, revision,
                                                bound_background=bound_background)):
                return None
        except Exception:
            # No cached destination on a failed read. Cancellation still propagates.
            pass
        reason = "destination_unverified"
        if receipt:
            if current is None:
                current = await asyncio.to_thread(get, *key)
            if current and current.get(field) == receipt and current["status"] in statuses:
                await asyncio.to_thread(update, *key, "unknown", error_code=reason)
            return {"status": "unknown", "reason": reason, field: receipt}
        return {"status": "needs_review", "reason": reason}

    async def kosell_offline_resume_fulfillment(self, ctx: UserContext, playerok_client,
                                                deal_id: str, *, created: bool = False) -> dict:
        return await self._resume_verified_offline(ctx, playerok_client, deal_id, created=created)

    async def _resume_verified_offline(self, ctx: UserContext, playerok_client, deal_id: str, *, created: bool, event=None,
                                       bound_background=False) -> dict:
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            return {"status": "skipped", "reason": "playerok_connection_missing"}
        row = await asyncio.to_thread(self.repo.get_kosell_offline_fulfillment,
                                      ctx.user_id, connection_id, str(deal_id))
        if row is None:
            return {"status": "not_found"}
        if row["status"] == "sent":
            return {"status": "duplicate", "deal_id": str(deal_id)}
        issue_id = int(row["issue_id"]) if row.get("issue_id") else None
        if row["status"] == "sending" or (row["status"] == "unknown" and issue_id is not None):
            return {"status": "unknown", "reason": "previous_delivery_outcome_requires_manual_check", "issue_id": issue_id}

        revision = self._kosell_revision(ctx, bound_background=bound_background)
        blocked = await self._kosell_deal_block(ctx, playerok_client, row, revision, event=event, receipt=issue_id, bound_background=bound_background)
        if blocked:
            return blocked
        provider = self._kosell(ctx, expected_revision=revision, bound_background=bound_background)
        if issue_id is None:
            try:
                if not created:
                    attempt = await provider.offline_issue_attempt(str(row["operation_key"]), str(row["buyer_ref"]))
                    if attempt.get("committed") is True:
                        issue_id = self._offline_issue_id(attempt)
                    elif attempt.get("committed") is not False:
                        await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
                            ctx.user_id, connection_id, deal_id, "unknown", error_code="attempt_state_unknown")
                        return {"status": "unknown", "reason": "provider_attempt_state_unknown"}
                if issue_id is None:
                    if not created:
                        blocked = await self._kosell_deal_block(ctx, playerok_client, row, revision, event=event, bound_background=bound_background)
                        if blocked:
                            return blocked
                    issued = await provider.offline_issue(int(row["kosell_product_id"]), str(row["buyer_ref"]),
                                                          str(row["operation_key"]))
                    if issued.get("committed") is False:
                        await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
                            ctx.user_id, connection_id, deal_id, "failed", error_code="issue_not_committed")
                        return {"status": "failed", "reason": "issue_not_committed"}
                    issue_id = self._offline_issue_id(issued)
                    if issue_id is None and issued.get("committed") is True:
                        attempt = await provider.offline_issue_attempt(str(row["operation_key"]), str(row["buyer_ref"]))
                        issue_id = self._offline_issue_id(attempt) if attempt.get("committed") is True else None
            except PluginError as error:
                state = "unknown" if error.code in {"network_unknown", "upstream_error", "rate_limited"} else "failed"
                await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
                    ctx.user_id, connection_id, deal_id, state, error_code=error.code)
                if self.notify:
                    try:
                        await self.notify(ctx.telegram_id, f"KOSell Offline: выдача сделки {deal_id} имеет статус {state} ({error.code}).")
                    except Exception:
                        pass
                return {"status": state, "error_code": error.code}
            if issue_id is None:
                await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
                    ctx.user_id, connection_id, deal_id, "unknown", error_code="issue_id_missing")
                return {"status": "unknown", "reason": "provider_response_missing_issue_id"}
            await asyncio.to_thread(self.repo.update_kosell_offline_fulfillment,
                ctx.user_id, connection_id, deal_id, "issued", issue_id=issue_id)
            blocked = await self._kosell_deal_block(ctx, playerok_client, row, revision, receipt=issue_id, bound_background=bound_background)
            if blocked:
                return blocked
        return await self._kosell_offline_deliver(ctx, playerok_client, row, issue_id, provider, revision,
                                                  bound_background=bound_background)

    async def kosell_offline_auto_fulfill(self, ctx: UserContext, playerok_client, deal: dict) -> dict:
        """Issue one KOSell Offline account for one verified paid Playerok buyer."""
        from core.permissions import Feature
        if Feature.PLUGINS not in ctx.enabled_features or Feature.AUTO_DELIVERY not in ctx.enabled_features:
            return {"status": "denied", "reason": "feature_disabled"}
        if str(deal.get("direction", "")).upper() != "OUT" or str(deal.get("status", "")).upper() != "PAID":
            return {"status": "skipped", "reason": "not_paid_outgoing"}
        if requires_manual_delivery(deal):
            return {"status": "needs_review", "reason": QUANTITY_REVIEW}
        connection_id = ctx.scope.connection_id
        item_id = str(deal.get("item_id") or deal.get("itemId") or "").strip()
        deal_id = str(deal.get("playerok_deal_id") or deal.get("deal_id") or deal.get("id") or "").strip()
        chat_id = str(deal.get("chat_id") or deal.get("chatId") or "").strip()
        buyer_id = deal.get("buyer_id") or deal.get("buyerId")
        if connection_id is None or not item_id or not deal_id or not chat_id or buyer_id is None:
            return {"status": "skipped", "reason": "missing_stable_buyer_or_deal_context"}
        mapping = await asyncio.to_thread(self.repo.get_kosell_offline_mapping, ctx.user_id, connection_id, item_id)
        if not mapping or not mapping.get("enabled"):
            return {"status": "not_mapped"}
        paid = await asyncio.to_thread(ctx.scope.get_deal_by_playerok_id, deal_id)
        if not paid or not paid.paid_at_verified or not paid.paid_at:
            return {"status": "skipped", "reason": "paid_time_not_verified"}
        if mapping.get("updated_at", "") > paid.paid_at:
            return {"status": "skipped", "reason": "mapping_created_after_payment"}

        # Opaque stable customer namespace; no Playerok buyer ID is stored in this fulfillment record.
        buyer_ref = self._kosell_buyer_ref(ctx, buyer_id)
        revision = self._kosell_revision(ctx, bound_background=True)
        if not revision:
            return {"status": "needs_review", "reason": "connection_unverified"}
        existing = await asyncio.to_thread(self.repo.get_kosell_offline_fulfillment, ctx.user_id, connection_id, deal_id)
        if not existing and not await self._kosell_new_destination(ctx, playerok_client, deal, paid, chat_id):
            return {"status": "needs_review", "reason": "destination_unverified"}
        operation_key = self._kosell_operation_key(ctx, paid, mapping, chat_id, revision)
        row, created = await asyncio.to_thread(self.repo.begin_kosell_offline_fulfillment,
            ctx.user_id, connection_id, deal_id, item_id, chat_id, buyer_ref, mapping, operation_key)
        if row["status"] == "failed":
            return {"status": "failed", "error_code": row.get("error_code", "")}
        if row["status"] in {"sending", "unknown"} and row.get("issue_id"):
            return {"status": "unknown", "reason": "previous_delivery_outcome_requires_manual_check"}
        return await self._resume_verified_offline(ctx, playerok_client, deal_id, created=created, event=dict(deal), bound_background=True)

    async def kosell_auto_fulfill(self, ctx: UserContext, playerok_client, deal: dict) -> dict:
        """Fulfill a mapped PAID Playerok order with KOSell; safe on replay and startup history sync."""
        from core.permissions import Feature
        if Feature.PLUGINS not in ctx.enabled_features or Feature.AUTO_DELIVERY not in ctx.enabled_features:
            return {"status": "denied", "reason": "feature_disabled"}
        if str(deal.get("direction", "")).upper() != "OUT" or str(deal.get("status", "")).upper() != "PAID":
            return {"status": "skipped", "reason": "not_paid_outgoing"}
        if requires_manual_delivery(deal):
            return {"status": "needs_review", "reason": QUANTITY_REVIEW}
        item_id = str(deal.get("item_id") or deal.get("itemId") or "").strip()
        deal_id = str(deal.get("playerok_deal_id") or deal.get("deal_id") or deal.get("id") or "").strip()
        chat_id = str(deal.get("chat_id") or deal.get("chatId") or "").strip()
        buyer_id = deal.get("buyer_id") or deal.get("buyerId")
        connection_id = ctx.scope.connection_id
        if not item_id or not deal_id or not chat_id or connection_id is None:
            return {"status": "skipped", "reason": "missing_deal_context"}
        rental_mapping = await asyncio.to_thread(self.repo.get_kosell_mapping, ctx.user_id, connection_id, item_id)
        offline_mapping = await asyncio.to_thread(self.repo.get_kosell_offline_mapping, ctx.user_id, connection_id, item_id)
        paid_record = await asyncio.to_thread(ctx.scope.get_deal_by_playerok_id, deal_id)
        if not paid_record or not paid_record.paid_at_verified or not paid_record.paid_at:
            return {"status": "skipped", "reason": "paid_time_not_verified"}
        rental_eligible = bool(rental_mapping and rental_mapping.get("enabled")
                              and rental_mapping.get("updated_at", "") <= paid_record.paid_at)
        offline_eligible = bool(offline_mapping and offline_mapping.get("enabled")
                                and offline_mapping.get("updated_at", "") <= paid_record.paid_at)
        # Prefer the existing rental workflow when both mappings were active at payment time.
        # If only Offline was eligible, route to it instead of silently skipping the order.
        if not rental_eligible:
            if offline_eligible:
                return await self.kosell_offline_auto_fulfill(ctx, playerok_client, deal)
            if ((rental_mapping and rental_mapping.get("enabled"))
                    or (offline_mapping and offline_mapping.get("enabled"))):
                return {"status": "skipped", "reason": "mapping_created_after_payment"}
            return {"status": "not_mapped"}
        mapping = rental_mapping
        revision = self._kosell_revision(ctx, bound_background=True)
        if not revision:
            return {"status": "needs_review", "reason": "connection_unverified"}
        existing = await asyncio.to_thread(self.repo.get_kosell_fulfillment, ctx.user_id, connection_id, deal_id)
        if not existing and not await self._kosell_new_destination(ctx, playerok_client, deal, paid_record, chat_id):
            return {"status": "needs_review", "reason": "destination_unverified"}
        operation_key = self._kosell_operation_key(ctx, paid_record, mapping, chat_id, revision)
        row, created = await asyncio.to_thread(self.repo.begin_kosell_fulfillment, ctx.user_id, connection_id,
                                               deal_id, item_id, chat_id, buyer_id, mapping, operation_key)
        if row["status"] == "sent":
            return {"status": "duplicate", "deal_id": deal_id}
        if row["status"] == "failed":
            return {"status": "failed", "error_code": row.get("error_code", "")}
        if row["status"] == "sending" or (row["status"] == "unknown" and row.get("rental_uid")):
            return {"status": "unknown", "reason": "previous_delivery_outcome_unknown"}
        rental_uid = row.get("rental_uid")
        blocked = await self._kosell_deal_block(ctx, playerok_client, row, revision, event=deal, receipt=rental_uid, bound_background=True)
        if blocked:
            return blocked
        provider = self._kosell(ctx, expected_revision=revision, bound_background=True)
        if row["status"] in {"started", "unknown"} and not rental_uid:
            try:
                rent_result = await provider.rent(int(row["kosell_product_id"]), int(row["duration_hours"]),
                                                 str(row["currency"]), row["operation_key"])
            except PluginError as error:
                state = "unknown" if error.code in {"network_unknown", "upstream_error", "rate_limited"} else "failed"
                await asyncio.to_thread(self.repo.update_kosell_fulfillment, ctx.user_id, connection_id, deal_id,
                                        state, error_code=error.code)
                if self.notify:
                    try:
                        await self.notify(ctx.telegram_id, f"KOSell: автовыдача сделки {deal_id} не завершена ({error.code}). Проверьте операцию поставщика.")
                    except Exception:
                        pass
                return {"status": state, "error_code": error.code}
            rental_uid = str(rent_result.get("rental_uid") or rent_result.get("uid") or "")
            if not rental_uid:
                await asyncio.to_thread(self.repo.update_kosell_fulfillment, ctx.user_id, connection_id, deal_id,
                                        "unknown", error_code="rental_uid_missing")
                return {"status": "unknown", "reason": "provider_response_missing_rental_uid"}
            await asyncio.to_thread(self.repo.update_kosell_fulfillment, ctx.user_id, connection_id, deal_id,
                                    "rented", rental_uid=rental_uid)
            blocked = await self._kosell_deal_block(ctx, playerok_client, row, revision, receipt=rental_uid, bound_background=True)
            if blocked:
                return blocked
        delivery_data = {}
        ready = False
        for attempt in range(5):
            try:
                delivery_data = await provider.delivery(rental_uid)
            except PluginError as error:
                await asyncio.to_thread(self.repo.update_kosell_fulfillment, ctx.user_id, connection_id, deal_id,
                                        "waiting", rental_uid=rental_uid, error_code=error.code)
                return {"status": "waiting", "error_code": error.code}
            status = str(delivery_data.get("status") or delivery_data.get("state") or "").casefold()
            ready = delivery_data.get("ready") is True or status in {"ready", "prepared", "completed", "success"}
            if ready:
                break
            await asyncio.sleep(2)
        if not ready:
            await asyncio.to_thread(self.repo.update_kosell_fulfillment, ctx.user_id, connection_id, deal_id,
                                    "waiting", rental_uid=rental_uid)
            return {"status": "waiting", "rental_uid": rental_uid}
        try:
            credential_data = await provider.credentials(rental_uid)
        except PluginError as error:
            await asyncio.to_thread(self.repo.update_kosell_fulfillment, ctx.user_id, connection_id, deal_id,
                                    "waiting", rental_uid=rental_uid, error_code=error.code)
            return {"status": "waiting", "error_code": error.code}
        if credential_data.get("rental_uid", rental_uid) != rental_uid:
            await asyncio.to_thread(self.repo.update_kosell_fulfillment, ctx.user_id, connection_id, deal_id,
                                    "unknown", error_code="rental_uid_mismatch")
            return {"status": "unknown", "reason": "rental_uid_mismatch", "rental_uid": rental_uid}
        source = credential_data.get("credentials") or credential_data.get("account") or credential_data
        if not isinstance(source, dict):
            source = {}
        login = next((str(source.get(key) or "") for key in ("login", "username", "email", "steam_login") if source.get(key)), "")
        password = next((str(source.get(key) or "") for key in ("password", "pass", "steam_password") if source.get(key)), "")
        if not login or not password or len(login) > 500 or len(password) > 500:
            await asyncio.to_thread(self.repo.update_kosell_fulfillment, ctx.user_id, connection_id, deal_id,
                                    "unknown", rental_uid=rental_uid, error_code="credentials_shape_unknown")
            if self.notify:
                try:
                    await self.notify(ctx.telegram_id, f"KOSell: аренда {rental_uid} готова, но формат данных доступа не распознан. Выдайте доступ вручную через Plugin Manager.")
                except Exception:
                    pass
            return {"status": "unknown", "reason": "credentials_shape_unknown", "rental_uid": rental_uid}
        message = (f"🎮 Аренда подготовлена\nСрок: {int(row['duration_hours'])} ч.\n"
                   f"Логин: {login}\nПароль: {password}\n\n"
                   "Для кода Steam Guard обратитесь к продавцу. Не меняйте пароль без согласования срока аренды.")
        saved = await asyncio.to_thread(self.repo.get_kosell_fulfillment, ctx.user_id, connection_id, deal_id)
        if not saved or saved.get("rental_uid") != rental_uid:
            return {"status": "unknown", "reason": "receipt_changed"}
        claimed = await asyncio.to_thread(self.repo.claim_kosell_fulfillment_send,
                                           ctx.user_id, connection_id, deal_id, rental_uid)
        if not claimed:
            current = await asyncio.to_thread(self.repo.get_kosell_fulfillment, ctx.user_id, connection_id, deal_id)
            return {"status": "duplicate" if current and current.get("status") == "sent" else "unknown",
                    "reason": "delivery_send_already_claimed", "rental_uid": rental_uid}
        blocked = await self._kosell_deal_block(ctx, playerok_client, row, revision, receipt=rental_uid, sending=True, bound_background=True)
        if blocked:
            return blocked
        try:
            await playerok_client.send_message(row["chat_id"], message)
        except Exception as error:  # noqa: BLE001 — send outcome may be unknown; never auto-send credentials twice
            await asyncio.to_thread(self.repo.update_kosell_fulfillment, ctx.user_id, connection_id, deal_id,
                                    "unknown", rental_uid=rental_uid, error_code=type(error).__name__)
            if self.notify:
                try:
                    await self.notify(ctx.telegram_id, f"KOSell: аренда {rental_uid} подготовлена, отправка покупателю имеет неизвестный исход. Проверьте чат Playerok перед повтором.")
                except Exception:
                    pass
            return {"status": "unknown", "reason": "playerok_message_outcome_unknown", "rental_uid": rental_uid}
        await asyncio.to_thread(self.repo.update_kosell_fulfillment, ctx.user_id, connection_id, deal_id,
                                "sent", rental_uid=rental_uid)
        if self.notify:
            try:
                await self.notify(ctx.telegram_id, f"KOSell: аренда по сделке {deal_id} автоматически выдана покупателю.")
            except Exception:
                pass
        return {"status": "sent", "rental_uid": rental_uid, "deal_id": deal_id}

    async def _kosell_one_shot(self, ctx: UserContext, rental_uid: str, action_name: str,
                               operation_key: str, method_name: str) -> dict:
        action = f"{action_name}:{rental_uid}"
        previous = await asyncio.to_thread(self.repo.get_latest_plugin_operation, ctx.user_id, "kosell_rentals", action)
        if previous and previous.get("operation_key") != operation_key and previous.get("status") in {"started", "unknown", "succeeded"}:
            previous_result = json.loads(previous.get("result_json") or "{}")
            completed = str(previous_result.get("provider_status") or previous_result.get("status") or "").casefold() in {"done", "completed", "success", "finished"}
            if not completed:
                raise PluginError("operation_already_started", "Эта операция уже запускалась для аренды. Сначала проверьте её статус у KOSell.")
        row, created = await asyncio.to_thread(self.repo.begin_plugin_operation, ctx.user_id,
                                                "kosell_rentals", operation_key, action)
        if not created:
            if row["status"] == "succeeded":
                return json.loads(row["result_json"] or "{}") | {"reused": True}
            if row["status"] in {"started", "unknown"}:
                raise PluginError("unknown_operation", "Операция уже запускалась; проверьте её статус в KOSell перед повтором.")
            raise PluginError("previous_failed", "Эта попытка завершилась ошибкой. Для новой операции используйте новый UUID.")
        try:
            result = await getattr(self._kosell(ctx), method_name)(rental_uid)
        except PluginError as exc:
            state = "unknown" if exc.code in {"network_unknown", "upstream_error"} else "failed"
            await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                                    state, {"error_code": exc.code, "retry_after": exc.retry_after or 0})
            raise
        safe = {key: result[key] for key in ("status", "state", "progress", "retry_after", "available") if key in result}
        await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                                "succeeded", safe)
        return result

    async def kosell_rotate_password(self, ctx: UserContext, rental_uid: str, operation_key: str) -> dict:
        return await self._kosell_one_shot(ctx, rental_uid, "rotate_password", operation_key, "rotate_password")

    async def kosell_rotate_password_status(self, ctx: UserContext, rental_uid: str) -> dict:
        data = await self._kosell(ctx).rotate_password_status(rental_uid)
        action = f"rotate_password:{rental_uid}"
        previous = await asyncio.to_thread(self.repo.get_latest_plugin_operation, ctx.user_id, "kosell_rentals", action)
        if previous and previous["status"] == "succeeded":
            safe = {key: data[key] for key in ("status", "state", "progress", "retry_after", "available") if key in data}
            safe["provider_status"] = str(data.get("status") or data.get("state") or "")
            await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", previous["operation_key"], "succeeded", safe)
        return data

    async def kosell_full_logout(self, ctx: UserContext, rental_uid: str, operation_key: str) -> dict:
        return await self._kosell_one_shot(ctx, rental_uid, "full_logout", operation_key, "full_logout")

    async def kosell_full_logout_status(self, ctx: UserContext, rental_uid: str) -> dict:
        data = await self._kosell(ctx).full_logout_status(rental_uid)
        action = f"full_logout:{rental_uid}"
        previous = await asyncio.to_thread(self.repo.get_latest_plugin_operation, ctx.user_id, "kosell_rentals", action)
        if previous and previous["status"] == "succeeded":
            safe = {key: data[key] for key in ("status", "state", "progress", "retry_after", "available") if key in data}
            safe["provider_status"] = str(data.get("status") or data.get("state") or "")
            await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", previous["operation_key"], "succeeded", safe)
        return data

    async def kosell_rockstar_code(self, ctx: UserContext, rental_uid: str, operation_key: str) -> dict:
        action = f"rockstar_code:{rental_uid}"
        previous = await asyncio.to_thread(self.repo.get_latest_plugin_operation, ctx.user_id, "kosell_rentals", action)
        if previous:
            if previous["status"] in {"started", "unknown"}:
                raise PluginError("code_outcome_unknown", "Исход прошлого запроса кода неизвестен. Не отправляйте новый запрос до проверки аренды.")
            result = json.loads(previous.get("result_json") or "{}")
            wait = max(5, int(result.get("retry_after", 0) or 0))
            try:
                last = datetime.fromisoformat(str(previous["created_at"]).replace("Z", "+00:00"))
                elapsed = max(0, int((self.repo.clock() - last).total_seconds()))
            except Exception:
                elapsed = 0
            if elapsed < wait:
                raise PluginError("code_cooldown", "KOSell ограничивает частоту Rockstar code.", retry_after=wait - elapsed)
        row, created = await asyncio.to_thread(self.repo.begin_plugin_operation, ctx.user_id,
                                                "kosell_rentals", operation_key, action)
        if not created:
            raise PluginError("code_already_requested", "Этот UUID уже использован для запроса кода.")
        try:
            data = await self._kosell(ctx).rockstar_code(rental_uid)
        except PluginError as exc:
            await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                                    "unknown" if exc.code in {"network_unknown", "upstream_error"} else "failed",
                                    {"error_code": exc.code, "retry_after": exc.retry_after or 5})
            raise
        safe = {key: data[key] for key in ("status", "retry_after", "received_at") if key in data}
        await asyncio.to_thread(self.repo.finish_plugin_operation, ctx.user_id, "kosell_rentals", operation_key,
                                "succeeded", safe)
        return data

    async def kosell_guard_code(self, ctx: UserContext, rental_uid: str, operation_key: str) -> dict:
        action = f"guard:{rental_uid}"
        previous = await asyncio.to_thread(self.repo.get_latest_plugin_operation, ctx.user_id, "kosell_rentals", action)
        if previous:
            if previous["status"] in {"started", "unknown"}:
                raise PluginError("guard_outcome_unknown", "Исход прошлого Steam Guard запроса неизвестен. Сверьте аренду перед новым запросом.")
            result = json.loads(previous.get("result_json") or "{}")
            wait = max(5, int(result.get("retry_after", 0) or 0))
            try:
                last = datetime.fromisoformat(str(previous["created_at"]).replace("Z", "+00:00"))
                elapsed = max(0, int((self.repo.clock() - last).total_seconds()))
            except Exception:
                elapsed = 0
            if elapsed < wait:
                raise PluginError("code_cooldown", "KOSell ограничивает частоту Steam Guard запросов.", retry_after=wait - elapsed)
        row, created = await asyncio.to_thread(self.repo.begin_plugin_operation, ctx.user_id, "kosell_rentals", operation_key, action)
        if not created:
            raise PluginError("guard_already_requested", "Этот UUID уже использован для Steam Guard запроса.")
        try:
            data = await self._kosell(ctx).guard_code(rental_uid)
        except PluginError as exc:
            self.repo.finish_plugin_operation(ctx.user_id, "kosell_rentals", operation_key,
                                             "unknown" if exc.code in {"network_unknown", "upstream_error", "rate_limited"} else "failed",
                                             {"error_code": exc.code, "status": exc.status, "retry_after": exc.retry_after or 5})
            raise
        self.repo.finish_plugin_operation(ctx.user_id, "kosell_rentals", operation_key, "succeeded",
                                          {"status": data.get("status", "requested"), "retry_after": data.get("retry_after", 5)})
        # Code is ephemeral and intentionally never written to operation logs/database.
        return data
