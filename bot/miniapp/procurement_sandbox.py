"""Signed owner-only auto procurement endpoints mounted only by the isolated demo."""
from __future__ import annotations

from dataclasses import asdict

from aiohttp import web

from core.identifiers import is_uuid
from playerok.mock_auto import AutoDemo, DEAL_PREFIX, fixture, make_rule

PREFIX = "/api/procurement/mock/auto"


def fields(data, required, optional=()):
    if set(data) - set(required) - set(optional) or not set(required) <= set(data):
        raise ValueError("bad_demo_parameters")


def register_auto_demo(app, config, service, identity, check_write_origin, json_body):
    listener = getattr(service, "listeners", None)
    demo = getattr(listener, "procurement_sandbox", None)
    if (config.mock_mode is not True or type(demo) is not AutoDemo or demo.perms.config is not config
            or service.perms is not demo.perms or service.connections is not demo.connections
            or listener.connections is not demo.connections or listener.perms is not demo.perms):
        return

    async def dispatch(request: web.Request):
        name = request.path.rsplit("/", 1)[-1]
        actor = identity(request).telegram_id
        write = request.method == "POST"
        if write:
            check_write_origin(request)
            if request.query:
                raise ValueError("query_not_allowed")
            data = await json_body(request, max_bytes=4096)
        else:
            data = dict(request.query)
            if len(data) != len(request.query):
                raise ValueError("duplicate_parameter")
        if name in ("setup", "capabilities"):
            fields(data, ())
            cid = None
        else:
            cid = data.pop("connection_id", None)
            if not write and isinstance(cid, str) and cid.isascii() and cid.isdigit():
                cid = int(cid)
            if type(cid) is not int or cid <= 0:
                raise ValueError("connection_id_required")
        ctx, client = await demo.session(actor, cid)
        if name == "setup":
            result = await demo.setup(ctx, client)
        elif name == "capabilities":
            result = await demo.capabilities(ctx, client)
        elif name == "rule":
            if write:
                if data.get("enabled") is False:
                    fields(data, ("item_id", "enabled"))
                    fixture(data["item_id"])
                    await demo.configure(ctx, client, data["item_id"], None)
                else:
                    fields(data, ("item_id", "enabled", "consent", "product", "routes", "max_minor",
                                  "daily_minor", "daily_count"), ("source", "fallback", "net_bps"))
                    if data["enabled"] is not True or data["consent"] is not True:
                        raise PermissionError("consent_required")
                    await demo.configure(ctx, client, data["item_id"], make_rule(data, demo.offers()), consent=True)
            else:
                fields(data, ("item_id",))
            item = fixture(data["item_id"])
            rule = await demo.rule(ctx, client, data["item_id"])
            result = dict(rule={**asdict(rule), "item_id": item["item_id"], "product": item["product"]}
                          if rule else None)
        elif name == "balance":
            fields(data, ())
            result = dict(balance=asdict(await demo.balance(ctx, client)))
        elif name == "history":
            fields(data, ())
            result = dict(orders=await demo.history(ctx, client))
        elif name == "paid":
            fields(data, ("item_id", "event_id"))
            result = await demo.paid(listener, ctx, client, data["item_id"], data["event_id"])
        elif name == "reconcile":
            fields(data, ("deal_id",))
            deal = data["deal_id"]
            if not isinstance(deal, str) or not deal.startswith(DEAL_PREFIX) or not is_uuid(deal[len(DEAL_PREFIX):]):
                raise ValueError("invalid_demo_deal")
            result = dict(deal_id=deal, status=await demo.reconcile(ctx, client, deal))
        else:
            raise web.HTTPNotFound()
        return web.json_response(dict(demo=True, currency="TEST", connection_id=ctx.scope.connection_id,
                                      notice="Демо — деньги не списываются", **result))

    for name in ("capabilities", "rule", "balance", "history"):
        app.router.add_get(f"{PREFIX}/{name}", dispatch, allow_head=False)
    for name in ("setup", "rule", "paid", "reconcile"):
        app.router.add_post(f"{PREFIX}/{name}", dispatch)
