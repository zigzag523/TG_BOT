"""Signed normal Mini App quote, consent, recovery and explicitly gated checkout."""
import asyncio
from aiohttp import web
from modules.yupay_checkout_preview import checkout_preview, PreviewCache, prepare_consented_checkout
from modules.yupay_manual_purchase import ManualPurchase
from modules.yupay_checkout_orders import action, list_orders, order_status
from modules.yupay_paid_order_history import list_paid_voucher_orders, reconcile_paid_voucher_order
from modules.yupay_paid_voucher import PaidVoucherReceipts
from core.permissions import AccessDenied


def register_checkout_preview(app,config,service,identity,check_write_origin,json_body):
    if config.mock_mode is not False:
        return
    cache=PreviewCache()
    def context():
        perms=getattr(service,"perms",None)
        repo=getattr(service,"repo",None)
        secrets=getattr(getattr(service,"connections",None),"secrets",None)
        if (repo is None or secrets is None or getattr(perms,"config",None) is not config
                or getattr(perms,"repo",None) is not repo):
            raise web.HTTPServiceUnavailable(reason="Procurement context unavailable")
        return perms,secrets

    async def preview(request):
        actor=identity(request).telegram_id
        check_write_origin(request)
        if request.query:
            raise ValueError("unexpected_query")
        perms,secrets=context()
        body=await json_body(request,max_bytes=2048,unique_fields=True)
        result=await asyncio.to_thread(checkout_preview,perms,secrets,actor,body,cache=cache)
        return web.json_response(result)
    app.router.add_post("/api/procurement/yupay/preview",preview)


    async def safe_call(fn,*args,**kwargs):
        try:
            return await asyncio.to_thread(fn,*args,**kwargs)
        except (AccessDenied,PermissionError):
            raise PermissionError("Действие недоступно этому аккаунту или закупки отключены.") from None
        except ValueError as error:
            # Never serialize provider responses, credential references or code.
            if str(error)=="checkout_capacity":
                raise web.HTTPTooManyRequests(reason="Checkout preparation limit; try later") from None
            raise ValueError("checkout_unavailable") from None
        except Exception:
            raise web.HTTPBadGateway(reason="Checkout unavailable; check order history") from None

    async def prepare(request):
        actor=identity(request).telegram_id
        check_write_origin(request)
        if request.query:
            raise ValueError("unexpected_query")
        perms,secrets=context()
        body=await json_body(request,max_bytes=2048,unique_fields=True)
        result=await safe_call(prepare_consented_checkout,perms,secrets,actor,body,
                               cache=cache,purchase_factory=ManualPurchase)
        return web.json_response(result)

    async def history(request):
        actor=identity(request).telegram_id
        if len(request.query)>1 or any(key!="cursor" for key in request.query):
            raise ValueError("unexpected_query")
        admin=request.path.startswith("/api/admin/")
        result=await safe_call(list_orders,ManualPurchase(*context()),actor,admin=admin,cursor=request.query.get("cursor"))
        return web.json_response(result)

    async def paid_history(request):
        actor=identity(request).telegram_id
        if len(request.query)>1 or any(key!="cursor" for key in request.query) or request.can_read_body:
            raise ValueError("unexpected_query")
        admin=request.path.startswith("/api/admin/")
        perms,_=context()
        result=await safe_call(list_paid_voucher_orders,perms,actor,admin=admin,cursor=request.query.get("cursor"))
        return web.json_response(result)

    async def paid_recovery(request):
        actor=identity(request).telegram_id
        check_write_origin(request)
        if request.query:
            raise ValueError("unexpected_query")
        body=await json_body(request,max_bytes=512,unique_fields=True)
        result=await safe_call(reconcile_paid_voucher_order,PaidVoucherReceipts(*context()),actor,body)
        return web.json_response(result)

    async def status(request):
        actor=identity(request).telegram_id
        if request.query:
            raise ValueError("unexpected_query")
        result=await safe_call(order_status,ManualPurchase(*context()),actor,request.match_info["order_id"])
        return web.json_response(result)

    async def run_action(request):
        actor=identity(request).telegram_id
        check_write_origin(request)
        if request.query:
            raise ValueError("unexpected_query")
        kind=request.path.rsplit("/",1)[-1]
        body=await json_body(request,max_bytes=2048,unique_fields=True)
        if kind=="review":
            await safe_call(context()[0].require_owner,actor)
        result=await safe_call(action,ManualPurchase(*context()),actor,kind,body)
        return web.json_response(result)

    app.router.add_post("/api/procurement/yupay/orders/prepare",prepare)
    app.router.add_get("/api/procurement/yupay/orders",history,allow_head=False)
    app.router.add_get("/api/admin/procurement/yupay/orders",history,allow_head=False)
    app.router.add_get("/api/procurement/yupay/paid-orders",paid_history,allow_head=False)
    app.router.add_get("/api/admin/procurement/yupay/paid-orders",paid_history,allow_head=False)
    app.router.add_post("/api/procurement/yupay/paid-orders/reconcile",paid_recovery)
    for kind in ("submit","reconcile","reveal"):
        app.router.add_post("/api/procurement/yupay/orders/"+kind,run_action)
    app.router.add_post("/api/admin/procurement/yupay/orders/review",run_action)
    app.router.add_get("/api/procurement/yupay/orders/{order_id}",status,allow_head=False)
