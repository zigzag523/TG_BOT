"""Optional public read-only metadata from https://g2bulk.com/docs/game-top-up/get-game-fields."""
import asyncio
from contextvars import ContextVar
import json
import re

import httpx

catalog_deadline: ContextVar[float | None] = ContextVar("g2bulk_catalog_deadline", default=None)
_SAVE_RESERVE = 1.0


def verified_fields(info):
    """Also validate cached snapshots before exposing supplier text."""
    if not isinstance(info, dict):
        return None
    fields, notes = info.get("fields"), info.get("notes")
    if (not isinstance(fields, list) or not 1 <= len(fields) <= 3
            or not all(key in ("userid", "serverid", "charname") for key in fields)
            or len(set(fields)) != len(fields)
            or not isinstance(notes, str) or len(notes) > 240
            or not re.fullmatch(r"[\w .,;:()'’!?&/–—-]*", notes)
            or re.search(r"//|\w\.\w|\b(?:token|password|secret|bearer|api[_ -]?key)\b", notes, re.I)):
        return None
    return {"fields": list(fields), "notes": notes.strip()}


async def enrich_topups(games, transport=None):
    # One shared deadline. No retries, no requests for vouchers or empty catalogues.
    targets = [game for game in games if game["catalogues"]][:5]
    now = asyncio.get_running_loop().time()
    deadline = catalog_deadline.get()
    until = now + 3 if deadline is None else min(now + 3, deadline - _SAVE_RESERVE)
    if not targets or until <= now:
        return
    try:
        async with asyncio.timeout_at(until), httpx.AsyncClient(
                transport=transport, timeout=1.0, trust_env=False, follow_redirects=False,
                headers={"Accept-Encoding": "identity"}) as client:
            for game in targets:
                try:
                    client.cookies.clear()
                    async with client.stream("POST", "https://api.g2bulk.com/v1/games/fields",
                                             json={"game": game["code"]}) as response:
                        if response.status_code == 429:
                            break
                        if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                            continue
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(body) + len(chunk) > 8192:
                                break
                            body.extend(chunk)
                        else:
                            data = json.loads(body)
                            if (isinstance(data, dict) and data.get("code") == "200"
                                    and data.get("success", True) is True and not data.get("error")
                                    and data.get("game", game["code"]) == game["code"]):
                                game["topup_info"] = verified_fields(data.get("info"))
                except (httpx.HTTPError, ValueError, RecursionError):
                    continue
    except (TimeoutError, httpx.HTTPError):
        return
