"""Explicit owner actions for supplier funding provenance. No payment or purchase."""
import asyncio
from dataclasses import fields

from aiohttp import web

from modules.yupay_operator_funding import FundingAttestation, OperatorFunding


def register_operator_funding(app, config, service, identity, check_write_origin, json_body):
    if config.mock_mode is not False:
        return
    def context():
        perms=getattr(service,"perms",None)
        repo=getattr(service,"repo",None)
        secrets=getattr(getattr(service,"connections",None),"secrets",None)
        if (repo is None or secrets is None or getattr(perms,"config",None) is not config
                or getattr(perms,"repo",None) is not repo):
            # Isolate an unavailable optional module from unrelated Mini App routes.
            # Never fall back to a different permission/configuration context.
            raise web.HTTPServiceUnavailable(reason="Operator context unavailable")
        return perms,secrets

    async def body_for_owner(request):
        actor = identity(request).telegram_id
        check_write_origin(request)
        perms,_=context()
        await asyncio.to_thread(perms.require_owner, actor)
        if request.query:
            raise ValueError("unexpected_query")
        return actor, await json_body(request, max_bytes=2048, unique_fields=True)

    def funding():
        perms,secrets=context()
        return OperatorFunding(perms,secrets)

    async def profile(request):
        actor, data = await body_for_owner(request)
        if data != {"action": "read_my_saved_yupay_operator_profile"}:
            raise ValueError("explicit_owner_action_required")
        return web.json_response(await asyncio.to_thread(funding().inspect, actor))

    async def attest(request):
        actor, data = await body_for_owner(request)
        names = {f.name for f in fields(FundingAttestation)}
        if set(data) != names | {"profile_observed_at", "profile_revision"}:
            raise ValueError("invalid_funding_terms")
        terms = FundingAttestation(**{k: data[k] for k in names})
        confirmation = (data["profile_observed_at"], data["profile_revision"])
        return web.json_response(await asyncio.to_thread(funding().attest, actor, terms,
                                                         profile_confirmation=confirmation))

    app.router.add_post("/api/admin/procurement/yupay/operator-profile", profile)
    app.router.add_post("/api/admin/procurement/yupay/funding-attest", attest)
