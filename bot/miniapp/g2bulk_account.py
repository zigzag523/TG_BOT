"""Standalone signed G2Bulk account API. No shared registration yet, no purchase."""
from aiohttp import web

from modules.g2bulk_account import G2BulkAccount


def g2bulk_account_enabled(config,service):
    perms,repo=getattr(service,"perms",None),getattr(service,"repo",None)
    manager=getattr(service,"plugin_manager",None)
    return (config.mock_mode is False and getattr(perms,"config",None) is config
            and repo is not None and getattr(perms,"repo",None) is repo
            and getattr(manager,"repo",None) is repo and getattr(manager,"secrets",None) is not None)


def register_g2bulk_account(app,config,service,identity,check_write_origin,json_body):
    if not g2bulk_account_enabled(config,service):
        return

    def manager():
        if not g2bulk_account_enabled(config,service):
            raise web.HTTPNotFound()
        perms,plugin=service.perms,service.plugin_manager
        secrets=plugin.secrets
        def guard():
            if (not g2bulk_account_enabled(config,service) or service.perms is not perms
                    or service.plugin_manager is not plugin or plugin.secrets is not secrets):
                raise web.HTTPNotFound()
        return G2BulkAccount(config,perms,secrets,context_guard=guard)

    def get_query(request,names):
        query=request.query
        if len(query)!=len(set(query)) or set(query)!=names or request.can_read_body:
            raise ValueError("invalid_g2bulk_query")
        return query

    async def status(request):
        actor=identity(request).telegram_id
        query=get_query(request,{"shop"})
        return web.json_response(manager().status(actor,query["shop"]))

    async def connect(request):
        actor=identity(request).telegram_id
        check_write_origin(request)
        if request.query:raise ValueError("invalid_g2bulk_query")
        body=await json_body(request,max_bytes=2048,unique_fields=True)
        if set(body)!={"shop","token"}:raise ValueError("invalid_g2bulk_connection")
        return web.json_response(await manager().connect(actor,body["shop"],body["token"]))

    async def profile(request):
        actor=identity(request).telegram_id
        query=get_query(request,{"shop"})
        return web.json_response(await manager().profile(actor,query["shop"]))

    async def preview(request):
        actor=identity(request).telegram_id
        query=get_query(request,{"shop","product_id","card_value","value_currency"})
        raw=query["product_id"]
        if not raw.isascii() or not raw.isdecimal() or not 1<=len(raw)<=16 or raw.startswith("0"):
            raise ValueError("invalid_product_id")
        return web.json_response(await manager().variable_preview(actor,query["shop"],product_id=int(raw),
            card_value=query["card_value"],value_currency=query["value_currency"]))

    root="/api/plugins/g2bulk/account"
    app.router.add_get(root+"/status",status,allow_head=False)
    app.router.add_post(root+"/connect",connect)
    app.router.add_get(root+"/profile",profile,allow_head=False)
    app.router.add_get(root+"/variable-preview",preview,allow_head=False)
