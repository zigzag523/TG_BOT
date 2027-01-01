"""Seller item verification, preview preferences and one-catalog refresh for price comparison."""
from __future__ import annotations

import hashlib
import json
import math
import re
from decimal import Decimal
from datetime import datetime, timezone

from core.identifiers import is_uuid
from core.listing_safety import is_quantity_item
from core.permissions import AccessDenied, Feature
from modules.partner_catalogs import PROVIDERS, manage_catalog
from modules.profit import commission_rate
from modules.platform_vouchers import BRANDS, brand_of, identify
from modules.provider_comparison import (
    MOBILE_GAMES, SUPPORTED_GAMES, _UNIT_ALIASES, compare_cached_provider_catalogs,
    normalize_region, parse_denomination,
)


def _digest(*parts):
    return "v1-" + hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def item_scope(ctx):
    shop = ctx.scope.get_connection(ctx.scope.connection_id) if ctx.scope.connection_id else None
    if (not shop or ctx.scope.user_id != ctx.user_id or shop.user_id != ctx.user_id or shop.status != "active"
            or not shop.playerok_account_id or not shop.credentials_ref):
        return None
    return _digest(ctx.user_id, ctx.telegram_id, shop.id, shop.playerok_account_id)


def _binding(service, actor, expected):
    ctx = service._plugin_ctx(actor)
    if not isinstance(expected, str) or not expected or item_scope(ctx) != expected or ctx.team_role is not None:
        raise AccessDenied("comparison_shop", "Выберите свой проверенный магазин.")
    for feature in (Feature.ITEMS_LIST, Feature.PROFIT):
        other = service.perms.authorize(actor, feature, audit=False)
        if other.team_role is not None or item_scope(other) != expected:
            raise AccessDenied("comparison_access", "Проверьте доступ к товарам и прибыли.")
    settings = ctx.scope.get_settings()
    selected = settings.get("active_connection_id")
    if ((selected is not None and (type(selected) is not int or selected != ctx.scope.connection_id))
            or (selected is None and len(ctx.scope.list_connections()) != 1)):
        raise AccessDenied("comparison_shop", "Выберите активный магазин.")
    if settings.get("stats_visible", True) is False:
        raise AccessDenied("comparison_stats", "Статистика скрыта.")
    return ctx, ctx.scope.get_connection(ctx.scope.connection_id), settings


async def _refresh(manager, ctx, game, ref):
    # Resolve the immutable ID again. Never accept a URL, category or provider from the client.
    result = compare_cached_provider_catalogs(ctx, game)
    offers = [offer for group in result["groups"] for offer in group["offers"]]
    offers.extend(result.get("standalone_offers", []))
    matches = [offer for offer in offers if offer.get("link_ref") == ref]
    if len(matches) != 1:
        raise ValueError("Предложение изменилось. Обновите сравнение и выберите предложение заново.")
    offer, = matches
    name = offer["provider"]
    stats = result["stats"][name]
    if not (stats["connected"] or stats["available"]):
        raise ValueError("Поставщик отключён.")
    category = offer.get("catalog_id")
    if name == "ReSellCodes":
        data = await manager.resellcodes_category_offers(ctx, category, family=offer["catalog_family"],
                                                        force_refresh=True)
    elif name == "FoxReload":
        data = await manager.foxreload_category_products(ctx, category, force_refresh=True)
    elif name == "YuPay":
        data = await manager.yupay_catalog(ctx, force_refresh=True, game=game)
    elif name == "G2Bulk":
        data = await manager.g2bulk_catalog(ctx, force_refresh=True)
    else:
        key = next((key for key, title in PROVIDERS.items() if title == name), None)
        data = await manage_catalog(ctx, manager.secrets, key, game, "refresh")
    if data.get("stale"):
        raise ValueError("Поставщик не обновил цену. Проверьте каталог.")
    return bool(data.get("refresh_limited"))


