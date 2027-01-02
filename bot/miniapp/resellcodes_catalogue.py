"""Signed ReSellCodes giftcard catalogue access; provider reads only."""
import re

from aiohttp import web

from core.permissions import Feature
from modules.resellcodes_giftcard_catalogue import browse_resellcodes_giftcards


from .gtd_catalogue import gtd_catalogue_enabled as resellcodes_catalogue_enabled


def register_resellcodes_catalogue(app, config, service, identity):
    if not resellcodes_catalogue_enabled(config, service):
        return

    async def read(request):
        if not resellcodes_catalogue_enabled(config, service):
            raise web.HTTPNotFound()
        actor = identity(request).telegram_id
        params = request.query
        if (len(params) != len(set(params)) or set(params) - {"shop", "page", "search", "product_id"}
                or "shop" not in params or request.can_read_body):
            raise ValueError("invalid_resellcodes_catalogue_query")
        shop, page = params["shop"], params.get("page", "1")
        search, product = params.get("search", ""), params.get("product_id")
        if (not re.fullmatch(r"[1-9][0-9]{0,15}", shop) or not re.fullmatch(r"[1-9][0-9]{0,3}", page)
                or int(page) > 30 or len(search) > 120 or search and not search.isprintable()
                or product is not None and (not re.fullmatch(r"[a-zA-Z0-9_.-]{1,120}", product) or ".." in product)):
            raise ValueError("invalid_resellcodes_catalogue_query")
        repo, perms = getattr(service, "repo", None), getattr(service, "perms", None)
        manager = getattr(service, "plugin_manager", None)
        if (repo is None or getattr(perms, "repo", None) is not repo
                or getattr(manager, "repo", None) is not repo or getattr(manager, "secrets", None) is None):
            raise web.HTTPServiceUnavailable(reason="ReSellCodes catalogue unavailable")

        def authorize():
            if not resellcodes_catalogue_enabled(config, service) or service.perms is not perms or service.plugin_manager is not manager:
                raise web.HTTPNotFound()
            return perms.authorize(actor, Feature.PLUGINS, audit=False)

        result = await browse_resellcodes_giftcards(authorize(), manager.secrets, shop=shop,
            page=int(page), search=search, product_id=product, reauthorize=authorize,
            clock=repo.clock)
        return web.json_response(result)

    app.router.add_get("/api/plugins/catalogue/resellcodes/giftcards", read, allow_head=False)
