"""Read-only estimate from the seller's current cached YuPay V2 product catalogue."""
from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import asdict
import json
import re

from core.identifiers import is_uuid
from modules.procurement_quote import (
    Charges, FXEvidence, PriceEvidence, assess_quote, estimate_hypothetical_sale,
)
from modules.yupay_catalog import CATALOGUE_GAME, SECTIONS, game_cache_key

_FIELDS = {
    "shop", "sku_id", "section", "observed_at", "usd_rub",
    "supplier_fee_rub", "supplier_fee_percent", "funding_fee_rub", "funding_in_fx",
    "markup_rub", "markup_percent", "planned_sale_rub", "commission_percent", "withdrawal_percent",
}
_MONEY = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,2})?\Z")
_PERCENT = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,2})?\Z")
_RATE = re.compile(r"[0-9]{1,8}(?:\.[0-9]{1,10})?\Z")
_FRESH_SECONDS = 600
_AMOUNTS = ("base_minor", "fee_minor", "markup_minor", "total_minor",
            "planned_sale_minor", "commission_minor", "withdrawal_minor", "net_minor", "profit_minor")
_REASONS = {
    "no_scope": "Выберите активный проверенный магазин Playerok.",
    "connection_missing": "Подключите YuPay.",
    "connection_changed": "Подключение изменилось. Откройте каталог заново.",
    "snapshot_unavailable": "Обновите каталог YuPay.",
    "sku_unknown": "Товар не найден или его идентификатор неоднозначен. Обновите каталог.",
    "snapshot_changed": "Снимок товара изменился. Выберите его заново.",
    "price_stale": "Цена устарела. Обновите каталог.",
    "availability_unknown": "Наличие не подтверждено.",
    "invalid_assumptions": "Введите курс, цену продажи и все расходы; нулевые расходы укажите явно.",
}


def _now_seconds(value):
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("invalid_estimate_clock")
    return int(value.timestamp())


