"""Manual sandbox composition. No deal, payment event, inventory or chat."""
import asyncio
from dataclasses import asdict
import re

from core.connections import ConnectionNotFound
from database.shared_catalog import SQLiteSharedCatalog
from database.procurement_sandbox import Balance, ManualOrders
from modules.procurement_preview import PRODUCTS, SHARED_SKUS, catalog_offers, preview, select_offer
from modules.procurement_sandbox import outcome
from modules.procurement_sandbox.contracts import MockSupplier, Result, Rule
from playerok.mock_procurement import MockProcurement


class Conflict(Exception):
    pass


def _read(store, request_id):
    manual = ManualOrders(store, request_id)
    consent = manual.consent()
    if not consent:
        raise LookupError
    order = store.order(manual.key)
    return dict(demo=True, currency="TEST", request_id=request_id, product=consent["product"],
                version=consent["version"], ceiling=consent["ceiling"], policy=consent["policy"],
                state=order["result"], total=order["total"], provider=order["provider"],
                sequence=order["sequence"], balance=asdict(store.balance()))


def _reserve(store, ctx, body, offers, previous):
    manual = ManualOrders(store, body["request_id"])
    consent = manual.consent()
    name, cap, policy = body["product"], body["ceiling"], body["policy"]
    version = body["version"]
    attempts = manual.attempts()
    if consent:
        if any(consent[k] != body[k] for k in ("product", "ceiling", "policy", "version")):
            raise Conflict("Подтверждение уже использовано с другими параметрами.")
        if not previous or attempts[-1]["attempt_id"] != previous:
            return None
    elif previous or manual.blocked(name, version):
        raise Conflict("Проверьте состояние предыдущего заказа.")
    params = dict(product=name, ceiling=cap, policy=policy)
    published = SQLiteSharedCatalog.published(store.c)
    current = preview(ctx, params, store.now, published)
    if current["version"] != version or offers != catalog_offers(name, store.now, published):
        if previous:
            return None
        raise Conflict("Обновите котировку.")
    rule = Rule(PRODUCTS[name], SHARED_SKUS[name], cap, cap, 1, fallback=policy)
    best = select_offer(rule, offers, now=store.now, ceiling=cap, policy=policy,
                        attempts=[(a["provider"], Result(a["result"])) for a in attempts])
    if best is None:
        if previous:
            return None
        raise Conflict("Нет подтверждённого предложения в пределах лимита.")
    if store.balance() == Balance(0, 0, 0, 0):
        store.book("OPEN", 1000)
    if store.balance().available < best.total:
        if previous:
            return None
        raise Conflict("Недостаточно тестовых единиц.")
    if not consent:
        manual.confirm(name, cap, policy, version)
    # 070 requires non-null strings. Empty fields carry no item or chat identity.
    attempt = store.record(manual.key, "", "", version, None, None, asdict(best), best.total, "", len(attempts) + 1)
    return attempt, best


def _settle(store, request_id, attempt, state):
    order = store.order(ManualOrders(store, request_id).key)
    if order and order["attempt_id"] == attempt and order["result"] == "UNKNOWN":
        store.settle(order, state)
        return state
    return None


def verified_client(service, ctx):
    shop = ctx.scope.get_connection(ctx.scope.connection_id) if ctx.scope.connection_id else None
    if not shop or ctx.team_role is not None:
        raise PermissionError("Выберите свой демо-магазин.")
    try:
        return service.connections.verified_cached_client(ctx, shop)
    except ConnectionNotFound:
        raise PermissionError("Откройте проверенный демо-магазин.") from None


async def manual_request(service, ctx, body, action):
    if action == "history":
        limit, cursor = body.get("limit", 20), body.get("cursor")
        if (set(body) - {"limit", "cursor"} or type(limit) is not int or not 1 <= limit <= 50
                or (cursor is not None and (not isinstance(cursor, str) or not re.fullmatch("[0-9a-f]{32}", cursor)))):
            raise ValueError
        client = verified_client(service, ctx)
        engine = MockProcurement(service.perms, service.connections, {})
        return await asyncio.to_thread(engine._run, ctx, client, ManualOrders.history, limit, cursor)

    request_id = body.get("request_id")
    if not isinstance(request_id, str) or not re.fullmatch("[0-9a-f]{32}", request_id):
        raise ValueError
    if action == "execute":
        if (set(body) != {"request_id", "confirm", "product", "ceiling", "policy", "version"}
                or body["confirm"] is not True or type(body["ceiling"]) is not int
                or not 0 < body["ceiling"] <= 10**9 or body["policy"] not in ("STOP", "NEXT")
                or not isinstance(body["product"], str) or body["product"] not in PRODUCTS
                or not isinstance(body["version"], str) or not re.fullmatch("[0-9a-f]{64}", body["version"])):
            raise ValueError
    elif set(body) != {"request_id"} or action not in ("status", "reconcile"):
        raise ValueError
    client = verified_client(service, ctx)
    now = int(service.perms.repo.clock().timestamp())
    published = SQLiteSharedCatalog(service.perms.repo.db).snapshot()
    offers = catalog_offers(body.get("product", "demo-60"), now, published)
    # Status remains available after an operator withdraws a quote.
    suppliers = {provider: MockSupplier({}) for provider, _ in SHARED_SKUS["demo-60"]}
    for offer in offers:
        suppliers[offer.provider].offers[offer.sku] = offer
    engine = MockProcurement(service.perms, service.connections, suppliers)

    async def run(fn, *args):
        return await asyncio.to_thread(engine._run, ctx, client, fn, *args)

    if action == "execute":
        def finish(store, attempt, result):
            settled = _settle(store, request_id, attempt, result)
            if settled in ("DECLINED", "REFUNDED") and body["policy"] == "NEXT":
                return _reserve(store, ctx, body, offers, attempt)
            return None

        decision = await run(_reserve, ctx, body, offers, None)
        while decision:
            attempt, offer = decision
            result = await outcome(suppliers[offer.provider].submit(attempt, offer))
            decision = await run(finish, attempt, result)
    elif action == "reconcile":
        def pending(store):
            manual = ManualOrders(store, request_id)
            if not manual.consent():
                raise LookupError
            return store.order(manual.key)

        order = await run(pending)
        if order["result"] == "UNKNOWN" and order["provider"] in suppliers:
            state = await outcome(suppliers[order["provider"]].status(order["attempt_id"]))
            await run(_settle, request_id, order["attempt_id"], state)
    return await run(_read, request_id)
