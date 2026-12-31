"""Run a synthetic sale through the listener without booting Telegram or production clients."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from config import Config
from core.connections import ConnectionManager
from core.permissions import PermissionService
from database.engine import Database
from database.repository import Repository
from modules.procurement_sandbox.contracts import MockSupplier, Offer, Product, Result, Rule
from playerok.listener import ListenerManager
from playerok.mock import MockPlayerokService
from playerok.mock_procurement import MockProcurement


async def run(*, fallback="STOP", outcome="UNKNOWN", net_bps=8000, reverse=False):
    with TemporaryDirectory(prefix="procurement-demo-") as tmp:
        db = Database(Path(tmp) / "demo.sqlite")
        db.migrate()
        config = Config(db_path=Path(db.path), owner_telegram_id=1, mock_mode=True, license_pepper="demo" * 8)
        repo = Repository(db)
        repo.get_or_create_user(1)
        perms = PermissionService(repo, config)
        manager = ConnectionManager(repo, None, None, config)
        demo = MockPlayerokService(db, True, repo.now_iso)
        ctx = perms.authorize_basic(1)
        demo.seed_demo(ctx)
        client = demo.client_for(ctx)
        cid = ctx.scope.add_connection("synthetic-only", 1).id
        account = await client.whoami()
        ctx.scope.set_connection_status(cid, "active", account)
        ctx = perms.authorize_basic(1)
        manager._install_verified_client(ctx, cid, "synthetic-only", account, client)

        now = int(repo.clock().timestamp())
        product = Product("demo", "voucher", 60, "UC", "global", "mobile", "code", "fast", "retail")
        a = Offer("demo-a", "a60", product, 5000, 1100, 100, "RUB", True, True, True, now, now+60, "v1")
        b = replace(a, provider="demo-b", sku="b60", base=5500, fee=400)
        suppliers = {"demo-a": MockSupplier({a.sku: a}), "demo-b": MockSupplier({b.sku: b}, outcome)}
        service = MockProcurement(perms, manager, suppliers)
        listener = ListenerManager(repo, manager, perms, procurement_sandbox=service)
        rule = Rule(product, ((a.provider, a.sku), (b.provider, b.sku)), 8000, 15000, 2,
                    net_bps=net_bps, fallback=fallback)
        await service.open_demo(ctx, client, 20000)
        await service.configure(ctx, client, "item-001", rule, consent=True)
        with db.tx() as c:
            c.execute("INSERT INTO mock_playerok_deals(user_id,mock_deal_id,item_name,status,price,created_at,"
                      "exact_item_id,paid_at,fee_minor,currency) VALUES(?, 'demo', 'Package', 'PAID', 100, ?, "
                      "'item-001', ?, 2000, 'RUB')", (ctx.user_id, repo.now_iso(), repo.now_iso()))
        event = await client.get_deal("demo")
        steps = [await listener.handle_mock_procurement(ctx, client, event) for _ in range(2)]
        before = await service.balance(ctx, client)
        if steps[0] == "UNKNOWN":
            supplier = suppliers["demo-b"]
            attempt, = supplier.orders
            supplier.orders[attempt] = Result("SUCCESS")  # simulate asynchronous supplier confirmation
            steps.append(await service.reconcile(ctx, client, "demo"))
        if reverse:
            rolled = await client.rollback_deal("demo")
            steps.append(await listener.handle_mock_procurement(ctx, client, rolled))
        return dict(demo=True, unit="TEST", steps=steps, before_reconcile=asdict(before),
                    balance=asdict(await service.balance(ctx, client)),
                    orders=await service.history(ctx, client),
                    demo_deliveries=sum(m["text"].startswith("Демо •") for m in await client.list_messages()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fallback", choices=("NEXT", "STOP"), default="STOP")
    parser.add_argument("--outcome", choices=("UNKNOWN", "SUCCESS", "DECLINED", "REFUNDED"), default="UNKNOWN")
    parser.add_argument("--net-bps", type=int, default=8000)
    parser.add_argument("--reverse", action="store_true")
    print(json.dumps(asyncio.run(run(**vars(parser.parse_args()))), indent=2))
