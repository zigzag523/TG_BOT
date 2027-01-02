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
from core.partner_identity import partner_cache_key
from core.provider_owner import supplier_owner_guard
from plugins.registry import COMPARISON_PROVIDERS

PROVIDERS = {spec.key: spec.title for spec in COMPARISON_PROVIDERS}
MAX_QUOTES = 10


# Only fixed, non-secret diagnostic messages cross the Mini App boundary.
_ERROR_MESSAGES = {
    "provider_auth": "Каталог недоступен. Поставщик отклонил API-ключ.",
    "provider_forbidden": "Каталог недоступен. Проверьте права доступа и ограничения аккаунта поставщика.",
    "topix_forbidden": "Каталог недоступен. Topix отклонил доступ: проверьте Allowed origins, IP сервера и состояние аккаунта.",
    "provider_rate_limited": "Каталог недоступен. Поставщик ограничил частоту запросов. Повторите позже.",
    "provider_not_found": "Каталог недоступен. Игра или каталог не найдены у поставщика.",
    "provider_rejected": "Каталог недоступен. Поставщик отклонил параметры запроса.",
    "provider_unavailable": "Каталог недоступен. Сервис поставщика временно не отвечает.",
    "provider_timeout": "Каталог недоступен. Истекло время ожидания ответа поставщика.",
    "provider_network": "Каталог недоступен. Ошибка сетевого соединения с поставщиком.",
    "provider_schema": "Каталог недоступен. Ответ поставщика не соответствует ожидаемому формату.",
    "provider_secret_unavailable": "Каталог недоступен. Сохранённый ключ не удалось прочитать; не удаляйте подключение.",
}


class PartnerCatalogError(ValueError):
    def __init__(self, code):
        self.code = code
        self.status = 429 if code == "provider_rate_limited" else 502
        super().__init__(_ERROR_MESSAGES[code])


def _catalog_error(provider, error):
    from modules.topix_rate import TopixRateLimited
    if isinstance(error, TopixRateLimited):
        return PartnerCatalogError("provider_rate_limited")
    if isinstance(error, SecretStoreError):
        return PartnerCatalogError("provider_secret_unavailable")
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        code = {400: "provider_rejected", 401: "provider_auth", 403: "topix_forbidden" if provider == "topix"
                else "provider_forbidden", 404: "provider_not_found", 429: "provider_rate_limited"}.get(
                    status, "provider_unavailable" if status >= 500 else "provider_rejected")
        return PartnerCatalogError(code)
    if isinstance(error, (httpx.TimeoutException, TimeoutError)):
        return PartnerCatalogError("provider_timeout")
    if isinstance(error, httpx.RequestError):
        return PartnerCatalogError("provider_network")
    return PartnerCatalogError("provider_schema")


def scoped_key(scope, provider):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise ValueError("Неизвестный поставщик.")
    return f"{provider}_{scope.connection_id or 0}"


def _cache_key(key, connection, game=None):
    return partner_cache_key(key, connection["secret_ref"], game)


def snapshot(scope, key, game=None):
    connection = scope.get_plugin_connection(key)
    if not connection or connection["status"] != "active":
        return None, {}
    latest = scope.get_provider_catalog_cache(_cache_key(key, connection)) or {}
    selected = latest if game is None else scope.get_provider_catalog_cache(_cache_key(key, connection, game))
    if selected is None:
        # Legacy single-game snapshots preserve their original timestamp.
        selected = latest if latest.get("payload", {}).get("game") == game else {}
    if scope.get_plugin_connection(key) != connection:
        raise ValueError("Подключение поставщика изменилось. Обновите каталог.")
    return connection, selected


