"""Owner-only fixtures for the isolated Mini App launcher. Never calls a live client."""
from __future__ import annotations

import asyncio
from dataclasses import asdict

from core.identifiers import is_uuid
from core.permissions import Feature
from modules.procurement_sandbox.contracts import MockSupplier, Offer, Product, Rule
from playerok.mock_procurement import MockProcurement
from playerok.mock_ui import IsolatedMockClient, IsolatedMockManager

ITEMS = {"item-001": 60, "item-002": 120}
OPENING_TEST = 1000
DEAL_PREFIX = "auto-demo-"


def fixture(item: str) -> dict:
    if type(item) is not str or item not in ITEMS:
        raise ValueError("unknown_demo_item")
    amount = ITEMS[item]
    # Same approved public test fixtures as the manual preview (#220).
    product = Product("Demo", "voucher", amount, "points", "GLOBAL", "Web", "code",
                      "standard" if amount == 60 else "fast", "single")
    offers = [dict(provider="Demo-A", sku=f"a{amount}", base=80, fee=28, markup=2)]
    if amount == 60:
        offers.append(dict(provider="Demo-B", sku="b60", base=90, fee=8, markup=2))
    for offer in offers:
        offer["total"] = offer["base"] + offer["fee"] + offer["markup"]
    return dict(item_id=item, product=f"demo-{amount}", identity=asdict(product),
                routes=[[o["provider"], o["sku"]] for o in offers], offers=offers,
                gross=200, fee=40, net=160)


def make_rule(data: dict) -> Rule:
    item = fixture(data["item_id"])
    routes = data["routes"]
    if (data["product"] != item["product"] or not isinstance(routes, list)
            or not 1 <= len(routes) <= len(item["routes"]) or any(r not in item["routes"] for r in routes)):
        raise ValueError("invalid_demo_route")
    rule = Rule(Product(**item["identity"]), tuple(map(tuple, routes)), data["max_minor"],
                data["daily_minor"], data["daily_count"], net_bps=data.get("net_bps", 8000),
                source=data.get("source", "SHARED"), fallback=data.get("fallback", "STOP"))
    rule.validate()
    return rule


class AutoDemo(MockProcurement):
    def __init__(self, perms, connections):
        if type(connections) is not IsolatedMockManager or connections.config is not perms.config:
            raise PermissionError("isolated_demo_required")
        self._accounts = {"Demo-A": MockSupplier({}), "Demo-B": MockSupplier({}, defer_confirmation=True)}
        self._events = asyncio.Lock()
        super().__init__(perms, connections, self._accounts)

    def _run(self, ctx, client, action, *args):
        if (type(client) is not IsolatedMockClient or not ctx.is_owner
                or ctx.telegram_id != self.perms.config.owner_telegram_id
                or ctx.user_id != self.connections.test_owner):
            raise PermissionError("isolated_demo_owner_required")
        return super()._run(ctx, client, action, *args)

    async def session(self, telegram_id: int, connection_id: int | None):
        if self.perms.config.mock_mode is not True or telegram_id != self.perms.config.owner_telegram_id:
            raise PermissionError("isolated_demo_owner_required")
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.PLUGINS)
        cid = ctx.scope.connection_id
        if not cid or (connection_id is not None and connection_id != cid):
            raise PermissionError("shop_changed")
        shop = await asyncio.to_thread(ctx.scope.get_connection, cid)
        if not shop:
            raise PermissionError("shop_changed")
        return ctx, self.connections.verified_cached_client(ctx, shop)

    async def capabilities(self, ctx, client):
        balance = await self.balance(ctx, client)
        return dict(available=True, balance=asdict(balance), items=[fixture(item) for item in ITEMS])

    async def setup(self, ctx, client):
        await self.open_demo(ctx, client, OPENING_TEST)
        return await self.capabilities(ctx, client)

    def _new_event(self, store, deal, item):
        row = store.deal(deal)
        if row:
            if row["item_id"] != item["item_id"]:
                raise ValueError("event_conflict")
            return
        if not store.policy(item["item_id"]) or store.balance().available <= 0:
            raise ValueError("setup_and_rule_required")
        now = self.perms.repo.now_iso()
        store.c.execute(
            "INSERT INTO mock_playerok_deals(user_id,mock_deal_id,item_name,status,price,created_at,"
            "exact_item_id,paid_at,fee_minor,currency) VALUES(?,?,?,'PAID',?,?,?,?,?,'RUB')",
            (store.user, deal, item["product"], item["gross"] // 100, now, item["item_id"], now, item["fee"]))

    async def paid(self, listener, ctx, client, item_id, event_id):
        if not is_uuid(event_id):
            raise ValueError("event_uuid_required")
        deal = DEAL_PREFIX + event_id.lower()
        item = fixture(item_id)
        async with self._events:
            await asyncio.to_thread(self._run, ctx, client, self._new_event, deal, item)
            now = int(self.perms.repo.clock().timestamp())
            for row in item["offers"]:
                provider, sku = row["provider"], row["sku"]
                self._accounts[provider].offers[sku] = Offer(
                    provider, sku, Product(**item["identity"]), row["base"], row["fee"], row["markup"],
                    "RUB", True, True, True, now, now + 60, "fixture-v1")
            event = await client.get_deal(deal)
            status = await listener.handle_mock_procurement(ctx, client, event)
            return dict(deal_id=deal, status=status)