# Only interpret positively identifiable, single-denomination titles. Other seller
# text (bundles, ranges, variants, services, multi-game titles) is not evidence.
_MOBILE_TITLE = re.compile(
    r"(?P<game>" + "|".join(re.escape(game) for game in MOBILE_GAMES) + r")\s+"
    r"(?P<amount>[0-9]{1,9}(?:\.[0-9]{1,2})?)\s*"
    r"(?P<unit>" + "|".join(re.escape(alias) for alias, _ in _UNIT_ALIASES) + r")"
    r"(?:\s+\(?(?P<region>GLOBAL|WORLDWIDE|USA|US|UK|GB|BRAZIL|BR|RUSSIA|RU|"
    r"EUROPE|EU|CIS|ASIA|SEA|TURKEY|TR|INDIA|IN|INDONESIA|ID|"
    r"JAPAN|JP|CANADA|CA|AUSTRALIA|AU|MEXICO|MX|SINGAPORE|SG)\)?)?",
    re.IGNORECASE,
)


def _listing_hint(title):
    """A narrow hint can disprove a choice, but never authorise a purchase."""
    match = _MOBILE_TITLE.fullmatch(str(title).strip())
    if match:
        game = next(game for game in MOBILE_GAMES if game.casefold() == match["game"].casefold())
        nominal = parse_denomination(game, f"{match['amount']} {match['unit']}")
        if nominal:
            quantity, unit = nominal
            return {"game": game, "quantity": quantity, "unit": unit,
                    "region": normalize_region(match["region"])}
    game = brand_of(title)
    if game in BRANDS:
        card = identify(game, game, title, {}, "", "listing")
        if card and card[0]:
            identity, region = card
            return {"game": game, "quantity": identity["quantity"], "unit": identity["unit"],
                    "region": region}
    return {}


def _listing_conflict(hint, rows):
    """Return the first positively established mismatch, never an approval."""
    # Region/product and quantity are independent of the current listed sale price.
    # No structure/categories or description text are treated as approved identity.
    for row in rows:
        for field in ("game", "unit", "region", "quantity"):
            selected, known = row.get(field), hint.get(field)
            if selected is None or known is None or selected == "" or known == "":
                continue
            different = Decimal(selected) != Decimal(known) if field == "quantity" else selected != known
            if different:
                label = {"game": "игра", "unit": "единица товара", "region": "регион",
                         "quantity": "номинал"}[field]
                return f"Выбранный SKU противоречит названию карточки: {label} не совпадает. Проверьте товар."
    return None


def _stored_listing_conflict(ctx, game, hint, refs):
    # The stored route is a preview hint, not approval. Only current unique
    # opaque refs resolve; vanished/ambiguous refs remain unverified/removable.
    if not hint or not refs:
        return None
    data = compare_cached_provider_catalogs(ctx, game)
    offers = [offer for group in data["groups"] for offer in group["offers"]]
    offers.extend(data.get("standalone_offers", []))
    rows = []
    for ref in refs:
        matching = [offer for offer in offers if offer.get("link_ref") == ref]
        if len(matching) == 1:
            rows.append(matching[0])
    return _listing_conflict(hint, rows)


def _validate_routes(ctx, game, refs):
    """Resolve opaque IDs in one confirmed product group. Public prices are reference only."""
    if not refs:
        return
    data = compare_cached_provider_catalogs(ctx, game)
    groups = [group["offers"] for group in data["groups"] if group["identity_confirmed"]]
    groups.extend([offer] for offer in data["standalone_offers"])
    for group in groups:
        rows = [row for row in group if row.get("link_ref") in refs]
        if len(rows) != len(refs) or len({row["provider"] for row in rows}) != len(refs):
            continue
        fields = ("game", "product_type", "unit", "quantity", "region", "delivery")
        if not data["vouchers"]:
            fields += ("platform",)
        if not all(rows[0].get(k) and all(r.get(k) == rows[0][k] for r in rows) for k in fields):
            continue
        if all(data["stats"][r["provider"]]["connected"] and not r.get("preview")
               and r.get("platform") == rows[0].get("platform")
               and r.get("stock_mode") != "on_demand" and r.get("country_compatibility") != "blocked"
               and (not r.get("activation_country") or r.get("country_compatibility") == "allowed")
               for r in rows):
            return rows
    raise ValueError("Проверьте подключения и совпадение выбранных SKU.")