def partner_management(ctx):
    """Read the latest snapshot for the current shop and credential revision."""
    from modules.platform_vouchers import BRANDS
    from modules.provider_comparison import MOBILE_GAMES, SUPPORTED_GAMES

    rows = []
    for provider, title in PROVIDERS.items():
        if provider == "reloadly" and ctx.team_role is not None:
            continue  # Voucher operations require the shop owner.
        connection, cache = snapshot(ctx.scope, scoped_key(ctx.scope, provider))
        payload = cache.get("payload", {})
        games = BRANDS if provider == "reloadly" else MOBILE_GAMES
        game = payload.get("game")
        if game not in SUPPORTED_GAMES:
            game = None
        items = payload.get("rows")
        error = cache.get("last_error_code")
        rows.append({
            "key": provider, "title": title, "connected": bool(connection),
            "status": "active" if connection else "disconnected",
            "action_game": game if game in games else next(iter(games)),
            "snapshot_game": game,
            "snapshot_count": len(items) if isinstance(items, list) else 0,
            "loaded": bool(cache.get("last_success_at")),
            "last_success_at": cache.get("last_success_at"),
            "last_attempt_at": cache.get("last_attempt_at"),
            "sync_status": cache.get("sync_status", "never"),
            "last_error_code": error if error in _ERROR_MESSAGES or error == "refresh_cancelled" else None,
        })
    return {"shop": str(ctx.scope.connection_id or 0), "rows": rows}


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


def _shop2topup_payload(response, legacy_field, expected_type):
    # The official localized v1 references document both envelope names.
    # If both are present they must agree; never guess between conflicting data.
    fields = [response[name] for name in ("data", legacy_field) if name in response]
    if (response.get("success") is not True or not fields
            or any(not isinstance(value, expected_type) for value in fields)
            or any(value != fields[0] for value in fields[1:])):
        raise ValueError("invalid_shop2topup_payload")
    return fields[0]


_SHOP_CATALOG = "https://shop2topup.com/api/endpoints/v1/catalog"
_SHOP_REQUIREMENT_LIMIT = 4


async def _shop_metadata(client, path, key):
    # Two short optional phases leave room for the list and parallel price reads.
    try:
        async with asyncio.timeout(3):
            response = await _read(client, _SHOP_CATALOG + path)
            return _shop2topup_payload(response, key, list)
    except (httpx.HTTPError, TimeoutError, ValueError):
        return None


def _shop_fields(fields, category_id):
    if fields is None or len(fields) > 20:
        return None
    names = []
    for field in fields:
        if not isinstance(field, dict):
            return None
        name = field.get("field_name")
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
                or name in names or field.get("data_type") not in ("text", "number", "single_select", "multi_select")
                or type(field.get("category_id", category_id)) is not int
                or field.get("category_id", category_id) != category_id):
            return None
        names.append(name)
    return names


async def _shop_enrich(client, rows):
    ids = {row["category_id"] for row in rows if row["category_id"] is not None}
    if not ids:
        return False
    categories = await _shop_metadata(client, "/categories", "categories")
    if categories is None:
        categories = []
    by_id = {}
    for category in categories:
        if not isinstance(category, dict):
            continue
        key = category.get("id")
        if type(key) is int and key in ids:
            # Ambiguous category IDs cannot establish a regional restriction.
            by_id[key] = category if key not in by_id else None
    selected = {}
    complete = True
    for row in rows:
        key = row["category_id"]
        category = by_id.get(key)
        if not category or category.get("name") != row["game"] or "region_note" not in category:
            complete = False
            row["category_id"] = None
            continue
        note = category["region_note"]
        if note is not None and (not isinstance(note, str) or len(note) > 2000):
            complete = False
            continue
        row["region_note"] = (note or "").strip() or None
        if len(selected) < _SHOP_REQUIREMENT_LIMIT or key in selected:
            selected.setdefault(key, []).append(row)
    replies = await asyncio.gather(*(
        _shop_metadata(client, f"/category/{key}/requirements", "requirements") for key in selected))
    for (key, entries), reply in zip(selected.items(), replies):
        names = _shop_fields(reply, key)
        if names is None:
            complete = False
        for row in entries:
            row["required_fields"] = names
    return complete


