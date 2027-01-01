"""Signed read-only connected catalogue adapter; no provider or secret access."""
import asyncio
import re

from aiohttp import web

from core.permissions import Feature
from modules.connected_catalogue import connected_catalogue


def register_connected_catalogue(app, service, identity):
    async def read(request):
        actor = identity(request).telegram_id
        params = request.query
        if (len(params) != len(set(params))
                or set(params) - {"shop", "game", "status", "search", "page"}
                or not {"shop", "game"} <= set(params)
                or request.can_read_body):
            raise ValueError("invalid_connected_catalogue_query")
        shop, game = params["shop"], params["game"]
        status, search, page = params.get("status", "all"), params.get("search", ""), params.get("page", "1")
        if (not re.fullmatch(r"[1-9][0-9]{0,15}", shop) or not 1 <= len(game) <= 64
                or not re.fullmatch(r"[1-9][0-9]{0,2}", page) or len(search) > 100):
            raise ValueError("invalid_connected_catalogue_query")
        perms, repo = getattr(service, "perms", None), getattr(service, "repo", None)
        if repo is None or getattr(perms, "repo", None) is not repo:
            raise web.HTTPServiceUnavailable(reason="Connected catalogue unavailable")
        def authorize():
            return perms.authorize(actor, Feature.PLUGINS, audit=False)
        def read_snapshot():
            return connected_catalogue(authorize(), shop=shop, game=game, status=status,
                                       search=search, page=int(page), reauthorize=authorize, now=repo.clock())
        return web.json_response(await asyncio.to_thread(read_snapshot))

    app.router.add_get("/api/plugins/catalogue/connected", read, allow_head=False)