async def comparison_item(service, actor, body):
    if (not isinstance(body, dict) or set(body) - {"scope", "game", "item_id", "refresh", "routes", "version"}
            or body.get("game") not in SUPPORTED_GAMES or not is_uuid(body.get("item_id"))):
        raise ValueError("Выберите карточку из своего каталога.")
    refs = body.get("routes")
    if "routes" in body or "version" in body:
        if ("refresh" in body or not isinstance(body.get("version"), str)
                or not isinstance(refs, list) or len(refs) > 32
                or any(not isinstance(ref, str) or len(ref) != 67 for ref in refs)
                or len(set(refs)) != len(refs)):
            raise ValueError("Некорректный список маршрутов.")
    expected, item_id = body.get("scope"), body["item_id"]
    ctx, shop, _ = _binding(service, actor, expected)
    api_ctx, connection_id, client = await service._api(actor, Feature.ITEMS_LIST)
    if connection_id != shop.id or item_scope(api_ctx) != expected:
        raise ValueError("Магазин изменился.")
    # get_item verifies ownership against the authenticated Playerok client.
    item = await client.get_item(item_id)
    if (client.verified_account_id() != shop.playerok_account_id or item.get("id") != item_id
            or is_quantity_item(item) or not item.get("name")):
        raise ValueError("Не удалось подтвердить обычную карточку магазина.")
    observed = datetime.now(timezone.utc).isoformat()
    limited = False
    ctx, current, settings = _binding(service, actor, expected)
    if current.credentials_ref != shop.credentials_ref:
        raise ValueError("Подключение изменилось.")
    if "refresh" in body:
        ref = body["refresh"]
        if not isinstance(ref, str) or not ref.startswith("v1-") or len(ref) != 67:
            raise ValueError("Неизвестная привязка.")
        limited = await _refresh(service.plugin_manager, ctx, body["game"], ref)
        _, current, settings = _binding(service, actor, expected)
        if current.credentials_ref != shop.credentials_ref:
            raise ValueError("Подключение изменилось.")
    try:
        price = None if isinstance(item["price"], bool) else float(item["price"])
    except (TypeError, ValueError, KeyError, OverflowError):
        price = None
    version = _digest(expected, item_id, item["name"], item.get("description"))
    hint = _listing_hint(item["name"])
    checked = False
    if refs is not None:
        if version != body["version"]:
            raise ValueError("Карточка изменилась. Проверьте привязки заново.")
        previous = ctx.scope.card_preview_routes(item_id, body["game"], version)
        # Removing even a disappeared SKU must remain possible.
        if not set(refs).issubset(previous):
            rows = _validate_routes(ctx, body["game"], refs)
            mismatch = _listing_conflict(hint, rows)
            if mismatch:
                raise ValueError(mismatch)
            checked = True
    routes = ctx.scope.card_preview_routes(item_id, body["game"], version, refs)
    withdrawal = settings.get("withdraw_fee_percent")
    conflict = ("Название противоречит выбранной игре."
                if hint.get("game") not in (None, body["game"]) else
                None if checked else _stored_listing_conflict(ctx, body["game"], hint, routes))
    return {
        "scope": expected, "item_id": item_id, "title": item["name"][:180], "status": item.get("status"),
        "version": version, "routes": routes, "can_submit": False,
        "compatibility_status": "conflict" if conflict else "unverified",
        "compatibility_reason": (conflict or
            "Совместимость товара не подтверждена; привязка предназначена только для предварительного расчёта."),
        "price": price if price and math.isfinite(price) and price > 0 else None,
        "commission": commission_rate(settings, item_id),
        "withdrawal": withdrawal if type(withdrawal) in (int, float) and 0 <= withdrawal < 100 else None,
        "observed": observed, "limited": limited,
    }
