"""Signed, explicit, read-only diagnostic for a seller's exact own deal."""
from dataclasses import asdict
from uuid import UUID

from aiohttp import web

from modules.auto_procurement_identity import IdentityMappings
from core.connections import ClientForbidden, ClientTransientError


def _uuid(value):
    try:
        return type(value) is str and str(UUID(value))==value
    except (ValueError,TypeError,AttributeError):
        return False


def register_procurement_evidence(app,config,service,identity,check_write_origin,json_body):
    if config.mock_mode is not False:
        return

    async def payment(request):
        actor=identity(request).telegram_id
        check_write_origin(request)
        body=await json_body(request,max_bytes=1024,unique_fields=True)
        if (request.query or set(body) not in ({"shop","deal_id"},{"shop","deal_id","item_id"})
                or type(body["shop"]) is not int or not 0<body["shop"]<2**53
                or not _uuid(body["deal_id"]) or ("item_id" in body and not _uuid(body["item_id"]))):
            raise ValueError("invalid_paid_evidence")
        perms=getattr(service,"perms",None)
        repo=getattr(service,"repo",None)
        connections=getattr(service,"connections",None)
        if (repo is None or connections is None or getattr(perms,"config",None) is not config
                or getattr(perms,"repo",None) is not repo or getattr(connections,"secrets",None) is None):
            raise web.HTTPServiceUnavailable(reason="Procurement context unavailable")
        try:
            report=await IdentityMappings(perms,connections,connections.secrets).read_paid_evidence(
                actor,body["shop"],body["deal_id"],body.get("item_id"))
        except ClientForbidden:
            raise
        except (ClientTransientError,TimeoutError):
            return web.json_response({"error":"paid_evidence_deal_unavailable",
                "message":"Playerok не ответил на запрос сделки. Повторите позже."},status=502)
        except ValueError as error:
            if str(error) in {"paid_evidence_scope","paid_evidence_scope_changed","listing_shop_changed",
                              "listing_connection_unverified","seller_owner_required","paid_evidence_unavailable"}:
                return web.json_response({"error":"paid_evidence_scope_unverified",
                    "message":"Не удалось подтвердить доступ к собственной сделке в активном магазине."},status=400)
            raise
        # Only the field-presence report, no raw values or permission to spend.
        return web.json_response(asdict(report))

    app.router.add_post("/api/procurement/evidence/payment",payment)