async def _shop2topup(client, game, prior_rows=()):
    from modules.provider_comparison import normalize_game

    has_snapshot = bool(prior_rows)
    base = _SHOP_CATALOG
    products = _shop2topup_payload(await _read(client, base + "/subcategories"), "subcategories", list)
    requested = {}
    inconsistent = False
    for item in products:
        if (not isinstance(item, dict) or not isinstance(item.get("category_name"), str)
                or not item["category_name"].strip()):
            inconsistent = True
            continue
        identifier = item.get("item_id")
        name = item.get("name")
        if (type(identifier) is not int or identifier <= 0
                or not isinstance(name, str) or not name.strip()
                or ("id" in item and (type(item["id"]) is not int or item["id"] != identifier))):
            inconsistent = True
            continue
        if normalize_game(item["category_name"]) != game:
            continue
        if identifier in requested:
            if requested[identifier] != item:
                requested[identifier] = None
                inconsistent = True
        elif len(requested) < MAX_QUOTES:
            requested[identifier] = item

    async def fetch(identifier):
        response = await _read(client, f"{base}/subcategory/{identifier}/price")
        return _shop2topup_payload(response, "price", dict)

    rows = []
    items = [(key, item) for key, item in requested.items() if item]
    quotes = await asyncio.gather(*(fetch(key) for key, _ in items), return_exceptions=True)
    for (identifier, item), quote in zip(items, quotes):
        if isinstance(quote, (httpx.HTTPError, TimeoutError, ValueError)):
            if has_snapshot or (len(items) == 1 and not isinstance(quote, ValueError)):
                raise quote
            inconsistent = True
            continue
        if isinstance(quote, BaseException):
            raise quote
        name = item["name"]
        category_id = item.get("category_id")
        if type(category_id) is not int or category_id <= 0:
            category_id = None
        price = str(quote.get("unit_price"))
        if (type(quote.get("item_id")) is not int or quote["item_id"] != identifier
                or quote.get("item_name") != name or quote.get("currency") != "USD"
                or ("category_id" in quote and (type(quote["category_id"]) is not int
                                                or quote["category_id"] != category_id))
                or not re.fullmatch(r"[0-9]{1,13}(?:\.[0-9]{1,12})?", price)
                or Decimal(price) <= 0):
            inconsistent = True
            continue
        delivery = {"topup": "direct_topup", "voucher": "redeem_code"}.get(item.get("product_type"))
        rows.append(_row(identifier, item["category_name"], name, price, "USD", quote.get("in_stock"),
                         item.get("region"), item.get("platform"), delivery, observed=quote.get("timestamp"),
                         category_id=category_id, region_note=None, required_fields=None, preview=True))
    if inconsistent and (not rows or has_snapshot):
        raise ValueError("quote_mismatch")
    if not rows:
        # No matching SKU in a valid list. Failed or inconsistent reads raised above.
        return []
    expects_metadata = any(row.get("category_id") is not None for row in (*prior_rows, *rows))
    complete = await _shop_enrich(client, rows)
    if has_snapshot and expects_metadata and not complete:
        # Let manage_catalog mark the existing game snapshot stale without retiming it.
        raise ValueError("incomplete_shop2topup_snapshot")
    return rows


