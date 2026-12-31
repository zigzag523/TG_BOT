"""Authenticated catalog reads for the comparison screen. No order operations."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time
import uuid
from urllib.parse import urlencode
from datetime import datetime, timezone
from decimal import Decimal

import httpx

from core.secret_store import SecretStoreError
from plugins.registry import COMPARISON_PROVIDERS

PROVIDERS = {spec.key: spec.title for spec in COMPARISON_PROVIDERS}
MAX_QUOTES = 10


def scoped_key(scope, provider):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise ValueError("Неизвестный поставщик.")
    return f"{provider}_{scope.connection_id or 0}"


def _cache_key(key, connection):
    revision = (key + ":" + connection["secret_ref"]).encode()
    return "partner_" + hashlib.sha256(revision).hexdigest()[:32]


def snapshot(scope, key):
    connection = scope.get_plugin_connection(key)
    if not connection or connection["status"] != "active":
        return None, {}
    cache = scope.get_provider_catalog_cache(_cache_key(key, connection)) or {}
    return connection, cache


async def _read(client, url, body=None):
    response = await client.request("POST" if body is not None else "GET", url, json=body)
    response.raise_for_status()
    data = response.json(parse_float=Decimal)
    if not isinstance(data, dict) or data.get("error") or data.get("success") is False:
        raise ValueError("catalog_error")
    return data


def _row(source, game, title, price, currency, stock, region, platform, delivery, **extra):
    def label(value):
        return value.strip()[:180] if isinstance(value, str) else ""

    return dict(source_id=str(source)[:120], game=label(game), title=label(title),
                price=str(price) if len(str(price)) <= 40 else "", currency=label(currency),
                stock=stock if isinstance(stock, bool) else None,
                region=label(region), platform=label(platform).lower(),
                delivery=delivery, **extra)


async def _ogpixelpay(client, game):
    data = await _read(client, f"https://ogpixelpay.com/api/v1/wholesale/catalog?q={game}&limit=1000")
    # Automatic fulfilment alone does not distinguish a code from a top-up.
    return [_row(f"{item['slug']}:{item['pkgId']}", item["name"], item["title"],
                 item["priceRub"], "RUB", item.get("inStock"), item.get("region"),
                 item.get("platform"), None, preview=data.get("mode") != "live" or data.get("sandbox") is True)
            for item in data["items"] if item.get("pkgId") and item.get("slug")]


async def _shop2topup(client, game):
    from modules.provider_comparison import normalize_game

    base = "https://shop2topup.com/api/endpoints/v1/catalog"
    products = (await _read(client, base + "/subcategories"))["data"]
    rows = []
    for item in products:
        if normalize_game(item.get("category_name")) != game:
            continue
        identifier = item["item_id"]
        if type(identifier) is not int or identifier <= 0:
            continue
        quote = (await _read(client, f"{base}/subcategory/{identifier}/price"))["data"]
        if quote.get("item_id") != identifier or quote.get("item_name") != item["name"]:
            raise ValueError("quote_mismatch")
        delivery = {"topup": "direct_topup", "voucher": "redeem_code"}.get(item.get("product_type"))
        rows.append(_row(identifier, item["category_name"], item["name"], quote["unit_price"],
                         quote.get("currency"), quote.get("in_stock"), item.get("region"),
                         item.get("platform"), delivery, observed=quote.get("timestamp"),
                         preview=quote.get("currency") != "USD" or bool(item.get("conditions"))))
        if len(rows) >= MAX_QUOTES:
            break
    return rows


async def _gamesdrop(client, game):
    base = "https://partner.gamesdrop.io/api/v1/offers"
    data = await _read(client, base + "/sync", {"search": game, "page": 1, "limit": MAX_QUOTES})
    rows = []
    for item in data["rows"][:MAX_QUOTES]:
        identifier = item["offerGroupId"]
        if type(identifier) is not int or identifier <= 0 or identifier == 999:
            continue
        quote = await _read(client, base + "/find-one", {"offerId": identifier, "quantity": 1})
        if (quote.get("offerGroupId") != identifier or quote.get("offerId", identifier) != identifier
                or quote.get("quantity", 1) != 1 or quote.get("currency") != item.get("currency")):
            raise ValueError("quote_mismatch")
        delivery = None
        if quote.get("isReturnDataForCustomer") is True and quote.get("isRequiredGameUserId") is False:
            delivery = "redeem_code"
        elif quote.get("isReturnDataForCustomer") is False and quote.get("isRequiredGameUserId") is True:
            delivery = "direct_topup"
        region = quote.get("regionCode")
        consistent = all(quote.get(field) == item.get(field) for field in
                         ("regionCode", "platformCode", "productName", "isRequiredGameUserId"))
        restricted = any(row.get("excludedCountryCodes") or row.get("countryCompatibility") not in (None, "allowed")
                         or row.get("regionalLimitations") not in (None, "", "REGION FREE")
                         for row in (item, quote))
        rows.append(_row(identifier, item["productName"], item["offerGroupName"], quote["price"],
                         quote.get("currency"), quote.get("canFulfillQuantity"),
                         "GLOBAL" if region == "GLB" else region, quote.get("platformCode"), delivery,
                         observed=quote.get("quoteCheckedAt"), expires=quote.get("quoteExpiresAt"),
                         preview=not consistent or restricted or item.get("inStock") is not True
                         or quote.get("isPriceFresh") is not True or not quote.get("quoteExpiresAt")
                         or quote.get("isSettlementCompatible") is not True))
    return rows


def _identifier(value):
    if type(value) not in (str, int) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,56}", str(value)):
        raise ValueError("invalid_catalog_id")
    return str(value)


async def _bulkepin(client, game):
    """GET /offers supplies account USD prices. No recipient validation or quote."""
    from modules.provider_comparison import normalize_game

    base = "https://bulkepin.com/api/public/v1"
    query = urlencode({"kind": "topups", "search": game, "limit": MAX_QUOTES})
    products = await _read(client, f"{base}/products?{query}")
    if products.get("ok") is not True or products.get("kind") != "topups":
        raise ValueError("invalid_products")
    rows = []
    for item in products["items"][:MAX_QUOTES]:
        # Fields vary by kind. Never use the search term as proof of identity.
        name = item.get("name") or item.get("title")
        if normalize_game(name) != game or not item.get("category_id"):
            continue
        category = _identifier(item["category_id"])
        response = await _read(client, f"{base}/offers?kind=topups&id={category}")
        if response.get("ok") is not True or response.get("kind") != "topups":
            raise ValueError("invalid_offers")
        for offer in response["offers"]:
            if str(offer.get("category_id", category)) != category:
                raise ValueError("category_mismatch")
            if not offer.get("offer_id") or offer.get("price_usd") is None:
                continue
            source = category + ":" + _identifier(offer["offer_id"])
            # Dynamic offer metadata does not guarantee stock or a specific platform.
            rows.append(_row(source, name, offer.get("name") or offer.get("title"), offer["price_usd"],
                             "USD", None, offer.get("region"), offer.get("platform"), "direct_topup",
                             basis="offers", preview=True))
            if len(rows) >= MAX_QUOTES:
                return rows
    return rows


async def _gtd(client, game):
    """Use variant prices for services requiring player data. Never fabricate fields."""
    from modules.provider_comparison import normalize_game

    async def read(path, body):
        response = await _read(client, "https://api.gametopupdistribution.com/api/v1/" + path, body)
        if response.get("success") is not True:
            raise ValueError("invalid_gtd_response")
        return response["data"]

    products = await read("catalogue", {"type": "services", "q": game, "page": 1, "per_page": MAX_QUOTES})
    rows = []
    for item in products["products"][:MAX_QUOTES]:
        if item.get("type") != "services" or normalize_game(item.get("title")) != game:
            continue
        product_id = _identifier(item["id"])
        product = await read("product", {"product": product_id})
        if (product.get("id") != product_id or product.get("type") != "services"
                or product.get("title") != item["title"]):
            raise ValueError("product_mismatch")
        for variant in product["variants"]:
            if variant.get("price") is None or variant.get("currency") != "USDT":
                continue
            variant_id = _identifier(variant["id"])
            amount, expiry, basis = variant["price"], None, "variant"
            fields = variant.get("fields")
            available = variant.get("available")
            if fields == [] and available is True and item.get("available") is True:
                quote = await read("quote", {"product": product_id, "variant": variant_id,
                                             "fields": {}, "client_ref": uuid.uuid4().hex})
                if (quote.get("product") != product["title"] or quote.get("variant") != variant["title"]
                        or quote.get("currency") != "USDT" or not quote.get("expires_at")):
                    raise ValueError("quote_mismatch")
                amount, expiry, basis = quote["total"], quote["expires_at"], "quote"
            delivery = "direct_topup" if isinstance(fields, list) and any(
                field.get("key") == "player_id" and field.get("required") is True for field in fields
            ) else None
            rows.append(_row(product_id + ":" + variant_id, product["title"], variant["title"], amount,
                             "USDT", available, variant.get("region"), None, delivery,
                             basis=basis, expires=expiry, preview=True))
            if len(rows) >= MAX_QUOTES:
                return rows
    return rows


class _SteamAuth(httpx.Auth):
    """Sign the exact serialized request target, including the ordered query."""
    def __init__(self, key, secret):
        self.key = key
        self.secret = secret.encode()

    def auth_flow(self, request):
        stamp, nonce = str(int(time.time())), str(uuid.uuid4())
        message = "\n".join((request.method, request.url.raw_path.decode("ascii"), stamp, nonce,
                             hashlib.sha256(request.content).hexdigest()))
        request.headers.update({
            "X-Reseller-Key": self.key, "X-Reseller-Timestamp": stamp, "X-Reseller-Nonce": nonce,
            "X-Reseller-Signature": hmac.new(self.secret, message.encode(), hashlib.sha256).hexdigest(),
        })
        yield request


async def _steamru(client, game):
    from modules.provider_comparison import normalize_game

    base = "https://api.steam.ru/api/reseller/v1/catalog/services"
    query = urlencode({"search": game, "per_page": MAX_QUOTES})
    response = await _read(client, f"{base}?{query}")
    if response.get("ok") is not True:
        raise ValueError("invalid_services")
    rows = []
    for service in response["data"]["services"][:MAX_QUOTES]:
        if normalize_game(service.get("name")) != game:
            continue
        slug = _identifier(service["id"])
        if not re.fullmatch(r"[A-Za-z0-9_-]+", slug):
            raise ValueError("invalid_service")
        result = await _read(client, f"{base}/{slug}/products")
        data = result["data"]
        if (result.get("ok") is not True or data.get("service") != slug
                or data.get("service_name") != service["name"] or data.get("type") != service["type"]):
            raise ValueError("service_mismatch")
        delivery = {"topup": "direct_topup", "code": "redeem_code"}.get(data["type"])
        for product in data["products"]:
            if product.get("min_count") != 1 or product.get("max_count") != 1:
                continue
            source = slug + ":" + _identifier(product["product_id"])
            rows.append(_row(source, service["name"], product["name"], product["price_usd"],
                             "USD", None, None, None, delivery, basis="fixed", preview=True))
            if len(rows) >= MAX_QUOTES:
                return rows
    return rows


_READERS = {"ogpixelpay": _ogpixelpay, "shop2topup": _shop2topup, "gamesdrop": _gamesdrop,
            "bulkepin": _bulkepin, "gtd": _gtd, "steamru": _steamru}


async def manage_catalog(ctx, secrets, provider, game, action, token="", api_secret=""):
    from modules.provider_comparison import SUPPORTED_GAMES

    scope = ctx.scope
    key = scoped_key(scope, provider)
    if game not in SUPPORTED_GAMES or action not in ("connect", "refresh", "disconnect"):
        raise ValueError("Недопустимая операция с каталогом.")
    if action != "refresh":
        if action == "connect":
            parts = [token, api_secret] if provider == "steamru" else [token]
            if any(not isinstance(part, str) or not 8 <= len(part) <= 512
                   or not part.isascii() or not part.isprintable() or " " in part for part in parts):
                raise ValueError("Проверьте формат ключа.")
            previous = scope.get_plugin_connection(key)
            ref = secrets.put(ctx.user_id, json.dumps(parts) if provider == "steamru" else token)
            try:
                scope.save_plugin_connection(key, ref)
            except Exception:
                secrets.delete(ref, ctx.user_id)
                raise
        else:
            previous = scope.delete_plugin_connection(key)
        if previous:
            try:
                secrets.delete(previous["secret_ref"], ctx.user_id)
            except SecretStoreError:
                pass
        return {"connected": action == "connect"}

    connection, cache = snapshot(scope, key)
    if not connection:
        raise ValueError("Сначала подключите поставщика.")
    if cache.get("last_attempt_at"):
        age = datetime.now(timezone.utc) - datetime.fromisoformat(cache["last_attempt_at"])
        if age.total_seconds() < 60:
            raise ValueError("Обновление доступно раз в минуту.")
    revision = connection["secret_ref"]
    cache_key = _cache_key(key, connection)
    # Record the attempt before yielding to other requests, including on upstream errors.
    scope.mark_provider_catalog_sync_error(cache_key, "refresh_pending")
    try:
        token = secrets.get(revision, ctx.user_id)
        if provider == "steamru":
            parts = json.loads(token)
            options = {"auth": _SteamAuth(*parts)}
        else:
            parts = [token]
            options = {"headers": {"Authorization": token if provider == "gamesdrop" else f"Bearer {token}"}}
        async with asyncio.timeout(23), httpx.AsyncClient(
                **options, timeout=7, follow_redirects=False, trust_env=False) as client:
            rows = await _READERS[provider](client, game)
        encoded = json.dumps(rows, ensure_ascii=False)
        if any(json.dumps(part, ensure_ascii=False)[1:-1] in encoded for part in parts):
            raise ValueError("unexpected_response")
    except (SecretStoreError, httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
        scope.mark_provider_catalog_sync_error(cache_key, "catalog_unavailable")
        raise ValueError("Каталог недоступен. Проверьте права ключа и лимиты API.") from None
    if scope.get_plugin_connection(key) != connection:
        raise ValueError("Подключение изменилось.")
    scope.save_provider_catalog_cache(cache_key, {"game": game, "rows": rows})
    return {"count": len(rows)}
