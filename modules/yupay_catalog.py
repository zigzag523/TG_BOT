"""Read-only Merchant v2 lists and prices, projected into the existing catalogue."""
import asyncio
from collections import Counter
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from itertools import zip_longest
import re
from uuid import UUID

import httpx

from core.identifiers import is_uuid
from modules.platform_vouchers import BRANDS, brand_of
from modules.provider_comparison import normalize_game, SUPPORTED_GAMES
from modules.yupay_readiness import _get, _Unavailable

CATALOGUE_GAME = "catalogue"
MAX_DETAILS = 12
MAX_SKUS = 5000
SECTIONS = {"topups": ("top-ups", "direct_topup"), "vouchers": ("gift-cards", "gift_card_code")}

def game_cache_key(game):
    if game != CATALOGUE_GAME and game not in SUPPORTED_GAMES:
        raise ValueError("unknown_game")
    return "yupay_v2_" + sha256(game.encode()).hexdigest()[:16]


def _usd(row):
    return isinstance(row, dict) and row.get("currency", "USD") == "USD"


def _brand(row):
    if not _usd(row):
        raise ValueError
    name, slug, region = row.get("name"), row.get("slug"), row.get("region")
    if (not isinstance(name, str) or not name.strip() or len(name) > 160
            or not isinstance(slug, str) or not re.fullmatch("[a-z0-9][a-z0-9_-]{0,119}", slug)
            or slug in ("orders", "check")
            or region is not None and (not isinstance(region, str) or not re.fullmatch("[a-zA-Z]{2,16}", region))):
        raise ValueError
    return dict(name=name, slug=slug, region=region)


def _sku(row, section, brand):
    if not _usd(row):
        return None
    sku, price, name = row.get("sku_id"), row.get("price_usd"), row.get("name")
    stock, available = row.get("stock"), row.get("in_stock")
    fields = row.get("fields")
    if section == "vouchers" and fields is None:
        fields = []
    category, delivery = SECTIONS[section]
    if (not is_uuid(sku) or not UUID(sku).int or not isinstance(name, str)
            or not name.strip() or len(name) > 240 or row.get("kind", "fixed") != "fixed"
            or not isinstance(price, str) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,6})?", price)
            or not price.strip("0.") or type(available) is not bool
            or stock is not None and (type(stock) is not int or not 0 <= stock <= 10**9)
            or row.get("region", brand["region"]) != brand["region"]
            or row.get("category_slug", category) != category
            or row.get("fulfillment_type", delivery) != delivery
            or not isinstance(fields, list) or section == "vouchers" and fields):
        return None
    return dict(sku_id=sku, sku_code=sku, name=name, kind="fixed", price_usd=price,
                currency="USD", stock=stock if available else 0, in_stock=available and stock != 0,
                available=available and stock != 0, required_fields=[f["key"] for f in fields if isinstance(f, dict) and isinstance(f.get("key"), str) and f.get("required") is True])


