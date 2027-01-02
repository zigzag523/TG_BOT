"""Observed YuPay V2 brands outside the fixed comparison matrix; reference only."""
from collections import Counter
from hashlib import sha256
import re
from core.identifiers import is_uuid
from modules.yupay_catalog import CATALOGUE_GAME, SECTIONS, game_cache_key

LOADED = "loaded"
DYNAMIC_ID = re.compile(r"loaded:[a-f0-9]{32}\Z")
SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,119}\Z")
PRICE = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,6})?\Z")


def snapshot(scope):
    row = scope.get_plugin_connection("yupay_reseller")
    active = bool(row and row.get("status") == "active" and row.get("secret_ref"))
    return row, (scope.get_provider_catalog_cache(game_cache_key(CATALOGUE_GAME)) or {}) if active else {}


def _text(value, limit):
    return value if isinstance(value,str) and 0<len(value)<=limit and value.strip() and value.isprintable() else None


def project(binding, game):
    connection, cache = binding
    active=bool(connection and connection.get("status")=="active" and connection.get("secret_ref"))
    payload=cache.get("payload")
    verified=bool(active and cache.get("last_success_at") and isinstance(payload,dict)
        and payload.get("catalog_schema_version")==2 and payload.get("priority_game")==CATALOGUE_GAME
        and isinstance(payload.get("brands"),list) and len(payload["brands"])<=5000)
    brands=payload["brands"] if verified else []
    choices=[]; rows=[]; ids=Counter(); brand_ids=Counter(); count=0; truncated=False
    retained=[]
    for brand in brands:
        if not isinstance(brand,dict):continue
        section,slug=brand.get("section"),brand.get("slug")
        name=_text(brand.get("name"),160)
        if section not in SECTIONS or not isinstance(slug,str) or not SLUG.fullmatch(slug) or not name:continue
        category,fulfillment=SECTIONS[section]
        if brand.get("category_slug")!=category or not isinstance(brand.get("products"),list):continue
        brand_id="loaded:"+sha256((section+":"+slug).encode()).hexdigest()[:32]
        brand_ids[brand_id]+=1
        for product in brand["products"]:
            if not isinstance(product,dict) or product.get("category_slug")!=category or product.get("fulfillment_type")!=fulfillment or not isinstance(product.get("skus"),list):continue
            count+=len(product["skus"])
            if count>5000:return [],[],dict(connected=active,verified=False,reason="snapshot_unverified",truncated=True)
            for sku in product["skus"]:
                if not isinstance(sku,dict) or not is_uuid(sku.get("sku_id")) or sku.get("sku_id")!=sku.get("sku_code"):continue
                ids[sku["sku_id"].lower()]+=1
                retained.append((brand_id,brand,sku,fulfillment))
    seen=set()
    for bid,brand,sku,fulfillment in retained:
        if brand_ids[bid]!=1 or ids[sku["sku_id"].lower()]!=1:continue
        title=_text(sku.get("name"),240)
        if not title or sku.get("kind")!="fixed":continue
        if bid not in seen:
            seen.add(bid)
            choices.append(dict(id=bid,title=brand["name"],section=brand["section"]))
        if game not in (LOADED,bid):continue
        raw=sku.get("price_usd")
        price=raw if sku.get("currency")=="USD" and isinstance(raw,str) and PRICE.fullmatch(raw) and raw.strip("0.") else None
        rows.append(dict(provider="YuPay",game=game,sku_id=sku["sku_id"],catalogue_id=brand["slug"],title=title,
            category=brand["name"],unit=None,quantity=None,region=_text(brand.get("region"),16),fulfillment=fulfillment,
            platform=None,variant=None,activation_country=None,price=price,currency="USD" if price else None,
            observed_at=_text(brand.get("loaded_at"),64),status="reference",reason="exact_equivalence_unverified",
            source_ref=None,stable_sku=False,stock=None,connected=True,public=False,can_submit=False))
    choices.sort(key=lambda row:(row["title"].casefold(),row["section"],row["id"]))
    truncated=len(choices)>600
    reason=("loaded_brand_reference" if rows else "not_loaded_or_unverified") if verified else ("snapshot_unverified" if active else "not_connected")
    return choices[:600],rows,dict(connected=active,verified=verified,reason=reason,truncated=truncated)
