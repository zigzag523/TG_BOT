"""Owner-only catalog evidence. No order, player, balance or persistent cache."""
import asyncio
import json
import re
from uuid import UUID

import httpx


def unknown(reason):
    return dict(scope="owner_saved_connection", readiness="unknown", reason=reason, items=[])


def _unique(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate")
    return row


class _Unavailable(Exception):
    pass


async def _get(client, path):
    async with client.stream("GET", "/merchant/v2/" + path) as response:
        if response.status_code in (401, 403):
            raise _Unavailable("access_denied")
        if response.status_code == 429:
            raise _Unavailable("rate_limited")
        if response.status_code != 200:
            raise _Unavailable("upstream_unavailable")
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > 2_000_000:
                raise _Unavailable("response_limit")
            data.extend(chunk)
    row = json.loads(data, object_pairs_hook=_unique)
    if (type(row) is not dict or row.get("error") or "code" in row
            or row.get("success", True) is not True or row.get("ok", True) is not True):
        raise ValueError("invalid_response")
    return row


_BRAND_NAME = re.compile(
    r"(?:roblox|robux)(?:[ -](?:robux|gift cards?|cards?|top up|[a-z]{2})){0,3}(?: \([a-z]{2}\))?",
    re.I | re.ASCII,
)
_CARD = re.compile(
    r"(?:roblox )?(?:gift card )?([1-9][0-9]{0,7}(?:\.[0-9]{1,2})?) "
    r"(USD|EUR|GBP|BRL|CAD|AUD|PLN|TRY|RUB|UZS|KZT)", re.I | re.ASCII,
)


def _brand(row):
    name, slug, region = row["name"], row["slug"], row.get("region")
    if not _BRAND_NAME.fullmatch(name):
        return None
    if not re.fullmatch(r"(?:roblox|robux)(?:-[a-z0-9]{1,16}){0,4}", slug):
        return None
    if region is not None and not re.fullmatch("[a-zA-Z]{2}", region):
        return None
    return slug, name, region


def _item(section, binding, row):
    slug, brand, region = binding
    sku, name, price, stock = row["sku_id"], row["name"], row["price_usd"], row.get("stock")
    if (type(sku) is not str or str(UUID(sku)) != sku or not UUID(sku).int
            or type(price) is not str or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,6})?", price)
            or not price.strip("0.") or row.get("currency", "USD") != "USD"
            or type(row["in_stock"]) is not bool
            or stock is not None and (type(stock) is not int or not 0 <= stock <= 10**9)):
        return None
    fields = row.get("fields")
    required = []
    optional = []
    if section == "topups":
        match = re.fullmatch(r"(?i)(?:roblox )?([1-9][0-9]{0,8}) robux", name)
        if (not match or type(fields) is not list or "card" in brand.lower()
                or "card" in slug or "gift" in slug):
            return None
        for spec in fields:
            key = spec["key"]
            if (key not in ("player_id", "server_id") or key in required + optional
                    or spec["type"] not in ("text", "number") or type(spec["required"]) is not bool):
                return None
            (required if spec["required"] else optional).append(key)
        if "player_id" not in required:
            return None
        units = {"robux": int(match[1])}
    else:
        match = _CARD.fullmatch(name)
        robux = re.fullmatch(r"(?i)(?:roblox )?([1-9][0-9]{0,8}) robux", name)
        if fields not in (None, []) or (not match and not robux):
            return None
        units = dict(face_value=match[1], face_currency=match[2].upper()) if match else {"robux": int(robux[1])}
    return dict(section=section, brand_slug=slug, sku_id=sku, denomination=name,
                region=region, price_usd=price, stock=stock, in_stock=row["in_stock"] and stock != 0,
                required_fields=required, optional_fields=optional, **units)


async def _catalog(client):
    profile = await _get(client, "me")
    if profile.get("status") != "active":
        return unknown("account_unconfirmed")
    targets = []
    for section in ("topups", "vouchers"):
        brands = (await _get(client, section))["brands"]
        if type(brands) is not list:
            raise ValueError("brands")
        seen = set()
        for brand in brands:
            if brand["slug"] in seen:
                raise ValueError("duplicate_brand")
            seen.add(brand["slug"])
            binding = _brand(brand)
            if binding:
                targets.append((section, binding))
    if len(targets) > 6:
        return unknown("brand_limit")
    items, seen = [], set()
    for section, binding in targets:
        detail = await _get(client, section + "/" + binding[0])
        if (_brand(detail["brand"]) != binding or type(detail["skus"]) is not list
                or detail.get("currency", "USD") != "USD"
                or detail["brand"].get("currency", "USD") != "USD"):
            return unknown("catalog_mismatch")
        for row in detail["skus"]:
            if row["sku_id"] in seen:
                return unknown("duplicate_sku")
            seen.add(row["sku_id"])
            item = _item(section, binding, row)
            if item:
                items.append(item)
            if len(items) > 100:
                return unknown("sku_limit")
    result = unknown("no_exact_sku")
    result["items"] = items
    if items:
        result["reason"] = "stock_or_region_unconfirmed"
    if any(i["in_stock"] and i["region"] for i in items):
        result.update(readiness="catalog_verified", reason=None)
    return result


async def inspect_catalog(api_key: str):
    """At most nine GETs, with one time budget and no redirects or retries."""
    async def run():
        async with httpx.AsyncClient(base_url="https://api.yupay.uz", trust_env=False,
                                     follow_redirects=False, timeout=4.0,
                                     headers={"Authorization": "Bearer " + api_key,
                                              "Accept": "application/json", "Accept-Encoding": "identity"}) as client:
            return await _catalog(client)
    try:
        return await asyncio.wait_for(run(), timeout=12)
    except _Unavailable as exc:
        return unknown(str(exc))
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return unknown("timeout")
    except httpx.HTTPError:
        return unknown("network_error")
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        return unknown("invalid_response")
