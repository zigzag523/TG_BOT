"""Internal read-only fence for an exact cached YuPay V2 SKU.

Not a provider quote, purchase permission, or public DTO. The catalogue has
only reference prices; V2 normalization does not retain structured denomination.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import re

from core.identifiers import is_uuid
from modules.yupay_catalog import CATALOGUE_GAME, SECTIONS, game_cache_key

FRESH_SECONDS = 600
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,119}\Z")
_REGION = re.compile(r"[a-zA-Z]{2,16}\Z")


@dataclass(frozen=True, slots=True)
class CatalogueSelection:
    shop: str
    sku_id: str
    sku_name: str | None
    section: str
    brand_slug: str | None
    region: str | None
    denomination: str | None
    unit: str | None
    price_usd: str | None
    currency: str
    stock: int | None
    in_stock: bool
    observed_at: str
    observed_seconds: int
    expires_at: int
    required_fields: tuple[str, ...] | None
    # Only digests, never private credential or account refs in the returned object.
    _identity_fingerprint: str = field(repr=False)
    _snapshot_fingerprint: str = field(repr=False)


def _digest(value) -> str:
    # Canonical JSON includes types (True != 1), payload and all sync metadata.
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def catalogue_binding_digest(user_id, connection_id, account_id, shop_key_ref, supplier_key_ref):
    return _digest((user_id, (connection_id, account_id, shop_key_ref), supplier_key_ref))


def catalogue_now_seconds(value):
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


def _shop_identity(ctx, shop_id):
    cid = ctx.scope.connection_id
    if (ctx.team_role is not None or ctx.scope.user_id != ctx.user_id or not cid
            or shop_id != str(cid)):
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


def valid_catalogue_selection(*, shop, sku_id, section, observed_at):
    return (is_uuid(sku_id) and isinstance(section, str) and section in SECTIONS
            and isinstance(shop, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,15})", shop) is not None
            and _stamp(observed_at) is not None)


def select_catalogue_sku(ctx, *, shop, sku_id, section, observed_at, now=None):
    """Return (immutable reference selection or None, reason or None).

    Caller must obtain a current authorized UserContext; no network or writes.
    """
    if not valid_catalogue_selection(shop=shop, sku_id=sku_id, section=section, observed_at=observed_at):
        raise ValueError("Некорректный запрос оценки товара.")
    seconds = catalogue_now_seconds(datetime.now(timezone.utc) if now is None else now)
    identity = _shop_identity(ctx, shop)
    if not identity:
        return None, "no_scope"
    revision = _supplier_revision(ctx)
    if not revision:
        return None, "connection_missing"
    cached = ctx.scope.get_provider_catalog_cache(game_cache_key(CATALOGUE_GAME)) or {}
    if _shop_identity(ctx, shop) != identity or _supplier_revision(ctx) != revision:
        return None, "connection_changed"
    payload = cached.get("payload")
    cached_at = _stamp(cached.get("last_success_at"))
    if (cached.get("sync_status") != "ok" or cached_at is None or not 0 <= seconds - cached_at < FRESH_SECONDS
            or not isinstance(payload, dict) or payload.get("catalog_schema_version") != 2
            or payload.get("priority_game") != CATALOGUE_GAME):
        return None, "snapshot_unavailable"
    exact = _exact_sku(payload, sku_id)
    if exact is None:
        return None, "sku_unknown"
    brand, product, sku = exact
    category, delivery = SECTIONS[section]
    loaded = brand.get("loaded_at")
    if (brand.get("section") != section or loaded != observed_at
            or brand.get("category_slug") != category or product.get("category_slug") != category
            or product.get("fulfillment_type") != delivery):
        return None, "snapshot_changed"
    observed = _stamp(loaded)
    if (brand.get("last_refresh_failed") or observed is None
            or not 0 <= seconds - observed < FRESH_SECONDS or observed > cached_at):
        return None, "price_stale"
    if (sku.get("kind") != "fixed" or sku.get("currency") != "USD"
            or sku.get("sku_code") != sku.get("sku_id")
            or sku.get("in_stock") is not True or sku.get("available") is not True
            or (sku.get("stock") is not None and (type(sku["stock"]) is not int or sku["stock"] <= 0))):
        return None, "availability_unknown"

    # Actual V2 normalization proves only explicit brand region/slug and no
    # structured denomination/unit. Never guess these from a product name.
    slug = brand.get("slug")
    region = brand.get("region")
    fields = sku.get("required_fields")
    cost = sku.get("price_usd")
    label = sku.get("name")
    label = (label.strip() if isinstance(label, str) and 0 < len(label) <= 240
             and label.strip() and label.strip().isprintable() else None)
    return CatalogueSelection(
        shop, sku["sku_id"], label, section,
        slug if isinstance(slug, str) and _SLUG.fullmatch(slug) and slug not in ("orders", "check") else None,
        region if isinstance(region, str) and _REGION.fullmatch(region) else None,
        None, None, cost if isinstance(cost, str) else None, "USD", sku.get("stock"), True,
        loaded, observed, observed + FRESH_SECONDS,
        tuple(fields) if isinstance(fields, list) and all(type(f) is str for f in fields) else None,
        _digest((ctx.user_id, identity, revision)), _digest(cached),
    ), None


def revalidate_catalogue_selection(ctx, selection: CatalogueSelection, *, now=None) -> str | None:
    """Return a safe reason, or None if this exact current reference still matches.

    Recheck after delayed work. This remains observational, not an atomic order
    reservation: all actual execution guards must independently hold.
    """
    if type(selection) is not CatalogueSelection:
        raise ValueError("invalid_catalogue_selection")
    def same_binding():
        identity = _shop_identity(ctx, selection.shop)
        revision = _supplier_revision(ctx)
        return bool(identity and revision and _digest((ctx.user_id, identity, revision))
                    == selection._identity_fingerprint)

    if not same_binding():
        return "connection_changed"
    cached = ctx.scope.get_provider_catalog_cache(game_cache_key(CATALOGUE_GAME)) or {}
    if not same_binding():
        return "connection_changed"
    if _digest(cached) != selection._snapshot_fingerprint:
        return "snapshot_changed"
    seconds = catalogue_now_seconds(datetime.now(timezone.utc) if now is None else now)
    cached_at = _stamp(cached.get("last_success_at"))
    if cached_at is None or not 0 <= seconds - cached_at < FRESH_SECONDS:
        return "snapshot_unavailable"
    if not 0 <= seconds - selection.observed_seconds < FRESH_SECONDS:
        return "price_stale"
    return None
