"""Read-only Mini App account for the signed seller's selected store."""
import asyncio

from aiohttp import web


def register_procurement_balance(app, service, identity):
    async def balance(request):
        ctx = service.perms.authorize_basic(identity(request).telegram_id)
        if ctx.team_role is not None:
            raise PermissionError("Баланс закупок доступен только владельцу магазина.")
        if request.query:
            if len(request.query) != 1 or "connection_id" not in request.query:
                raise ValueError("invalid_parameters")
            if request.query["connection_id"] != str(ctx.scope.connection_id):
                raise PermissionError("Выберите активный магазин.")
        return web.json_response(await asyncio.to_thread(ctx.scope.procurement_balance))

    app.router.add_get("/api/procurement/balance", balance, allow_head=False)