async def _gamesdrop(client, game, country_code="", prior_rows=()):
    from modules.provider_comparison import normalize_game

    base = "https://partner.gamesdrop.io/api/v1/offers"
    country = {"countryCode": country_code} if country_code else {}
    # Sync supports up to 5000 groups, but stay bounded and quote only ten
    # relevant, distinct groups. Search is by product text, not exact game.
    catalogue_limit = 100
    # The provider may convert the actual prepaid debit when balance and quote
    # currencies differ. Settlement compatibility alone does not prove cost.
    # Optional read: preserve useful catalogue prices if balance cannot be read.
    try:
        async with asyncio.timeout(3):
            wallet = await _read(client, base + "/balance")
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError):
        wallet = {}
    currency = wallet.get("currency")
    wallet_currency = currency.get("code") if isinstance(currency, dict) else None
    profile = wallet.get("balanceProfile")
    prepaid = wallet.get("isPostpaid") is False
    verified_wallet = (type(wallet.get("shopId")) is int and wallet["shopId"] > 0
                       and isinstance(wallet_currency, str) and re.fullmatch("[A-Z]{3}", wallet_currency)
                       and profile in ("FIAT", "USDT", "MIXED") and prepaid)
    data = await _read(client, base + "/sync", {"search": game, "page": 1, "limit": catalogue_limit, **country})
    if not isinstance(data.get("rows"), list):
        raise ValueError("invalid_gamesdrop_catalog")
    rows = []
    requested = {}
    inconsistent = False
    for item in data["rows"][:catalogue_limit]:
        if not isinstance(item, dict) or not isinstance(item.get("productName"), str):
            inconsistent = True
            continue
        if normalize_game(item["productName"]) != game:
            continue
        identifier = item.get("offerGroupId")
        if identifier == 999:
            continue
        if (type(identifier) is not int or identifier <= 0
                or not isinstance(item.get("offerGroupName"), str) or not item["offerGroupName"].strip()):
            inconsistent = True
            continue
        if identifier in requested:
            if requested[identifier] != item:
                requested[identifier] = None
                inconsistent = True
        elif len(requested) < MAX_QUOTES:
            requested[identifier] = item
    for identifier, item in requested.items():
        if item is None:
            continue
        quote = await _read(client, base + "/find-one", {"offerId": identifier, "quantity": 1, **country})
        # A group ID alone does not establish the sellable denomination.
        # Never label a different selected offer with the catalogue variant's name.
        if (type(quote.get("offerGroupId")) is not int or quote["offerGroupId"] != identifier
                or type(quote.get("offerId")) is not int or quote["offerId"] != identifier
                or not isinstance(item.get("offerGroupName"), str)
                or not item["offerGroupName"].strip()
                or quote.get("offerName") != item["offerGroupName"]
                or quote.get("productName") != item.get("productName")
                or quote.get("currency") != item.get("currency")):
            inconsistent = True
            continue
        # The documented response describes quantity and prices of a single offer.
        # Missing fields or inconsistent amounts cannot establish an exact price.
        price_fields = [quote.get(field) for field in ("price", "unitPrice", "totalPrice")]
        exact_amount = (type(quote.get("quantity")) is int and quote["quantity"] == 1
                        and all(type(value) in (int, Decimal)
                                and (not isinstance(value, Decimal) or value.is_finite())
                                and value > 0
                                for value in price_fields)
                        and price_fields[0] == price_fields[1] == price_fields[2])
        delivery = None
        if quote.get("isReturnDataForCustomer") is True and quote.get("isRequiredGameUserId") is False:
            delivery = "redeem_code"
        elif quote.get("isReturnDataForCustomer") is False and quote.get("isRequiredGameUserId") is True:
            delivery = "direct_topup"
        region = quote.get("regionCode")
        consistent = all(quote.get(field) == item.get(field) for field in
                         ("regionCode", "platformCode", "productName", "isRequiredGameUserId"))
        # Server-specific top-ups are not interchangeable with server-free ones.
        server_free = all(row.get("isRequiredGameServerId") is False for row in (item, quote))
        # A broad region label alone is not proof of unrestricted activation.
        # Missing exclusions or limitations must not be interpreted as empty.
        restricted = any(row.get("excludedCountryCodes") != []
                         or row.get("regionalLimitations") != "REGION FREE"
                         or row.get("countryCompatibility") not in (None, "allowed")
                         for row in (item, quote))
        compatibility = None
        if country_code:
            checks = (item, quote)
            if any(row.get("countryCompatibility") == "blocked"
                   or (isinstance(row.get("excludedCountryCodes"), list)
                       and country_code in row["excludedCountryCodes"]) for row in checks):
                compatibility = "blocked"
            elif all(row.get("countryCompatibility") == "allowed"
                     and isinstance(row.get("excludedCountryCodes"), list)
                     and all(isinstance(code, str) and re.fullmatch("[A-Z]{2}", code)
                             for code in row["excludedCountryCodes"]) for row in checks):
                compatibility = "allowed"
            else:
                compatibility = "unverified"
        if not verified_wallet:
            cost_status = "wallet_unverified"
        elif quote.get("currency") != wallet_currency:
            cost_status = "wallet_fx"
        elif quote.get("balanceProfile") != profile:
            cost_status = "wallet_profile"
        else:
            cost_status = "same_currency"
        rows.append(_row(identifier, item["productName"], item["offerGroupName"], quote["price"],
                         quote.get("currency"), quote.get("canFulfillQuantity"),
                         "GLOBAL" if region == "GLB" else region, quote.get("platformCode"), delivery,
                         observed=quote.get("quoteCheckedAt"), expires=quote.get("quoteExpiresAt"),
                         activation_country=country_code or None, country_compatibility=compatibility,
                         gamesdrop_cost_status=cost_status,
                         preview=cost_status != "same_currency" or (bool(country_code) and compatibility != "allowed") or not exact_amount or not consistent or not server_free
                         or restricted or item.get("inStock") is not True
                         or quote.get("isPriceFresh") is not True or not quote.get("quoteExpiresAt")
                         or quote.get("isSettlementCompatible") is not True))
    # An actual successful empty response may clear an old cache. Identity
    # conflicts are not evidence of an empty assortment; do not erase or
    # silently retime the previous usable snapshot on a partial refresh.
    if inconsistent and (not rows or prior_rows):
        raise ValueError("gamesdrop_quote_mismatch")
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


