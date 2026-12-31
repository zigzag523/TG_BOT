from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from core.permissions import Feature
from core.connections import ClientRateLimited
from database.models import Plan
from modules.auto_confirm import AutoConfirm
from modules.auto_replies import AutoReplies
from modules.recreate import RecreateService
from tests.base import A, Base


class Client:
    def __init__(self, approve=True, new_name="N"):
        self.items = {"old": {"id": "old", "name": "Old", "price": 10, "status": "APPROVED", "description": "d"}}
        self.calls, self.approve, self.new_name = [], approve, new_name
        self.deals = {"d1": {"id": "d1", "direction": "OUT", "status": "PAID", "item_id": "i", "chat_id": "c"}}
        self.sent = []

    async def get_item(self, i):
        return dict(self.items[i])

    async def create_item(self, p):
        self.calls.append("create")
        self.items["new"] = {"id": "new", "name": self.new_name, "price": p["price"], "status": "DRAFT", "description": p["description"]}
        return {"id": "new"}

    async def free_priority_status(self, i, price):
        return "free"

    async def publish_item(self, i, s):
        self.calls.append("publish")
        if self.approve:
            self.items[i]["status"] = "APPROVED"

    async def remove_item(self, i, expected_status=None):
        self.calls.append("remove")
        current = self.items.get(i)
        if expected_status and (current is None or current.get("status") != expected_status):
            return False
        return self.items.pop(i, None) is not None

    async def get_deal(self, d):
        return dict(self.deals[d])

    async def send_message(self, c, t):
        self.sent.append((c, t))

    async def confirm_deal(self, d):
        self.deals[d]["status"] = "CONFIRMED"
        return dict(self.deals[d])


async def nosleep(_):
    return None




class OldCardClient(Client):
    def __init__(self):
        super().__init__()
        self.items["old"] = {"id": "old", "name": "Old", "price": 10, "status": "APPROVED", "description": "d"}
        self.snapshots = {"old": self._snapshot("old")}
        self.mismatch_copy = False

    @staticmethod
    def _snapshot(item_id):
        return {"id": item_id, "name": "Old", "price": 10, "status": "APPROVED", "description": "d",
                "approval_date": "2026-11-10T00:00:00Z", "category_id": "cat", "obtaining_id": "obt",
                "attributes": {"region": "ru"},
                "fields": [{"fieldId": "login-id", "value": "private-login"},
                           {"fieldId": "password-id", "value": "private-password"}],
                "photo_urls": ["photo-1"], "masked": False, "blockers": []}

    async def list_my_items(self, status, cursor, first=20):
        return {"items": [{"id": "old", "name": "Old", "status": "APPROVED",
                           "approval_date": "2026-11-10T00:00:00Z"}],
                "has_next": False, "end_cursor": None}

    async def get_item_approval_date(self, item_id):
        raise AssertionError("approval_date should come from items.search profile")

    async def get_recreate_snapshot(self, item_id):
        return dict(self.snapshots[item_id])

    async def create_recreated_item(self, snapshot):
        self.calls.append("create_recreated")
        self.items["new"] = {"id": "new", "name": snapshot["name"], "price": snapshot["price"],
                             "status": "DRAFT", "description": snapshot["description"]}
        copied = dict(snapshot, id="new", status="APPROVED")
        if self.mismatch_copy:
            copied["fields"] = [{"fieldId": "password-id", "value": "wrong"}]
        self.snapshots["new"] = copied
        return {"id": "new"}

ROW = {"old_item_id": "old", "name": "N", "price": 10, "description": "d", "game_category_id": "g", "obtaining_type_id": "o"}


