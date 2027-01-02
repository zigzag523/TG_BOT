"""Public Steam game gifts. No credentials, order actions or wallet cards."""
import asyncio
import json
import math
import re
import time
from collections import OrderedDict, deque
from copy import deepcopy
from datetime import datetime
from decimal import Decimal

import httpx

from core.permissions import UserContext
from plugins.contracts import ProviderPlugin

_URL = "https://api.g2bulk.com/v1/steam/games"
_MAX_ID = 2**32 - 1


class CatalogError(Exception):
    def __init__(self, status=502, retry_after=None):
        self.status = status
        self.retry_after = retry_after


def _number(value, maximum):
    if not isinstance(value, str) or not re.fullmatch("[1-9][0-9]{0,9}", value) or int(value) > maximum:
        raise ValueError("invalid_parameter")
    return int(value)


def _query(action, values):
    if action == "detail" and set(values) == {"appid"}:
        return _number(values["appid"], _MAX_ID), {}
    if action != "search" or set(values) - {"search", "page", "limit"}:
        raise ValueError("invalid_action_or_query")
    params = {"page": _number(values.get("page", "1"), 1000),
              "limit": _number(values.get("limit", "24"), 48)}
    if "search" in values:
        term = values["search"]
        if (not isinstance(term, str) or not term.strip() or not term.isprintable()
                or not re.fullmatch(r"[\w .,'’&+!()™®:–-]{1,80}", term)
                or re.search(r"\w\.[a-z]{2,}(?:\s|$)|^[a-z]+:(?! )", term.strip(), re.I)):
            raise ValueError("invalid_search")
        if term.strip().isdecimal():
            _number(term.strip(), _MAX_ID)
        params["search"] = term.strip()
    return None, params


def _check(condition):
    if not condition:
        raise CatalogError()


def _name(value):
    _check(isinstance(value, str) and value.isprintable() and 0 < len(value.strip()) <= 256)
    return value.strip()


def _identifier(value):
    _check(type(value) is int and 0 < value <= _MAX_ID)
    return value


def _game(row):
    _check(isinstance(row, dict))
    available = row.get("available")
    _check(available is None or type(available) is bool)
    return dict(appid=_identifier(row.get("appid")), name=_name(row.get("name")), available=available)


def _normalize(data, appid, params):
    _check(isinstance(data, dict) and data.get("success") is True and not data.get("error"))
    if appid is None:
        games = data.get("games")
        _check(isinstance(games, list) and len(games) <= params["limit"]
               and type(data.get("has_more")) is bool)
        for key in ("page", "limit"):
            _check(type(data.get(key)) is int and data[key] == params[key])
        parsed = [_game(game) for game in games]
        _check(len({game["appid"] for game in parsed}) == len(parsed))
        return dict(page=data["page"], limit=data["limit"], has_more=data["has_more"], games=parsed)

    game = _game(data.get("game"))
    # G2Bulk payment-methods states that all prices and the wallet are in USD.
    # An explicitly contradictory denomination cannot be safely normalized.
    _check(game["appid"] == appid and data.get("currency", "USD") == "USD"
           and data["game"].get("currency", "USD") == "USD")
    checked = data.get("prices_checked_at")
    if checked is not None:
        _check(isinstance(checked, str) and len(checked) <= 40 and "T" in checked
               and datetime.fromisoformat(checked.replace("Z", "+00:00")).tzinfo is not None)
    editions = data.get("editions")
    _check(isinstance(editions, list) and len(editions) <= 100)
    packages = {}
    for edition in editions:
        _check(isinstance(edition, dict) and edition.get("currency", "USD") == "USD")
        sub = _identifier(edition.get("sub_id"))
        regions = edition.get("regions")
        _check(sub not in packages and isinstance(regions, list) and len(regions) <= 256)
        prices = {}
        for row in regions:
            _check(isinstance(row, dict) and row.get("currency", "USD") == "USD")
            region = row.get("region")
            price = row.get("price")
            _check(isinstance(region, str) and re.fullmatch("[A-Za-z0-9_-]{1,32}", region)
                   and region not in prices and type(price) in (int, Decimal)
                   and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", str(price)) and price > 0)
            prices[region] = dict(region=region, indicative_price=str(price))
        packages[sub] = dict(sub_id=sub, name=_name(edition.get("name")), regions=list(prices.values()))
    return dict(game=game, prices_checked_at=checked, editions=list(packages.values()),
                currency="USD", orderable=False)


class SteamGifts(ProviderPlugin):
    key = "g2bulk_steam_gifts"
    title = "G2Bulk Steam Gifts"

    def __init__(self, *, transport=None, clock=time.monotonic):
        self.transport = transport
        self.clock = clock
        self.cache = OrderedDict()
        self.requests = deque()
        self.inflight = set()
        self.blocked_until = 0

    async def health(self, ctx: UserContext) -> dict:
        return {"public_catalog": True, "credentials_required": False}

    async def execute(self, ctx: UserContext, action: str, payload: dict, operation_key: str) -> dict:
        appid, params = _query(action, payload)
        key = (ctx.telegram_id, ctx.scope.user_id, ctx.scope.connection_id, appid, tuple(params.items()))
        now = self.clock()
        if key in self.cache:
            expiry, value = self.cache[key]
            if now < expiry:
                return deepcopy(value)
            del self.cache[key]
        while self.requests and now - self.requests[0][0] >= 60:
            self.requests.popleft()
        if now < self.blocked_until:
            raise CatalogError(429, math.ceil(self.blocked_until - now))
        if (len(self.requests) >= 60 or sum(actor == ctx.telegram_id for _, actor in self.requests) >= 12
                or len(self.inflight) >= 4 or key in self.inflight):
            raise CatalogError(429)
        self.requests.append((now, ctx.telegram_id))
        self.inflight.add(key)
        try:
            async with asyncio.timeout(8):
                data = await self._read(appid, params)
            result = _normalize(data, appid, params)
        except (httpx.HTTPError, TimeoutError, ValueError, RecursionError, ArithmeticError):
            raise CatalogError() from None
        finally:
            self.inflight.discard(key)
        if len(self.cache) >= 64:
            self.cache.popitem(last=False)
        self.cache[key] = (self.clock() + 120, result)
        return deepcopy(result)

    async def _read(self, appid, params):
        url = _URL if appid is None else f"{_URL}/{appid}"
        async with httpx.AsyncClient(transport=self.transport, timeout=5, follow_redirects=False,
                                     trust_env=False, headers={"Accept-Encoding": "identity"}) as client:
            async with client.stream("GET", url, params=params) as response:
                if response.status_code == 429:
                    retry = response.headers.get("Retry-After", "")
                    delay = max(1, int(retry)) if re.fullmatch("[0-9]{1,6}", retry) else 60
                    self.blocked_until = max(self.blocked_until, self.clock() + delay)
                    raise CatalogError(429, delay)
                if response.status_code == 404 and appid is not None:
                    raise CatalogError(404)
                _check(response.status_code == 200 and response.headers.get("content-encoding", "identity") == "identity")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    _check(len(body) + len(chunk) <= 262144)
                    body.extend(chunk)
                return json.loads(body, parse_float=Decimal)