def _topix_game_matches(game, code, display):
    from modules.provider_comparison import normalize_game

    # Official public product pages document these exact codes. Other
    # account-enabled labels can be shown as reference prices only.
    known = {
        "PUBG Mobile": {"pubgm"},
        "Mobile Legends": {"mlbb", "mlbb_small_global"},
        "Free Fire": {"freefire_global"},
        "Roblox": {"roblox", "robux_viaid"},
    }
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", code):
        return False
    label = display.casefold()
    if game == "PUBG Mobile" and re.search(r"\b(?:bgmi|pc|steam|desktop|new state)\b", label):
        return False
    if game == "Mobile Legends" and ("adventure" in label or "adventure" in code.casefold()):
        return False
    normalized = normalize_game(display)
    # An explicit different game name overrides a known code, rather than
    # silently associating contradictory metadata with the selected game.
    return normalized == game or (normalized is None and code in known.get(game, set()))


async def _topix(client, game, key, origin, *, before_send=None):
    from modules.topix_rate import admit_topix_read
    base = "https://api.topix.one/"
    client.headers["Origin"] = origin
    async def limited(path, payload):
        await admit_topix_read(key)
        if before_send is not None:
            before_send()
        return await _read(client, base + path, payload)
    data = await limited("topix_games_data", {"api_key": key})
    if str(data.get("code")) != "200" or not isinstance(data.get("info"), dict):
        raise ValueError("invalid_games")
    codes = []
    for code, info in data["info"].items():
        if not isinstance(info, str):
            continue
        display = info.partition("|")[0].strip()
        if display and _topix_game_matches(game, code, display):
            codes.append((code, display))
    # Each game/region gets a share of the bounded reference display instead
    # of the first game code consuming every available result.
    batches = []
    for code, display in codes[:3]:
        prices = await limited("topix_api_denominations",
                             {"api_key": key, "game": code, "currency": "USD"})
        if "code" in prices or "message" in prices:
            raise ValueError("invalid_prices")
        rows = []
        for denom, price in prices.items():
            if not denom.strip() or not isinstance(price, (int, Decimal)) or isinstance(price, bool):
                continue
            if (isinstance(price, Decimal) and not price.is_finite()) or price <= 0:
                continue
            rows.append(_row(f"{code}:{denom}", game, denom, price, "USD", None, None, None,
                             None, basis="topix", preview=True, supplier_type=display[:120]))
            if len(rows) >= MAX_QUOTES:
                break
        batches.append(rows)
    return [batch[i] for i in range(MAX_QUOTES) for batch in batches if i < len(batch)][:MAX_QUOTES]


