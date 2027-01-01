"""Controlled transport and SQLite barriers for customer delivery shutdown (#31)."""
import asyncio
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from core.permissions import Feature, PermissionService
from database.engine import Database
from database.models import Plan
from database.repository import Repository
from modules import customer_delivery
from modules.customer_delivery import CustomerDelivery
from tests.base import A
from tests.test_bot_service import ServiceBase


class FinalizationCases:
    async def asyncSetUp(self):
        self.give(A, Plan.ULTRA)
        self.cid = self.connect_test_account(A)
        self.ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(self.cid)
        self.uid = self.ctx.user_id
        self.service = CustomerDelivery(self.secrets, self.repo, perms=self.perms, manager=self.delivery_manager())
        self.deal = dict(id="order", direction="OUT", status="PAID", item_id="item",
                         item_name="Synthetic", chat_id="chat")
        ref = self.secrets.put(self.uid, "template")
        self.ctx.scope.set_customer_delivery_item("*", ref)
        await self.service.add_stock(self.ctx, "*", ["fixture"])
        if self.retry:
            did, _ = self.repo.begin_customer_delivery(self.uid, "order", "item", "chat", ref, "*", self.cid)
            self.repo.claim_customer_delivery(did, self.uid, connection_id=self.cid)
            self.repo.finish_customer_delivery(did, self.uid, "failed", "get_deal_failed", connection_id=self.cid)
        self.client = AsyncMock()
        self.cache_delivery_client(self.service.manager, self.ctx, self.client)
        self.client.get_deal.return_value = self.deal
        self.client.send_message.return_value = None

    async def dispatch(self):
        if self.retry:
            return await self.service.retry_failed(self.ctx, self.client)
        return await self.service.handle(self.ctx, self.client, self.deal)

    async def check_restart(self, status):
        self.now += timedelta(minutes=11)
        repo = Repository(Database(self.db.path), clock=lambda: self.now)
        row = repo.get_customer_delivery(self.uid, "order", self.cid)
        self.assertEqual((row["status"], row["attempts"]), (status, 2 if self.retry else 1))
        self.assertEqual(bool(row["sent_at"]), status == "sent")
        scope = repo.scope(self.uid, self.cid)
        pool = scope.customer_delivery_stock_summary()[0]
        self.assertEqual((pool[status], pool["available"], pool["reserved"]), (1, 0, 0))
        if self.retry:
            with repo.db.tx(write=False) as db:
                attempt = db.execute("SELECT status FROM operation_attempts WHERE user_id=? AND connection_id=?",
                                     (self.uid, self.cid)).fetchone()
            self.assertEqual(attempt["status"], "succeeded" if status == "sent" else "unknown")
        ctx = replace(self.ctx, scope=scope)
        recovery = await CustomerDelivery(self.secrets, repo, perms=PermissionService(repo, self.config), manager=self.delivery_manager(repo)).recover(ctx, self.client)
        self.assertEqual(recovery, {"interrupted": 0, "sent": 0})
        self.client.send_message.assert_awaited_once_with("chat", "fixture")

    async def test_normal_return(self):
        self.assertEqual(await self.dispatch(), 1 if self.retry else "sent")
        await self.check_restart("sent")

    async def test_transport_error_is_unknown(self):
        self.client.send_message.side_effect = TimeoutError
        self.assertEqual(await self.dispatch(), 0 if self.retry else "unknown")
        await self.check_restart("unknown")

    async def test_recovery_wins_over_late_acknowledgement(self):
        async def send(*args):
            self.now += timedelta(minutes=11)
            self.assertEqual(self.ctx.scope.recover_stale_customer_sending(self.repo.now_iso()), 1)

        self.client.send_message.side_effect = send
        self.assertEqual(await self.dispatch(), 0 if self.retry else "unknown")
        await self.check_restart("unknown")

    async def test_cancel_during_transport(self):
        sending = asyncio.Event()

        async def send(*args):
            sending.set()
            await asyncio.wait_for(asyncio.Event().wait(), 4)

        self.client.send_message.side_effect = send
        task = asyncio.create_task(self.dispatch())
        await asyncio.wait_for(sending.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        await self.check_restart("unknown")

    async def cancel_after_send(self, *, running=False, expire=False):
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        reached, release = asyncio.Event(), threading.Event()
        sent = threading.Event()
        original = self.db.tx

        def hold():
            loop.call_soon_threadsafe(reached.set)
            if not release.wait(4):
                raise TimeoutError("test barrier")

        @contextmanager
        def transaction(write=True, *, durable=False):
            with original(write, durable=durable) as db:
                yield db
                if running and write and sent.is_set() and not release.is_set():
                    self.assertTrue(durable, "terminal delivery transaction must be durable")
                    self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)
                    hold()  # Updates executed, COMMIT still pending.

        async def send(*args):
            sent.set()
            if not running:
                loop.run_in_executor(None, hold)  # Queue the final write behind the only worker.

        self.client.send_message.side_effect = send
        with patch.object(self.db, "tx", transaction):
            task = asyncio.create_task(self.dispatch())
            try:
                await asyncio.wait_for(reached.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                if expire:
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 1)
                    self.now += timedelta(minutes=11)
                    self.assertEqual(self.ctx.scope.recover_stale_customer_sending(self.repo.now_iso()), 1)
                else:
                    self.assertFalse(task.done(), "cancellation escaped before the terminal write")
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            if expire:
                await asyncio.wait_for(asyncio.to_thread(lambda: None), 2)  # Drain the late worker.
        await self.check_restart("unknown" if expire else "sent")

    async def test_cancel_before_worker_starts(self):
        await self.cancel_after_send()

    async def test_cancel_before_commit(self):
        await self.cancel_after_send(running=True)

    async def test_bounded_shutdown_and_late_write_after_recovery(self):
        with patch.object(customer_delivery, "FINALIZE_TIMEOUT", 0.1, create=True):
            await self.cancel_after_send(expire=True)


class FirstSendTests(FinalizationCases, ServiceBase, unittest.IsolatedAsyncioTestCase):
    retry = False


class RetryTests(FinalizationCases, ServiceBase, unittest.IsolatedAsyncioTestCase):
    retry = True

    async def test_old_attempt_and_missing_scope_cannot_finish_new_claim(self):
        row = self.repo.get_customer_delivery(self.uid, "order", self.cid)
        claim = self.repo.claim_customer_delivery(row["id"], self.uid, connection_id=self.cid)
        self.assertEqual(claim["attempts"], 2)
        for scope, attempt in ((self.cid, 1), (None, 2)):
            self.assertFalse(self.repo.finish_customer_delivery(
                row["id"], self.uid, "sent", connection_id=scope, expected_attempt=attempt,
            ))
        self.assertEqual(self.repo.get_customer_delivery(self.uid, "order", self.cid)["status"], "sending")
        self.assertEqual(self.ctx.scope.customer_delivery_stock_summary()[0]["reserved"], 1)