def _stamp(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return int(parsed.timestamp()) if parsed.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _minor(value, pattern=_MONEY):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        return None
    whole, _, fraction = value.partition(".")
    return int(whole) * 100 + int(fraction.ljust(2, "0"))


def _empty(body, reason):
    return dict(status="unknown", estimate_only=True, can_submit=False, currency="RUB",
                shop=body["shop"], sku_id=body["sku_id"], section=body["section"],
                observed_at=body["observed_at"], reason=reason, reason_message=_REASONS[reason],
                **dict.fromkeys(_AMOUNTS))


def _shop_identity(ctx, body):
    cid = ctx.scope.connection_id
    if (ctx.team_role is not None or ctx.scope.user_id != ctx.user_id or not cid
            or body["shop"] != str(cid)):
        return None
    shop = ctx.scope.get_connection(cid)
    if (not shop or shop.user_id != ctx.user_id or shop.id != cid or shop.status != "active"
            or not shop.playerok_account_id or not shop.credentials_ref):
        return None
    return (shop.id, shop.playerok_account_id, shop.credentials_ref)


def _supplier_revision(ctx):
    row = ctx.scope.get_plugin_connection("yupay_reseller")
    return row["secret_ref"] if row and row.get("status") == "active" and row.get("secret_ref") else None


def _exact_sku(payload, target):
    matches = []
    brands = payload.get("brands")
    if not isinstance(brands, list) or len(brands) > 5000:
        return None
    seen_count = 0
    for brand in brands:
        if not isinstance(brand, dict) or not isinstance(brand.get("products"), list):
            return None
        for product in brand["products"]:
            if not isinstance(product, dict) or not isinstance(product.get("skus"), list):
                return None
            seen_count += len(product["skus"])
            if seen_count > 5000:
                return None
            for sku in product["skus"]:
                if not isinstance(sku, dict):
                    return None
                key = sku.get("sku_id")
                if isinstance(key, str) and key.lower() == target.lower():
                    matches.append((brand, product, sku))
    return matches[0] if len(matches) == 1 else None


def estimate_catalogue_product(ctx, body, *, now=None, reauthorize=None):
    """Calculate only a hypothetical outcome; no supplier or Playerok call, no writes."""
    if (type(body) is not dict or set(body) != _FIELDS or not is_uuid(body.get("sku_id"))
            or not isinstance(body.get("section"), str) or body["section"] not in SECTIONS or not isinstance(body.get("shop"), str)
            or not re.fullmatch(r"(?:0|[1-9][0-9]{0,15})", body["shop"])
            or _stamp(body.get("observed_at")) is None):
        raise ValueError("Некорректный запрос оценки товара.")
    now = datetime.now(timezone.utc) if now is None else now
    seconds = _now_seconds(now)
    rate = body["usd_rub"]
    fees, funding, markup, planned = (_minor(body[k]) for k in (
        "supplier_fee_rub", "funding_fee_rub", "markup_rub", "planned_sale_rub"))
    fee_bps, markup_bps, commission, withdrawal = (_minor(body[k], _PERCENT) for k in (
        "supplier_fee_percent", "markup_percent", "commission_percent", "withdrawal_percent"))
    if (not isinstance(rate, str) or not _RATE.fullmatch(rate) or not rate.strip("0.")
            or None in (fees, funding, markup, planned, fee_bps, markup_bps, commission, withdrawal)
            or not planned or fee_bps > 10000 or markup_bps > 10000 or commission >= 10000 or withdrawal >= 10000
            or type(body["funding_in_fx"]) is not bool or (body["funding_in_fx"] and funding != 0)):
        return _empty(body, "invalid_assumptions")

    shop = _shop_identity(ctx, body)
    if not shop:
        return _empty(body, "no_scope")
    revision = _supplier_revision(ctx)
    if not revision:
        return _empty(body, "connection_missing")
    cached = ctx.scope.get_provider_catalog_cache(game_cache_key(CATALOGUE_GAME)) or {}
    payload = cached.get("payload")
    cached_at = _stamp(cached.get("last_success_at"))
    if (cached.get("sync_status") != "ok" or cached_at is None or not 0 <= seconds - cached_at < _FRESH_SECONDS
            or not isinstance(payload, dict) or payload.get("catalog_schema_version") != 2
            or payload.get("priority_game") != CATALOGUE_GAME):
        return _empty(body, "snapshot_unavailable")
    exact = _exact_sku(payload, body["sku_id"])
    if exact is None:
        return _empty(body, "sku_unknown")
    brand, product, sku = exact
    category, delivery = SECTIONS[body["section"]]
    loaded = brand.get("loaded_at")
    if (brand.get("section") != body["section"] or loaded != body["observed_at"]
            or brand.get("category_slug") != category or product.get("category_slug") != category
            or product.get("fulfillment_type") != delivery):
        return _empty(body, "snapshot_changed")
    observed = _stamp(loaded)
    if (brand.get("last_refresh_failed") or observed is None
            or not 0 <= seconds - observed < _FRESH_SECONDS or observed > cached_at):
        return _empty(body, "price_stale")
    if (sku.get("kind") != "fixed" or sku.get("currency") != "USD"
            or sku.get("sku_code") != sku.get("sku_id")
            or sku.get("in_stock") is not True or sku.get("available") is not True
            or (sku.get("stock") is not None and (type(sku["stock"]) is not int or sku["stock"] <= 0))):
        return _empty(body, "availability_unknown")

    price = PriceEvidence("YuPay", sku["sku_id"], sku.get("price_usd"), "USD", "reference",
                          observed, observed + _FRESH_SECONDS, True, True, "cached-v2-fixed")
    fx = FXEvidence("USD", rate, "manual_estimate", seconds, seconds+1, "manual-estimate")
    charges = Charges(fees, fee_bps, funding, body["funding_in_fx"], markup, markup_bps,
                      "manual_estimate", seconds, seconds+1, "manual-estimate")
    cost = assess_quote(price, fx, charges, expected_provider="YuPay", expected_sku=sku["sku_id"], now=seconds)
    forecast = estimate_hypothetical_sale(cost, planned_sale_minor=planned,
                                          commission_bps=commission, withdrawal_bps=withdrawal)
    current = reauthorize() if reauthorize is not None else ctx
    if (current.user_id != ctx.user_id or current.team_role != ctx.team_role
            or _supplier_revision(current) != revision or _shop_identity(current, body) != shop):
        return _empty(body, "connection_changed")
    # The durable cache can be replaced with the same credential and timestamp.
    # Re-read the actual current observation (including sync metadata and payload);
    # compare JSON types too, since Python equality equates True and 1.
    current_cache = current.scope.get_provider_catalog_cache(game_cache_key(CATALOGUE_GAME)) or {}
    if (_supplier_revision(current) != revision or _shop_identity(current, body) != shop):
        return _empty(body, "connection_changed")
    if (cached != current_cache
            or json.dumps(cached, sort_keys=True) != json.dumps(current_cache, sort_keys=True)):
        return _empty(body, "snapshot_changed")
    if forecast is None:
        return _empty(body, "invalid_assumptions")
    return dict(status="estimate", estimate_only=True, can_submit=False, currency="RUB",
                shop=body["shop"], sku_id=body["sku_id"], section=body["section"],
                observed_at=loaded, reason=None, reason_message=None,
                base_minor=cost.base_minor, fee_minor=cost.fee_minor, markup_minor=cost.markup_minor,
                total_minor=cost.total_minor, **{k: v for k, v in asdict(forecast).items() if k in _AMOUNTS})