async def _digiflazz(client, game, username, key):
    # Digiflazz's prescribed signature is sent only to the buyer price-list route.
    signature = hashlib.md5((username + key + "pricelist").encode()).hexdigest()
    data = await _read(client, "https://api.digiflazz.com/v1/price-list",
                       {"cmd": "prepaid", "username": username, "brand": game, "sign": signature})
    if not isinstance(data.get("data"), list):
        raise ValueError("invalid_price_list")
    rows = []
    for item in data["data"]:
        if item.get("brand", "").strip().casefold() != game.casefold() or not item.get("buyer_sku_code"):
            continue
        statuses = (item.get("buyer_product_status"), item.get("seller_product_status"))
        stock = None
        if any(flag is False for flag in statuses):
            stock = False
        elif all(flag is True for flag in statuses):
            if item.get("unlimited_stock") is True:
                stock = True
            elif item.get("unlimited_stock") is False and type(item.get("stock")) is int:
                stock = item["stock"] > 0
        # The prepaid product type describes the supplier's variant, not delivery.
        rows.append(_row(item["buyer_sku_code"], game, item["product_name"], item["price"],
                         "IDR", stock, None, None, None, basis="digiflazz", preview=True,
                         supplier_type=str(item.get("type") or "")[:64]))
        if len(rows) >= MAX_QUOTES:
            break
    return rows


