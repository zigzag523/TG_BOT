"""Read-only Steam.ru game gifts and activation keys on a scoped credential.

Provider edition strings are not Steam package IDs. Return separate reference
prices; never create a purchase or infer compatibility with another vendor.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import OrderedDict, deque
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal

import httpx

from core.secret_store import SecretStoreError
from modules.partner_catalogs import _SteamAuth, scoped_key
from plugins.g2bulk_steam import CatalogError, _check, _identifier, _name, _query

_URL = "https://api.steam.ru/api/reseller/v1/catalog/"


def _game(row):
    _check(isinstance(row, dict))
    return dict(appid=_identifier(row.get("app_id")), name=_name(row.get("name")), available=None)


def _country_list(countries):
    _check(isinstance(countries, list) and len(countries) <= 256
           and all(type(country) is str and re.fullmatch(r"[A-Z]{2}", country) for country in countries)
           and len(set(countries)) == len(countries))
    return countries


def _normalize(body, appid, params, family="gifts"):
    _check(isinstance(body, dict) and body.get("ok") is True and not body.get("error"))
    data = body.get("data")
    _check(isinstance(data, dict))
    if appid is None:
        rows = data.get("games")
        page, limit = params["page"], params["per_page"]
        pages, total = data.get("total_pages"), data.get("total")
        _check(isinstance(rows, list) and len(rows) <= limit
               and type(data.get("page")) is int and data["page"] == page
               and type(data.get("per_page")) is int and data["per_page"] == limit
               and type(pages) is int and 0 <= pages <= 1_000_000
               and type(total) is int and total >= len(rows))
        games = [_game(row) for row in rows]
        _check(len({row["appid"] for row in games}) == len(games))
        return dict(provider="steamru", family=family, page=page, limit=limit, has_more=page < pages, games=games)
    game = _game(data)
    _check(game["appid"] == appid and data.get("currency", "USD") == "USD")
    if family == "keys":
        variants = data.get("variants")
        _check(isinstance(variants, list) and len(variants) <= 300)
        parsed = {}
        for row in variants:
            _check(isinstance(row, dict) and row.get("currency", "USD") == "USD"
                   and _identifier(row.get("app_id")) == appid)
            option = _identifier(row.get("option_id"))
            kind, platform, region = row.get("content_kind"), row.get("platform"), row.get("region")
            price, stock = row.get("price_usd"), row.get("stock")
            low, high = row.get("min_quantity"), row.get("max_quantity")
            _check(option not in parsed and kind in ("game", "edition", "dlc")
                   and isinstance(platform, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", platform)
                   and isinstance(region, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", region)
                   and type(price) in (int, Decimal) and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", str(price))
                   and price > 0 and type(stock) is int and stock >= 0
                   and type(low) is int and type(high) is int and 1 <= low
                   and (high >= low or (stock == 0 and high == 0)))
            countries = _country_list(row.get("countries"))
            excluded = row.get("excluded_countries")
            if excluded is not None:
                excluded = _country_list(excluded)
                # Explicit package exclusions take precedence over a broad country list.
                countries = [country for country in countries if country not in excluded]
            parsed[option] = dict(option_id=option, name=_name(row.get("name")), content_kind=kind,
                                  platform=platform, region=region, countries=countries,
                                  excluded_countries=excluded, stock=stock, min_quantity=low,
                                  max_quantity=high, indicative_price=str(price))
        return dict(provider="steamru", family="keys", game=game, prices_checked_at=None,
                    variants=list(parsed.values()), currency="USD", orderable=False)
    editions = data.get("editions")
    _check(isinstance(editions, list) and len(editions) <= 100)
    parsed = {}
    for edition in editions:
        _check(isinstance(edition, dict) and edition.get("currency", "USD") == "USD")
        code = edition.get("edition")
        _check(isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", code) and code not in parsed)
        regions = edition.get("regions")
        _check(isinstance(regions, list) and len(regions) <= 256)
        prices = {}
        for row in regions:
            _check(isinstance(row, dict) and row.get("currency", "USD") == "USD")
            region, countries, price = row.get("code"), row.get("countries"), row.get("price_usd")
            _check(isinstance(region, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", region) and region not in prices
                   and isinstance(countries, list) and len(countries) <= 256
                   and all(type(country) is str and re.fullmatch(r"[A-Z]{2}", country) for country in countries)
                   and len(set(countries)) == len(countries) and type(price) in (int, Decimal)
                   and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", str(price)) and price > 0)
            prices[region] = dict(region=region, countries=countries, indicative_price=str(price))
        parsed[code] = dict(edition_id=code, name=_name(edition.get("name")), regions=list(prices.values()))
    return dict(provider="steamru", family="gifts", game=game, prices_checked_at=None,
                editions=list(parsed.values()), currency="USD", orderable=False)


class SteamRuGifts:
    """One cache per manager; entries tied to shop, actor and credential revision."""
    def __init__(self, secrets, *, transport=None, clock=time.monotonic):
        self.secrets, self.transport, self.clock = secrets, transport, clock
        self.cache, self.requests, self.inflight = OrderedDict(), deque(), set()
        self.blocked_until = {}

    async def execute(self, ctx, action, values, *, family="gifts"):
        if family not in ("gifts", "keys"):
            raise ValueError("invalid_family")
        if ctx.team_role is not None:
            raise PermissionError("owner_required")
        if values.get("shop") != str(ctx.scope.connection_id or 0):
            raise ValueError("shop_changed")
        appid, params = _query(action, {k: v for k, v in values.items() if k != "shop"})
        if appid is None:
            params["per_page"] = params.pop("limit")
        plugin_key = scoped_key(ctx.scope, "steamru")
        connection = ctx.scope.get_plugin_connection(plugin_key)
        if not connection or connection.get("status") != "active":
            raise CatalogError(409)
        revision = connection["secret_ref"]
        key = (ctx.telegram_id, ctx.user_id, ctx.scope.connection_id, revision, family, appid, tuple(params.items()))
        now = self.clock()
        if key in self.cache:
            expiry, value = self.cache[key]
            if now < expiry:
                return deepcopy(value)
            self.cache.pop(key)
        while self.requests and now - self.requests[0][0] >= 60:
            self.requests.popleft()
        self.blocked_until = {ref: until for ref, until in self.blocked_until.items() if until > now}
        if revision in self.blocked_until:
            raise CatalogError(429, math.ceil(self.blocked_until[revision] - now))
        if (len(self.requests) >= 60 or sum(ref == revision or actor == ctx.telegram_id
                                           for _, ref, actor in self.requests) >= 12
                or len(self.inflight) >= 4 or key in self.inflight):
            raise CatalogError(429)
        self.requests.append((now, revision, ctx.telegram_id))
        self.inflight.add(key)
        try:
            credentials = json.loads(self.secrets.get(revision, ctx.user_id))
            if (not isinstance(credentials, list) or len(credentials) != 2 or
                    any(not isinstance(part, str) or not 8 <= len(part) <= 512 or
                        not part.isascii() or not part.isprintable() or " " in part for part in credentials)):
                raise CatalogError(409)
            async with asyncio.timeout(8):
                body = await self._read(credentials, revision, appid, params, family)
            result = _normalize(body, appid, params, family)
            result["fetched_at"] = datetime.now(timezone.utc).isoformat()
            # The provider does not report time of pricing, only our observation.
            if any(part in json.dumps(result, ensure_ascii=False) for part in credentials):
                raise CatalogError()
            if ctx.scope.get_plugin_connection(plugin_key) != connection:
                raise CatalogError(409)
        except SecretStoreError:
            raise CatalogError(409) from None
        except (httpx.HTTPError, TimeoutError, ValueError, RecursionError, ArithmeticError):
            raise CatalogError() from None
        finally:
            self.inflight.discard(key)
        if len(self.cache) >= 64:
            self.cache.popitem(last=False)
        self.cache[key] = (self.clock() + 120, result)
        return deepcopy(result)

    async def _read(self, credentials, revision, appid, params, family):
        fixed = _URL + family
        url = fixed if appid is None else f"{fixed}/{appid}"
        async with httpx.AsyncClient(auth=_SteamAuth(*credentials), transport=self.transport, timeout=5,
                                     follow_redirects=False, trust_env=False,
                                     headers={"Accept-Encoding": "identity"}) as client:
            async with client.stream("GET", url, params=params) as response:
                if response.status_code == 429:
                    retry = response.headers.get("Retry-After", "")
                    delay = max(1, int(retry)) if re.fullmatch("[0-9]{1,6}", retry) else 60
                    self.blocked_until[revision] = max(self.blocked_until.get(revision, 0), self.clock() + delay)
                    raise CatalogError(429, delay)
                if response.status_code in (401, 403):
                    raise CatalogError(response.status_code)
                if response.status_code == 404 and appid is not None:
                    raise CatalogError(404)
                _check(response.status_code == 200 and response.headers.get("content-encoding", "identity") == "identity")
                payload = bytearray()
                async for chunk in response.aiter_bytes():
                    _check(len(payload) + len(chunk) <= 262144)
                    payload.extend(chunk)
                return json.loads(payload, parse_float=Decimal)