async def _load(client, game, prior=None):
    game_cache_key(game)
    sections = []
    rejected_brands = 0
    started = asyncio.get_running_loop().time()
    deadline = started + 11.5
    for section in SECTIONS:
        data = await _get(client, section)
        if not _usd(data) or not isinstance(data.get("brands"), list):
            raise ValueError
        brands = []
        for row in data["brands"]:
            try:
                brand = _brand(row)
            except (ValueError, AttributeError, TypeError):
                rejected_brands += 1
                continue
            name = brand["name"] + " " + brand["slug"]
            recognized = normalize_game(name) or brand_of(brand["name"])
            if recognized is None and re.fullmatch(r"robux(?:-[a-z0-9]{1,16}){0,4}", brand["slug"]) and re.match(r"^robux\b", brand["name"], re.I):
                recognized = "Roblox"
            if game == CATALOGUE_GAME or (recognized == game and (game not in BRANDS or section == "vouchers")):
                brands.append(brand)
        if len({b["slug"] for b in brands}) != len(brands):
            raise ValueError("duplicate_brand")
        sections.append([(section, b) for b in brands])
    targets = [item for pair in zip_longest(*sections) for item in pair if item]
    keys = {(section, b["slug"]): b for section, b in targets}
    prior = prior if isinstance(prior, dict) and prior.get("priority_game") == game else {}
    saved = {}
    for row in prior.get("brands", []):
        if not isinstance(row, dict):
            continue
        key = (row.get("section"), row.get("slug"))
        if key in keys and all(row.get(k) == keys[key].get(k) for k in ("name", "region")):
            saved[key] = row
    # Rotate by last attempted detail, not last successful load. A failing
    # prefix must never starve unseen brands. Preserve only exact list identities.
    attempts = {key: row["loaded_at"] for key, row in saved.items()}
    for row in prior.get("detail_attempts", []):
        if not isinstance(row, dict):
            continue
        key = (row.get("section"), row.get("slug"))
        value = row.get("attempted_at")
        if (key in keys and all(row.get(k) == keys[key].get(k) for k in ("name", "region"))
                and isinstance(value, str)):
            try:
                if datetime.fromisoformat(value).tzinfo is not None:
                    attempts[key] = value
            except ValueError:
                pass
    targets.sort(key=lambda item: attempts.get((item[0], item[1]["slug"]), ""))
    count = 0
    retained_count = sum(len(b["products"][0]["skus"]) for b in saved.values())
    limit_hit = False
    rejected = 0
    updated = 0
    failed = 0
    failed_keys = set()
    for section, brand in targets[:MAX_DETAILS]:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        attempts[(section, brand["slug"])] = datetime.now(timezone.utc).isoformat()
        try:
            async with asyncio.timeout(remaining):
                detail = await _get(client, section + "/" + brand["slug"])
            if (not _usd(detail) or _brand(detail.get("brand")) != brand
                    or not isinstance(detail.get("skus"), list)):
                raise ValueError("detail")
        except TimeoutError:
            failed_keys.add((section, brand["slug"]))
            failed += 1
            break
        except _Unavailable as exc:
            if str(exc) in ("access_denied", "rate_limited"):
                raise
            failed_keys.add((section, brand["slug"]))
            failed += 1
            continue
        except (ValueError, TypeError, AttributeError, httpx.HTTPError):
            failed_keys.add((section, brand["slug"]))
            failed += 1
            continue
        rows = detail["skus"]
        previous = len(saved.get((section, brand["slug"]), {}).get("products", [{}])[0].get("skus", []))
        if count + len(rows) > MAX_SKUS or retained_count - previous + len(rows) > MAX_SKUS:
            limit_hit = True
            failed_keys.add((section, brand["slug"]))
            failed += 1
            continue
        count += len(rows)
        category, delivery = SECTIONS[section]
        skus = []
        for row in rows:
            try:
                sku = _sku(row, section, brand)
            except (ValueError, TypeError, AttributeError):
                sku = None
            if sku is not None:
                skus.append(sku)
        missing = len(rows) - len(skus)
        rejected += missing
        saved[(section, brand["slug"])] = dict(**brand, section=section, category_slug=category,
            loaded_at=datetime.now(timezone.utc).isoformat(), rejected_skus=missing, products=[
                dict(name=brand["name"], category_slug=category, fulfillment_type=delivery, skus=skus,
                     **({"required_fields": []} if section == "vouchers" else {}))])
        retained_count += len(skus) - previous
        updated += 1
    loaded = list(saved.values())
    for brand in loaded:
        if (brand["section"], brand["slug"]) in failed_keys:
            brand["last_refresh_failed"] = True
    ids = Counter(s["sku_id"].lower() for brand in loaded for s in brand["products"][0]["skus"])
    for brand in loaded:
        skus = brand["products"][0]["skus"]
        duplicates = sum(ids[s["sku_id"].lower()] != 1 for s in skus)
        skus[:] = [s for s in skus if ids[s["sku_id"].lower()] == 1]
        brand["rejected_skus"] = brand.get("rejected_skus", 0) + duplicates
    now = datetime.now(timezone.utc)
    fresh_count = sum(not b.get("last_refresh_failed") and now - datetime.fromisoformat(b["loaded_at"]) < timedelta(minutes=10) for b in loaded)
    rejected = sum(b.get("rejected_skus", 0) for b in loaded)
    partial = fresh_count != len(targets) or bool(rejected) or bool(failed) or bool(rejected_brands)
    return dict(brands=loaded, catalog_schema_version=2, priority_game=game,
                partial=partial, complete=not partial, total=len(targets), done=fresh_count,
                rejected_skus=rejected, rejected_brands=rejected_brands, limit_hit=limit_hit,
                details_updated=updated, details_failed=failed,
                details_status="unavailable" if targets and not updated else "partial" if partial else "ok",
                detail_attempts=[dict(**keys[key], section=key[0], attempted_at=observed)
                                 for key, observed in attempts.items() if key in keys])


async def read_catalog(key, base_url, timeout, game, *, prior=None):
    async with asyncio.timeout(12), httpx.AsyncClient(
            base_url=base_url, timeout=min(timeout, 4), follow_redirects=False, trust_env=False,
            headers={"Authorization": "Bearer " + key, "Accept": "application/json",
                     "Accept-Encoding": "identity"}) as client:
        return await _load(client, game, prior)
