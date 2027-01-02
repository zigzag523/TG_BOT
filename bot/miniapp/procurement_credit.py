"""Opt-in signed endpoint for a system owner's explicit receipt attestation."""
import asyncio

from aiohttp import web

from database.procurement_credit import CreditConflict, record_manual_credit


def register_manual_credit(app, config, service, identity, check_write_origin, json_body):
    if service.perms.config is not config or service.perms.repo is not service.repo:
        raise RuntimeError("Mismatched administrative context")

    async def credit(request):
        actor = identity(request).telegram_id
        service.perms.require_owner(actor)
        check_write_origin(request)
        if request.query:
            raise ValueError("unexpected_query")
        data = await json_body(request, max_bytes=1024, unique_fields=True)
        try:
            result = await asyncio.to_thread(record_manual_credit, service.perms, actor, data)
        except CreditConflict:
            return web.json_response({"error": "credit_conflict"}, status=409)
        return web.json_response(result)

    app.router.add_post("/api/admin/procurement/credit", credit)
