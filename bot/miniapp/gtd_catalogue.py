"""Signed GTD giftcard catalogue access; provider reads only."""
import re

import httpx
from aiohttp import web

from core.permissions import Feature
from modules.gtd_giftcards import browse_gtd_giftcards


def register_gtd_catalogue(app, service, identity):
    async def read(request):
        actor = identity(request).telegram_id
        params = request.query
        if (len(params) != len(set(params)) or set(params) - {"shop", "page", "search", "product_id"}
                or "shop" not in params or request.can_read_body):
            raise ValueError("invalid_gtd_catalogue_query")
        shop, page = params["shop"], params.get("page", "1")
        search, product = params.get("search", ""), params.get("product_id")
        if (not re.fullmatch(r"[1-9][0-9]{0,15}", shop) or not re.fullmatch(r"[1-9][0-9]{0,3}", page)
                or int(page) > 1000 or len(search) > 150 or search and not search.isprintable()
                or product is not None and not re.fullmatch(r"[a-f0-9]{24}", product)):
            raise ValueError("invalid_gtd_catalogue_query")
        repo, perms = getattr(service, "repo", None), getattr(service, "perms", None)
        manager = getattr(service, "plugin_manager", None)
        if (repo is None or getattr(perms, "repo", None) is not repo
                or getattr(manager, "repo", None) is not repo or getattr(manager, "secrets", None) is None):
            raise web.HTTPServiceUnavailable(reason="GTD catalogue unavailable")

        def authorize():
            return perms.authorize(actor, Feature.PLUGINS, audit=False)

        result = await browse_gtd_giftcards(authorize(), manager.secrets, shop=shop,
            page=int(page), search=search, product_id=product, reauthorize=authorize,
            client_factory=httpx.AsyncClient, clock=repo.clock)
        return web.json_response(result)

    app.router.add_get("/api/plugins/catalogue/gtd/giftcards", read, allow_head=False)
