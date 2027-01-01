"""Signed normal Mini App preview only; intentionally no checkout submit."""
import asyncio
from aiohttp import web
from modules.yupay_checkout_preview import checkout_preview, PreviewCache


def register_checkout_preview(app,config,service,identity,check_write_origin,json_body):
    if config.mock_mode is not False:
        return
    cache=PreviewCache()
    async def preview(request):
        actor=identity(request).telegram_id
        check_write_origin(request)
        if request.query:
            raise ValueError("unexpected_query")
        perms=getattr(service,"perms",None)
        repo=getattr(service,"repo",None)
        secrets=getattr(getattr(service,"connections",None),"secrets",None)
        if (repo is None or secrets is None or getattr(perms,"config",None) is not config
                or getattr(perms,"repo",None) is not repo):
            raise web.HTTPServiceUnavailable(reason="Procurement context unavailable")
        body=await json_body(request,max_bytes=2048,unique_fields=True)
        result=await asyncio.to_thread(checkout_preview,perms,secrets,actor,body,cache=cache)
        return web.json_response(result)
    app.router.add_post("/api/procurement/yupay/preview",preview)
