"""Standalone ordinary signed FoxReload catalogue registration."""
from aiohttp import web

from core.permissions import Feature
from modules.foxreload_product_catalogue import browse_foxreload_products
from .gtd_catalogue import gtd_catalogue_enabled as foxreload_catalogue_enabled


def register_foxreload_catalogue(app, config, service, identity):
    if not foxreload_catalogue_enabled(config, service):
        return

    async def read(request):
        if not foxreload_catalogue_enabled(config, service):
            raise web.HTTPNotFound()
        actor = identity(request).telegram_id
        params = request.query
        if (len(params) != len(set(params)) or set(params) - {"shop", "category_id", "category_cursor", "product_cursor"}
                or "shop" not in params or request.can_read_body):
            raise ValueError("invalid_foxreload_catalogue_query")
        repo, perms, manager = service.repo, service.perms, service.plugin_manager
        secrets = manager.secrets

        def authorize():
            if (not foxreload_catalogue_enabled(config, service) or service.repo is not repo
                    or service.perms is not perms or service.plugin_manager is not manager
                    or manager.secrets is not secrets):
                raise web.HTTPNotFound()
            return perms.authorize(actor, Feature.PLUGINS, audit=False)

        result = await browse_foxreload_products(authorize(), secrets, shop=params["shop"],
            category_id=params.get("category_id"), category_cursor=params.get("category_cursor"),
            product_cursor=params.get("product_cursor"), reauthorize=authorize, clock=repo.clock)
        return web.json_response(result)

    app.router.add_get("/api/plugins/catalogue/foxreload/products", read, allow_head=False)
