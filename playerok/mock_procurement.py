"""Explicit composition root. No factory, credentials, network, API route or live activation."""
from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, replace
from functools import partial

from core.connections import ConnectionManager
from core.permissions import Feature, PermissionService, UserContext
from database.procurement_sandbox import Balance, SandboxStore, SupplierReceipts
from modules import procurement_sandbox as flow
from modules.procurement_sandbox.contracts import MockSupplier, Rule, SupplierPort, identifier, money
from playerok.mock import MockPlayerokClient, MockPlayerokStore
from playerok.mock_ui import IsolatedMockClient


def is_mock_client(client) -> bool:
    return type(client) in (MockPlayerokClient, IsolatedMockClient)


class MockProcurement:
    def __init__(self, perms: PermissionService, connections: ConnectionManager,
                 suppliers: dict[str, MockSupplier]):
        if (perms.config.mock_mode is not True or connections.repo is not perms.repo
                or any(not identifier(k) or type(v) is not MockSupplier for k, v in suppliers.items())):
            raise PermissionError("sandbox_only")
        self.perms, self.connections = perms, connections
        if len({id(v) for v in suppliers.values()}) != len(suppliers):
            raise ValueError("duplicate_shared_account")
        for provider, supplier in suppliers.items():
            supplier.receipts = SupplierReceipts(perms.repo.db, provider)
        self._suppliers: dict[str, SupplierPort] = dict(suppliers)

    def _run(self, ctx: UserContext, client: MockPlayerokClient, action, *args):
        repo = self.perms.repo
        with repo.db.tx() as c:
            if (self.perms.config.mock_mode is not True or not is_mock_client(client)
                    or client.user_id != ctx.user_id or type(client.store) is not MockPlayerokStore
                    or client.store.db is not repo.db or ctx.team_role is not None
                    or ctx.scope.user_id != ctx.user_id or ctx.scope.connection_id is None):
                raise PermissionError("sandbox_only")
            for feature in (Feature.PLUGINS, Feature.AUTOMATION_REPEAT, Feature.AUTO_DELIVERY):
                actor = self.perms.authorize(ctx.telegram_id, feature, audit=False)
                if (actor.user_id != ctx.user_id or actor.team_role is not None
                        or actor.scope.connection_id != ctx.scope.connection_id):
                    raise PermissionError("shop_changed")
            shop = actor.scope.get_connection(ctx.scope.connection_id)
            if not shop or self.connections.verified_cached_client(actor, shop) is not client:
                raise PermissionError("client_changed")
            store = SandboxStore(c, actor, shop.playerok_account_id, int(repo.clock().timestamp()))
            return action(store, *args)

    async def open_demo(self, ctx, client, amount: int) -> Balance:
        """One fixture-only opening entry. Never replenishes an existing account."""
        if not money(amount):
            raise ValueError("demo_amount")

        def seed(store):
            if store.balance() == Balance(0, 0, 0, 0):
                store.book("OPEN", amount)
            return store.balance()

        return await asyncio.to_thread(self._run, ctx, client, seed)

    async def balance(self, ctx, client) -> Balance:
        return await asyncio.to_thread(self._run, ctx, client, SandboxStore.balance)

    async def history(self, ctx, client, *, pending=False) -> list[dict]:
        return await asyncio.to_thread(self._run, ctx, client, partial(SandboxStore.history, pending=pending))

    async def rule(self, ctx, client, item: str) -> Rule | None:
        policy = await asyncio.to_thread(self._run, ctx, client, SandboxStore.policy, item)
        return Rule.decode(json.loads(policy["settings"])) if policy else None

    async def configure(self, ctx, client, item: str, rule: Rule | None, *, consent: bool = False) -> None:
        if not identifier(item) or item.startswith("name:"):
            raise ValueError("exact_item_required")
        if rule is not None:
            if consent is not True or type(rule) is not Rule:
                raise PermissionError("consent_required")
            rule.validate()
        await asyncio.to_thread(self._run, ctx, client, SandboxStore.configure, item, asdict(rule) if rule else None)

    _reserve = staticmethod(flow.reserve)

    async def handle_deal(self, ctx, client, event: dict) -> str:
        if not isinstance(event, dict) or event.get("direction") != "OUT" or not identifier(event.get("id")):
            return "ignored"
        plan = await asyncio.to_thread(self._run, ctx, client, flow.prepare, dict(event))
        if isinstance(plan, str):
            return plan
        while True:
            quotes = await flow.compare(plan, self._suppliers)
            decision = await asyncio.to_thread(self._run, ctx, client, self._reserve, plan, quotes)
            if isinstance(decision, str):
                return decision
            attempt, offer = decision
            state = await flow.outcome(self._suppliers[offer.provider].submit(attempt, offer))
            result = await self._settle(ctx, client, plan.sale.deal, attempt, state)
            attempted = plan.attempted + (offer.provider,)
            if (result not in ("DECLINED", "REFUNDED") or plan.rule.fallback != "NEXT"
                    or all(provider in attempted for provider, _ in plan.rule.routes)):
                return result
            plan = replace(plan, previous=attempt, attempted=attempted)

    async def reconcile(self, ctx, client, deal: str) -> str:
        """Only status for the persisted supplier and attempt, even after a restart."""
        if not identifier(deal):
            return "ignored"
        order = await asyncio.to_thread(self._run, ctx, client, SandboxStore.order, deal)
        if not order or order["result"] != "UNKNOWN":
            return "ignored"
        supplier = self._suppliers.get(order["provider"])
        if supplier is None:
            return "UNKNOWN"
        state = await flow.outcome(supplier.status(order["attempt_id"]))
        return await self._settle(ctx, client, deal, order["attempt_id"], state)

    async def _settle(self, ctx, client, deal, attempt, state):
        def deliver(c, chat, text):
            client.store.insert_message(c, ctx.user_id, chat, text, self.perms.repo.now_iso())

        return await asyncio.to_thread(self._run, ctx, client, flow.settle, deal, attempt, state, deliver)