async def _reloadly(client, game, client_id, secret):
    from modules.platform_vouchers import BRANDS, EXCLUDED, GIFT_QUERIES, brand_of
    from modules.provider_comparison import normalize_game

    base = "https://giftcards.reloadly.com"
    auth = await _read(client, "https://auth.reloadly.com/oauth/token", {
        "client_id": client_id, "client_secret": secret, "audience": base, "grant_type": "client_credentials",
    })
    access = auth["access_token"]
    if not isinstance(access, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", access):
        raise ValueError("invalid_access_token")
    products = []
    # At most three documented name queries and ten returned denominations.
    # Alias search does not establish brand identity.
    for query in GIFT_QUERIES.get(game, (game,)):
        response = await client.get(base + "/products", params={
            "productName": query, "includeRange": "false", "includeFixed": "true", "size": MAX_QUOTES, "page": 1,
        }, headers={"Authorization": "Bearer " + access, "Accept": "application/com.reloadly.giftcards-v1+json"})
        response.raise_for_status()
        page = response.json(parse_float=Decimal)
        if isinstance(page, dict):
            page = page["content"]
        if not isinstance(page, list):
            raise ValueError("invalid_products")
        products.extend(page[:MAX_QUOTES])
    rows = []
    seen = set()
    for item in products:
        name = item.get("productName")
        if item.get("denominationType") != "FIXED" or not isinstance(name, str):
            continue
        if game in BRANDS:
            if (brand_of(name) != game or EXCLUDED.search(name.upper().replace("-", " "))
                    or "+" in name):
                continue
        elif normalize_game(name) != game:
            continue
        identifier = _identifier(item["productId"])
        if identifier in seen:
            continue
        seen.add(identifier)
        recipient = item["recipientCurrencyCode"]
        sender = item["senderCurrencyCode"]
        if not all(re.fullmatch("[A-Z]{3}", code) for code in (recipient, sender)):
            continue
        country = (item.get("country") or {}).get("isoName")
        region = "GLOBAL" if item.get("global") is True else country
        if region != "GLOBAL" and not re.fullmatch("[A-Z]{2}", region or ""):
            region = None
        mapping = item.get("fixedRecipientToSenderDenominationsMap")
        if isinstance(mapping, dict):
            mapping = [mapping]
        if not isinstance(mapping, list):
            continue
        for entry in mapping:
            for raw, amount in entry.items():
                # Do not pair separate arrays by index or infer the cost from FX, fees or discounts.
                if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", raw):
                    continue
                face = Decimal(raw)
                if face <= 0 or face not in item.get("fixedRecipientDenominations", []):
                    continue
                title = f"{face.normalize():f} {recipient}"
                rows.append(_row(f"{identifier}:{title}", name, title,
                                 amount, sender, False if item.get("status") != "ACTIVE" else None,
                                 region, None, "gift_card_code", basis="reloadly", preview=True,
                                 face_currency=recipient))
                if len(rows) >= MAX_QUOTES:
                    break
            if len(rows) >= MAX_QUOTES:
                break
        if len(rows) >= MAX_QUOTES:
            break
    if access in json.dumps(rows, ensure_ascii=False):
        raise ValueError("unexpected_response")
    return rows


_PAIRED = {"steamru", "topix", "digiflazz", "reloadly"}


_READERS = {"ogpixelpay": _ogpixelpay, "shop2topup": _shop2topup, "gamesdrop": _gamesdrop,
            "bulkepin": _bulkepin, "gtd": _gtd, "steamru": _steamru,
            "topix": _topix, "digiflazz": _digiflazz, "reloadly": _reloadly}


async def manage_catalog(ctx, secrets, provider, game, action, token="", api_secret="", country_code=None, *, reauthorize=None):
    from modules.platform_vouchers import BRANDS
    from modules.provider_comparison import MOBILE_GAMES

    scope = ctx.scope
    key = scoped_key(scope, provider)
    if action in ("connect", "disconnect"):
        if reauthorize is None:
            raise ValueError("Необходимо проверить права владельца.")
        guard = supplier_owner_guard(ctx, reauthorize)
    voucher_allowed = (isinstance(game, str) and game in BRANDS
                       and provider == "reloadly" and ctx.team_role is None)
    if (game not in MOBILE_GAMES and not voucher_allowed) or action not in ("connect", "refresh", "disconnect"):
        raise ValueError("Недопустимая операция с каталогом.")
    if country_code is not None:
        if (provider != "gamesdrop" or action != "refresh" or ctx.team_role is not None
                or not isinstance(country_code, str) or not re.fullmatch(r"[A-Za-z]{2}|", country_code)):
            raise ValueError("Укажите двухбуквенный код страны или оставьте поле пустым.")
        country_code = country_code.upper()
    if action != "refresh":
        games = (*MOBILE_GAMES, *BRANDS)
        previous = scope.get_plugin_connection(key)
        expected = previous["secret_ref"] if previous else None
        if action == "connect":
            parts = [token, api_secret] if provider in _PAIRED else [token]
            if any(not isinstance(part, str) or not 1 <= len(part) <= 512
                   or not part.isascii() or not part.isprintable() or " " in part for part in parts):
                raise ValueError("Проверьте формат ключа.")
            if provider != "digiflazz" and len(token) < 8:
                raise ValueError("Проверьте длину ключа.")
            if provider in {"steamru", "digiflazz", "reloadly"} and len(api_secret) < 8:
                raise ValueError("Проверьте длину секрета.")
            if provider == "topix" and not re.fullmatch(r"https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", api_secret):
                raise ValueError("Укажите зарегистрированный Origin в формате https://example.org.")
            ref = secrets.put(ctx.user_id, json.dumps(parts) if provider in _PAIRED else token)
            try:
                scope.save_plugin_connection(key, ref, expected_ref=expected, partner_games=games, reauthorize=guard)
            except Exception:
                secrets.delete(ref, ctx.user_id)
                raise
        else:
            previous = scope.delete_plugin_connection(key, expected_ref=expected, partner_games=games, reauthorize=guard)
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
        if provider == "digiflazz" and age.total_seconds() < 900:
            raise ValueError("Прайс Digiflazz можно обновить раз в 15 минут.")
        if age.total_seconds() < 60:
            raise ValueError("Обновление доступно раз в минуту.")
    if provider == "gamesdrop" and country_code is None and ctx.team_role is None:
        _, selected = snapshot(scope, key, game)
        stored = selected.get("payload", {}).get("activation_country")
        country_code = stored if isinstance(stored, str) and re.fullmatch("[A-Z]{2}", stored) else ""
    revision = connection["secret_ref"]
    previous_game = cache.get("payload", {}).get("game")
    if previous_game not in MOBILE_GAMES and not (provider == "reloadly" and isinstance(previous_game, str) and previous_game in BRANDS):
        previous_game = None
    # Both attempt clocks, and preservation of the previous game's legacy
    # snapshot, share the transaction that checks the current credential ref.
    scope.write_partner_cache_pair(key, revision, game, error="refresh_pending", preserve_game=previous_game)
    try:
        token = secrets.get(revision, ctx.user_id)
        args = ()
        if provider in _PAIRED:
            parts = json.loads(token)
            if provider == "steamru":
                options = {"auth": _SteamAuth(*parts)}
            else:
                options = {}
                args = tuple(parts)
        else:
            parts = [token]
            options = {"headers": {"Authorization": token if provider == "gamesdrop" else f"Bearer {token}"}}
        if provider == "gamesdrop":
            prior_connection, prior = snapshot(scope, key, game)
            if prior_connection != connection:
                raise ValueError("Подключение изменилось.")
            prior_rows = prior.get("payload", {}).get("rows") or []
            if prior_rows:
                args = (country_code or "", prior_rows)
            elif country_code:
                args = (country_code,)
        if provider == "shop2topup":
            prior_connection, prior = snapshot(scope, key, game)
            if prior_connection != connection:
                raise ValueError("Подключение изменилось.")
            args = (prior.get("payload", {}).get("rows") or [],)
        async with asyncio.timeout(23), httpx.AsyncClient(
                **options, timeout=7, follow_redirects=False, trust_env=False) as client:
            if provider == "topix":
                def before_send():
                    if scope.get_plugin_connection(key) != connection:
                        raise ValueError("Подключение изменилось.")
                    if reauthorize is not None:
                        fresh = reauthorize()
                        if (fresh.user_id != ctx.user_id or fresh.telegram_id != ctx.telegram_id
                                or fresh.scope.connection_id != scope.connection_id
                                or fresh.scope.get_plugin_connection(key) != connection):
                            raise ValueError("Подключение изменилось.")
                rows = await _READERS[provider](client, game, *args, before_send=before_send)
            else:
                rows = await _READERS[provider](client, game, *args)
        encoded = json.dumps(rows, ensure_ascii=False)
        protected = parts[1:] if provider == "digiflazz" and len(parts[0]) < 8 else parts
        if any(json.dumps(part, ensure_ascii=False)[1:-1] in encoded for part in protected):
            raise ValueError("unexpected_response")
    except asyncio.CancelledError:
        try:
            scope.write_partner_cache_pair(key, revision, game, error="refresh_cancelled")
        except ValueError:
            pass  # A rotated/disconnected key must not resurrect old rows.
        raise
    except (SecretStoreError, httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, AttributeError) as error:
        failure = _catalog_error(provider, error)
        scope.write_partner_cache_pair(key, revision, game, error=failure.code)
        raise failure from None
    if scope.get_plugin_connection(key) != connection:
        raise ValueError("Подключение изменилось.")
    payload = {"game": game, "rows": rows}
    if provider == "gamesdrop":
        payload["activation_country"] = country_code or None
    scope.write_partner_cache_pair(key, revision, game, payload=payload)
    if scope.get_plugin_connection(key) != connection:
        raise ValueError("Подключение изменилось.")
    return {"count": len(rows)}
