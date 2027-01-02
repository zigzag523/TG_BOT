"""Signed rule settings only. No enable, order, payment, or background operation."""
import asyncio
from aiohttp import web
from modules.auto_procurement_rule_setup import RuleSetup
from modules.auto_procurement_readiness import rule_readiness


def register_procurement_rule_setup(app,config,service,identity,check_write_origin,json_body):
    if config.mock_mode is not False:
        return
    def manager():
        perms=getattr(service,"perms",None);repo=getattr(service,"repo",None);conn=getattr(service,"connections",None)
        if (repo is None or conn is None or getattr(perms,"config",None) is not config
                or getattr(perms,"repo",None) is not repo or getattr(conn,"secrets",None) is None):
            raise web.HTTPServiceUnavailable(reason="Procurement context unavailable")
        return RuleSetup(perms,conn,conn.secrets)
    def list_handler(admin):
        async def listing(request):
            actor=identity(request).telegram_id
            if set(request.query)-{"cursor"} or len(request.query)>1:
                raise ValueError("invalid_rule_request")
            return web.json_response(await asyncio.to_thread(manager().list,actor,admin=admin,cursor=request.query.get("cursor")))
        return listing
    async def create(request):
        actor=identity(request).telegram_id;check_write_origin(request)
        if request.query:raise ValueError("invalid_rule_request")
        body=await json_body(request,max_bytes=2048,unique_fields=True)
        return web.json_response(await manager().create(actor,body))
    async def review(request):
        actor=identity(request).telegram_id;check_write_origin(request)
        if request.query:raise ValueError("invalid_rule_request")
        body=await json_body(request,max_bytes=1024,unique_fields=True)
        return web.json_response(await manager().review(actor,body))
    async def readiness(request):
        actor=identity(request).telegram_id
        if len(request.query)!=1 or set(request.query)!={"revision"} or request.can_read_body:
            raise ValueError("invalid_rule_request")
        return web.json_response(await rule_readiness(manager(),actor,request.match_info["rule_id"],request.query["revision"]))
    root="/api/procurement/rules"
    admin="/api/admin/procurement/rules"
    app.router.add_get(root,list_handler(False),allow_head=False)
    app.router.add_post(root,create)
    app.router.add_get(root+"/{rule_id}/readiness",readiness,allow_head=False)
    app.router.add_get(admin,list_handler(True),allow_head=False)
    app.router.add_post(admin+"/review",review)
