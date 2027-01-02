from __future__ import annotations

import asyncio
from datetime import timedelta

from core.connections import ClientRateLimited, ClientTransientError
from core.permissions import Feature
from database.models import Plan
from modules.chat_resolver import resolve_chat_id
from modules.duplicates import extract_login, find_duplicates, match_by_login
from modules.pricing import PricingInputError, PricingService, discounted_price
from modules.recreate import RecreateService
from tests.base import A, Base
from tests.test_priority1 import Client, ROW, nosleep


class PriceClient(Client):
    fail_edits = 0

    def __init__(self):
        super().__init__()
        self.items["p1"] = {"id": "p1", "name": "P", "price": 1000, "status": "APPROVED", "description": ""}

    async def edit_item(self, i, changes):
        if self.fail_edits:
            self.fail_edits -= 1
            raise ClientTransientError("net")
        self.items[i]["price"] = changes["price"]
        return dict(self.items[i])


class TestPriority2(Base):
    def setUp(self):
        Base.setUp(self)
        self.give(A, Plan.ULTRA)
        self.connect_test_account(A, "priority2-account")
        self.ctx = self.perms.authorize(A, Feature.EDIT_ITEMS)
        self.svc = PricingService(self.repo, nosleep)

    def test_quantity_blocks_price_queue_recovery_and_discount(self):
        async def go():
            client = PriceClient()
            task = await self.svc.add_discount(self.ctx, client, "p1", 10, 24, 500)
            await self.svc.enqueue(self.ctx, client, "p1", 900)
            client.items["p1"]["quantity"] = {}
            self.now += timedelta(hours=25)
            self.assertEqual((await self.svc.process_queue(self.ctx, client))["cancelled"], 1)
            self.assertEqual(await self.svc.run_discounts(self.ctx, client), 0)
            self.assertIn("Playerok", self.ctx.scope.get_task(task.id).settings["last_result"])
            with self.assertRaisesRegex(PricingInputError, "Playerok"):
                await self.svc.enqueue(self.ctx, client, "p1", 700)
            self.assertEqual(client.items["p1"]["price"], 1000)
        asyncio.run(go())

    def test_quantity_original_blocks_recreation_and_pending_cleanup(self):
        from tests.test_priority1 import OldCardClient

        async def go():
            ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)
            service = RecreateService(nosleep, clock=lambda: self.now)
            client = OldCardClient()
            client.items["old"]["quantity"] = False
            client.snapshots["old"].update(quantity={}, status="SOLD")
            self.assertIn("Playerok", await service.recreate_one(ctx, client, dict(ROW)))
            self.assertEqual((await service._recreate_old_one(ctx, client, "old", 15))[0], "blocked")
            client.items["new"] = {"id": "new", "status": "DRAFT"}
            ctx.scope.recreate_begin("old", '{"mode":"auto","old":{"id":"old"}}')
            ctx.scope.recreate_update("old", "created", "new")
            self.now += timedelta(minutes=11)
            report = await service.retry_pending(ctx, client)
            self.assertIn("Playerok", report["stopped"])
            self.assertEqual(report["failed"], [])
            self.assertEqual(client.calls, [])
            self.assertEqual(set(client.items), {"old", "new"})
        asyncio.run(go())

    def test_price_queue_applies_cancels_on_external_change_and_retries(self):
        async def go():
            c = PriceClient()
            cid = await self.svc.enqueue(self.ctx, c, "p1", 900)
            with self.assertRaises(PricingInputError):
                await self.svc.enqueue(self.ctx, c, "p1", 800)              # одно активное изменение на товар
            self.assertEqual((await self.svc.process_queue(self.ctx, c))["applied"], 1)
            self.assertEqual(c.items["p1"]["price"], 900)
            await self.svc.enqueue(self.ctx, c, "p1", 800)
            c.items["p1"]["price"] = 950                                    # владелец поменял цену вручную
            self.assertEqual((await self.svc.process_queue(self.ctx, c))["cancelled"], 1)
            self.assertEqual(c.items["p1"]["price"], 950)
            await self.svc.enqueue(self.ctx, c, "p1", 700)
            c.fail_edits = 1
            self.assertEqual((await self.svc.process_queue(self.ctx, c))["retry"], 1)
            self.now += timedelta(minutes=10)
            self.assertEqual((await self.svc.process_queue(self.ctx, c))["applied"], 1)
            self.assertEqual(c.items["p1"]["price"], 700)
        asyncio.run(go())

    def test_discount_floor_and_rule_run(self):
        self.assertEqual(discounted_price(1000, 10, 500), 900)
        self.assertEqual(discounted_price(520, 10, 500), 500)
        self.assertIsNone(discounted_price(500, 10, 500))

        async def go():
            c = PriceClient()
            task = await self.svc.add_discount(self.ctx, c, "p1", 10, 24, 500)
            self.now += timedelta(hours=25)
            self.assertEqual(await self.svc.run_discounts(self.ctx, c), 1)
            self.assertEqual((await self.svc.process_queue(self.ctx, c))["applied"], 1)
            self.assertEqual(c.items["p1"]["price"], 900)
            with self.assertRaises(PricingInputError):
                await self.svc.add_discount(self.ctx, c, "p1", 10, 24, 500)   # дубль правила
            self.assertTrue(await self.svc.delete_discount(self.ctx, task.id))
        asyncio.run(go())

    def test_profit_aware_discount_floor_tracks_higher_cost_and_commission(self):
        async def go():
            c = PriceClient()
            self.ctx.scope.update_settings({
                "cost_by_item": {"p1": 100},
                "commission_by_item": {"p1": 10},
            })
            task = await self.svc.add_discount(self.ctx, c, "p1", 10, 24, 1, min_profit=100)
            self.assertEqual(task.settings["min_price"], 223)  # ceil((100 + 100) / 0.9)
            self.assertEqual(task.settings["min_profit"], 100)

            # Повышение закупочной цены/комиссии автоматически поднимает, но не опускает порог.
            self.ctx.scope.update_settings({
                "cost_by_item": {"p1": 200},
                "commission_by_item": {"p1": 20},
            })
            c.items["p1"]["price"] = 400
            self.now += timedelta(hours=25)
            self.assertEqual(await self.svc.run_discounts(self.ctx, c), 1)
            self.assertEqual((await self.svc.process_queue(self.ctx, c))["applied"], 1)
            self.assertEqual(c.items["p1"]["price"], 375)  # 375 * 0.8 - 200 = 100 прибыли
            saved = next(t for t in await self.svc.list_discounts(self.ctx) if t.id == task.id)
            self.assertEqual(saved.settings["min_price"], 375)
        asyncio.run(go())

    def test_profit_floor_fails_closed_without_cost_or_commission(self):
        from modules.pricing import PricingService
        with self.assertRaisesRegex(PricingInputError, "себестоимость"):
            PricingService.profit_floor({}, "p1", 100)
        with self.assertRaisesRegex(PricingInputError, "комиссию"):
            PricingService.profit_floor({"cost_by_item": {"p1": 100}}, "p1", 100)

    def test_duplicates_and_login_matching(self):
        self.assertEqual(extract_login("Игра\nЛогин: User_One\nПароль: secret"), "user_one")
        items = [{"id": "1", "name": "Акк A", "price": 10, "status": "APPROVED", "login": "u1"},
                 {"id": "2", "name": "Другой", "price": 20, "status": "EXPIRED", "login": "u1"},
                 {"id": "3", "name": "акк  a", "price": 10, "status": "APPROVED"}]
        g = find_duplicates(items)
        self.assertEqual(len(g["by_login"]), 1)
        self.assertNotIn("u1", str(g["by_login"]))                          # логин только в маске
        self.assertEqual(len(g["by_name_price"]), 1)
        moved = match_by_login([{"id": "old", "login": "U1"}], {"old"}, [items[0]])
        self.assertEqual(moved[0]["new_id"], "1")
        self.assertTrue(match_by_login([{"id": "old", "login": "u1"}], {"old"}, items[:2])[0]["ambiguous"])

    def test_chat_resolver_never_guesses(self):
        class C:
            def __init__(self, chats):
                self.chats = chats

            async def list_chats(self, cursor, first):
                return {"items": self.chats, "has_next": False, "end_cursor": None}

        async def go():
            deal = {"id": "d1", "buyer_id": "b1"}
            self.assertEqual(await resolve_chat_id(C([{"id": "c9", "user_ids": ["b1"], "deal_ids": ["d1"]}]), deal), "c9")
            self.assertEqual(await resolve_chat_id(C([{"id": "c1", "user_ids": ["b1"], "deal_ids": []}]), deal), "c1")
            two = [{"id": "c1", "user_ids": ["b1"], "deal_ids": []}, {"id": "c2", "user_ids": ["b1"], "deal_ids": []}]
            self.assertIsNone(await resolve_chat_id(C(two), deal))
        asyncio.run(go())

    def test_approval_check_stops_after_sdk_exhausts_transient_retries(self):
        class TemporaryFailure:
            def __init__(self):
                self.calls = 0

            async def get_item(self, item_id):
                self.calls += 1
                raise ClientTransientError("ServerError status=500")

        async def go():
            client = TemporaryFailure()
            result = await RecreateService(nosleep)._wait_approved(client, "copy")
            self.assertIsNone(result)
            self.assertEqual(client.calls, 1)

        asyncio.run(go())

    def test_approval_check_propagates_rate_limit_without_second_poll(self):
        class Limited:
            def __init__(self):
                self.calls = 0

            async def get_item(self, item_id):
                self.calls += 1
                raise ClientRateLimited(retry_after=90)

        async def go():
            client = Limited()
            with self.assertRaises(ClientRateLimited):
                await RecreateService(nosleep)._wait_approved(client, "copy")
            self.assertEqual(client.calls, 1)

        asyncio.run(go())

    def test_recreate_retry_preserves_published_copy(self):
        ctx, client = self.perms.authorize(A, Feature.RECREATE_ITEMS), Client(approve=False)
        svc = RecreateService(nosleep, clock=lambda: self.now)
        ctx.scope.recreate_begin("old", "{}")
        ctx.scope.recreate_update("old", "published", "new")
        before = ctx.scope.recreate_get("old")
        for force in (False, True):
            self.now += timedelta(minutes=11)
            report = asyncio.run(svc.retry_pending(ctx, client, force=force))
            self.assertIn("вручную", report["stopped"])
            self.assertEqual(report["done"], [])
            self.assertEqual(ctx.scope.recreate_get("old"), before)
            self.assertEqual(client.calls, [])
