"""Authenticated catalog reads for the comparison screen. No order operations."""
from __future__ import annotations

import asyncio
import hashlib
import json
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


_READERS = {"ogpixelpay": _ogpixelpay, "shop2topup": _shop2topup, "gamesdrop": _gamesdrop}


async def manage_catalog(ctx, secrets, provider, game, action, token=""):
    from modules.provider_comparison import SUPPORTED_GAMES

    scope = ctx.scope
    key = scoped_key(scope, provider)
    if game not in SUPPORTED_GAMES or action not in ("connect", "refresh", "disconnect"):
        raise ValueError("Недопустимая операция с каталогом.")
    if action != "refresh":
        if action == "connect":
            if (not isinstance(token, str) or not 8 <= len(token) <= 512
                    or not token.isascii() or not token.isprintable() or " " in token):
                raise ValueError("Проверьте формат ключа.")
            previous = scope.get_plugin_connection(key)
            ref = secrets.put(ctx.user_id, token)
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
        auth = token if provider == "gamesdrop" else f"Bearer {token}"
        async with asyncio.timeout(23), httpx.AsyncClient(
                headers={"Authorization": auth}, timeout=7, follow_redirects=False, trust_env=False) as client:
            rows = await _READERS[provider](client, game)
        if token in json.dumps(rows, ensure_ascii=False):
            raise ValueError("unexpected_response")
    except (SecretStoreError, httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
        scope.mark_provider_catalog_sync_error(cache_key, "catalog_unavailable")
        raise ValueError("Каталог недоступен. Проверьте права ключа и лимиты API.") from None
    if scope.get_plugin_connection(key) != connection:
        raise ValueError("Подключение изменилось.")
    scope.save_provider_catalog_cache(cache_key, {"game": game, "rows": rows})
    return {"count": len(rows)}