class TestPriority1(Base):
    def setUp(self):
        Base.setUp(self)
        self.give(A, Plan.ULTRA)

    def test_recreate_deletes_old_only_after_approved_and_match(self):
        async def go():
            ctx, c = self.perms.authorize(A, Feature.RECREATE_ITEMS), Client()
            rep = await RecreateService(nosleep).run(ctx, c, [dict(ROW)])
            self.assertEqual(rep["done"], ["old"])
            self.assertEqual(c.calls, ["create", "publish", "remove"])
            self.assertIn('"Old"', ctx.scope.recreate_get("old")["backup_json"])
        asyncio.run(go())

    def test_recreate_keeps_old_if_not_approved_or_mismatch(self):
        async def go():
            ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)
            c = Client(approve=False)
            rep = await RecreateService(nosleep).run(ctx, c, [dict(ROW)])
            self.assertTrue(rep["failed"]) and self.assertNotIn("remove", c.calls)
            self.assertEqual(ctx.scope.recreate_get("old")["status"], "published")
            c.items["new"]["status"] = "APPROVED"                        # модерация прошла; повтор продолжает без дубля
            rep = await RecreateService(nosleep).run(ctx, c, [dict(ROW)])
            self.assertEqual((rep["done"], c.calls.count("create")), (["old"], 1))
            ctx2, c2 = self.perms.authorize(A, Feature.RECREATE_ITEMS), Client(new_name="X")
            c2.items["old2"] = dict(c2.items["old"], id="old2")
            rep = await RecreateService(nosleep).run(ctx2, c2, [dict(ROW, old_item_id="old2")])
            self.assertTrue(rep["failed"]) and self.assertNotIn("remove", c2.calls)
        asyncio.run(go())

    def test_auto_recreate_only_after_age_and_full_verification(self):
        async def go():
            ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)
            c = OldCardClient()
            now = datetime(2026, 12, 4, tzinfo=timezone.utc)
            service = RecreateService(nosleep, clock=lambda: now)
            candidates, checked, truncated = await service.find_older_than_15_days(c, 1)
            self.assertEqual((len(candidates), checked, truncated), (1, 1, False))
            rep = await service.run_older_items(ctx, c, ["old"])
            self.assertEqual(rep["done"], ["old"])
            self.assertEqual(c.calls, ["create_recreated", "publish", "remove"])
            backup = ctx.scope.recreate_get("old")["backup_json"]
            self.assertNotIn("private-login", backup)
            self.assertNotIn("private-password", backup)
        asyncio.run(go())

    def test_auto_recreate_keeps_old_when_copy_content_differs(self):
        async def go():
            ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)
            c = OldCardClient()
            c.mismatch_copy = True
            rep = await RecreateService(nosleep).run_older_items(ctx, c, ["old"])
            self.assertTrue(rep["failed"])
            self.assertEqual(c.items["old"]["status"], "APPROVED")
            self.assertNotIn("remove", c.calls)
        asyncio.run(go())

    def test_auto_recreate_resumes_same_draft_after_publish_rate_limit(self):
        class RateLimitedOnce(OldCardClient):
            def __init__(self):
                super().__init__()
                self.publish_attempts = 0

            async def publish_item(self, item_id, status_id):
                self.publish_attempts += 1
                self.calls.append("publish")
                if self.publish_attempts == 1:
                    raise ClientRateLimited(retry_after=1)
                self.items[item_id]["status"] = "APPROVED"

        async def go():
            ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)
            client = RateLimitedOnce()
            service = RecreateService(nosleep)
            first = await service.run_older_items(ctx, client, ["old"])
            saved = ctx.scope.recreate_get("old")
            self.assertTrue(first["failed"])
            self.assertEqual(saved["status"], "created")
            self.assertEqual(saved["new_item_id"], "new")
            self.assertEqual(client.calls.count("create_recreated"), 1)
            second = await service.run_older_items(ctx, client, ["old"])
            self.assertEqual(second["done"], ["old"])
            self.assertEqual(client.calls.count("create_recreated"), 1)
            self.assertEqual(client.calls.count("publish"), 2)
            self.assertNotIn("old", client.items)

        asyncio.run(go())

    def test_paid_reply_once_and_only_when_paid(self):
        async def go():
            ctx, c, svc = self.perms.authorize(A, Feature.AUTOREPLY), Client(), AutoReplies()
            await svc.set_paid_reply(ctx, "Спасибо за оплату")
            await svc.set_paid_reply_enabled(ctx, True)
            paid = dict(c.deals["d1"])
            self.assertEqual(await svc.handle_paid(ctx, c, paid), "sent")
            self.assertEqual(await svc.handle_paid(ctx, c, paid), "duplicate")
            self.assertEqual(await svc.handle_paid(ctx, c, dict(paid, status="SENT")), "skipped")
            self.assertEqual(c.sent, [("c", "Спасибо за оплату")])
        asyncio.run(go())

    def test_auto_confirm_keeps_sent_for_manual_review_even_after_delivery(self):
        cid = self.connect_test_account(A, "auto-confirm-priority")
        async def go():
            ctx, c = self.perms.authorize(A, Feature.AUTO_CONFIRM).for_connection(cid), Client()
            c.deals["d1"]["status"] = "SENT"
            ctx.scope.set_customer_delivery_item("i", "ref")
            svc = AutoConfirm()
            await svc.set_enabled(ctx, True)
            # Даже сохранённая отправка не разрешает подтвердить получение за покупателя.
            ctx.scope.claim_event("auto_confirm_external_required", "d1")
            self.assertEqual(await svc.handle(ctx, c, dict(c.deals["d1"])), "needs_review")
            self.repo.begin_customer_delivery(ctx.user_id, "d1", "i", "c", "ref", connection_id=cid)
            self.assertEqual(await svc.handle(ctx, c, dict(c.deals["d1"])), "needs_review")
            row = self.repo.get_customer_delivery(ctx.user_id, "d1", connection_id=cid)
            self.repo.claim_customer_delivery(row["id"], ctx.user_id, connection_id=cid)
            self.repo.finish_customer_delivery(row["id"], ctx.user_id, "sent", connection_id=cid)
            self.assertEqual(await svc.handle(ctx, c, dict(c.deals["d1"])), "needs_review")
            self.assertEqual(c.deals["d1"]["status"], "SENT")
        asyncio.run(go())
