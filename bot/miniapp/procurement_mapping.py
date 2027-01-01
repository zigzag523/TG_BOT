"""Signed seller mapping requests and owner review; no rule enabling or spend."""
import asyncio
from aiohttp import web
from modules.auto_procurement_requests import MappingRequests


def register_procurement_mapping(app,config,service,identity,check_write_origin,json_body):
    if config.mock_mode is not False:
        return

    def manager():
        perms=getattr(service,"perms",None)
        repo=getattr(service,"repo",None)
        conn=getattr(service,"connections",None)
        if (repo is None or conn is None or getattr(perms,"config",None) is not config
                or getattr(perms,"repo",None) is not repo or getattr(conn,"secrets",None) is None):
            raise web.HTTPServiceUnavailable(reason="Procurement context unavailable")
        return MappingRequests(perms,conn,conn.secrets)

    def list_handler(admin):
        async def listing(request):
            actor=identity(request).telegram_id
            if set(request.query)-{"cursor"} or len(request.query)>1:
                raise ValueError("invalid_mapping_request")
            result=await asyncio.to_thread(manager().list,actor,admin=admin,cursor=request.query.get("cursor"))
            return web.json_response(result)
        return listing

    async def create(request):
        actor=identity(request).telegram_id
        check_write_origin(request)
        if request.query:
            raise ValueError("invalid_mapping_request")
        body=await json_body(request,max_bytes=4096,unique_fields=True)
        return web.json_response(await manager().create(actor,body))

    def decide_handler(kind):
        async def decide(request):
            actor=identity(request).telegram_id
            check_write_origin(request)
            if request.query:
                raise ValueError("invalid_mapping_request")
            body=await json_body(request,max_bytes=2048,unique_fields=True)
            return web.json_response(await manager().decide(actor,body,kind))
        return decide

    def revoke_handler(admin):
        async def revoke(request):
            actor=identity(request).telegram_id
            check_write_origin(request)
            if request.query:
                raise ValueError("invalid_mapping_request")
            body=await json_body(request,max_bytes=1024,unique_fields=True)
            return web.json_response(await asyncio.to_thread(manager().revoke,actor,body,admin=admin))
        return revoke

    root="/api/procurement/mapping-requests"
    admin_root="/api/admin/procurement/mapping-requests"
    app.router.add_get(root,list_handler(False),allow_head=False)
    app.router.add_post(root,create)
    app.router.add_post(root+"/withdraw",decide_handler("withdraw"))
    app.router.add_post(root+"/revoke",revoke_handler(False))
    app.router.add_get(admin_root,list_handler(True),allow_head=False)
    app.router.add_post(admin_root+"/approve",decide_handler("approve"))
    app.router.add_post(admin_root+"/decline",decide_handler("decline"))
    app.router.add_post(admin_root+"/revoke",revoke_handler(True))
