from __future__ import annotations

import asyncio
from datetime import timedelta
import json

from core.permissions import Feature
from database.engine import Database
from database.repository import Repository, iso
from database.models import Plan
from modules.operations_health import OperationsHealthService
from modules.recreate import RecreateService
from modules.customer_delivery import CustomerDelivery
from modules.auto_delivery import AutoDelivery
from modules.pricing import PricingService
from modules.recovery import RecoveryService
from modules.relist import RelistService
from tests.base import A, B, Base


class RecoveryRepositoryTests(Base):
    def test_migration_attempts_are_scoped_sanitized_and_latest_wins(self):
        a = self.scope(A)
        b = self.scope(B)
        attempt = a.operation_attempt_begin("pricing", "change-1")
        self.now += timedelta(minutes=16)
        self.assertEqual(a.operation_attempts_attention(iso(self.now - timedelta(minutes=15))),
                         {"failed": 0, "unknown": 0, "interrupted": 1})
        self.assertEqual(b.operation_attempts_attention(iso(self.now - timedelta(minutes=15))),
                         {"failed": 0, "unknown": 0, "interrupted": 0})
        a.operation_attempt_finish(attempt, "failed", "RuntimeError: secret=hidden")
        with self.db.tx(write=False) as conn:
            row = conn.execute("SELECT error_code FROM operation_attempts WHERE id=?", (attempt,)).fetchone()
        self.assertNotIn("hidden", row["error_code"])
        self.assertEqual(a.operation_attempts_attention(iso(self.now - timedelta(minutes=15))),
                         {"failed": 1, "unknown": 0, "interrupted": 0})
        second = a.operation_attempt_begin("pricing", "change-1")
        a.operation_attempt_finish(second, "succeeded")
        self.assertEqual(a.operation_attempts_attention(iso(self.now - timedelta(minutes=15))),
                         {"failed": 0, "unknown": 0, "interrupted": 0})
        with self.db.tx(write=False) as conn:
            names = {row["name"] for row in conn.execute("PRAGMA table_info(operation_attempts)")}
        self.assertTrue({"user_id", "connection_id", "operation_type", "operation_key", "attempt_no", "status"} <= names)

    def test_recovery_lock_is_atomic_scoped_and_expires(self):
        a = self.scope(A)
        b = self.scope(B)
        expiry = iso(self.now + timedelta(minutes=20))
        self.assertTrue(a.recovery_lock_acquire("operations_recovery", "owner-a", expiry))
        self.assertFalse(a.recovery_lock_acquire("operations_recovery", "owner-b", expiry))
        self.assertTrue(b.recovery_lock_acquire("operations_recovery", "owner-b", expiry))
        self.now += timedelta(minutes=21)
        self.assertTrue(a.recovery_lock_acquire("operations_recovery", "owner-b", iso(self.now + timedelta(minutes=20))))
        self.assertFalse(a.recovery_lock_release("operations_recovery", "owner-a"))
        self.assertTrue(a.recovery_lock_release("operations_recovery", "owner-b"))

        # Один пользователь может восстанавливать разные аккаунты независимо.
        connection_one = a.add_connection("recovery-secret-1", 3)
        connection_two = a.add_connection("recovery-secret-2", 3)
        scope_one = self.repo.scope(a.user_id, connection_one.id)
        scope_two = self.repo.scope(a.user_id, connection_two.id)
        account_expiry = iso(self.now + timedelta(minutes=20))
        self.assertTrue(scope_one.recovery_lock_acquire("operations_recovery", "one", account_expiry))
        self.assertTrue(scope_two.recovery_lock_acquire("operations_recovery", "two", account_expiry))

    def test_attempt_survives_database_reopen_as_interrupted(self):
        self.give(A, Plan.PRO)
        ctx = self.perms.authorize(A, Feature.EDIT_ITEMS)
        ctx.scope.operation_attempt_begin("pricing", "change-crashed")  # process died before finish
        path = self.db.path
        # Simulate a process restart using a newly opened Database/Repository.
        restarted_db = Database(path)
        restarted_db.migrate()
        restarted_repo = Repository(restarted_db, clock=lambda: self.now + timedelta(minutes=16))
        restarted_ctx = PermissionServiceForTest(restarted_repo, self.config).authorize(A, Feature.EDIT_ITEMS)
        counts = restarted_ctx.scope.operation_attempts_attention(
            iso(self.now + timedelta(minutes=16) - timedelta(minutes=15))
        )
        self.assertEqual(counts, {"failed": 0, "unknown": 0, "interrupted": 1})


class PermissionServiceForTest:
    """Keep the restart test independent from the original Repository connection object."""
    def __init__(self, repo, config):
        from core.permissions import PermissionService
        self._permissions = PermissionService(repo, config)

    def authorize(self, telegram_id, feature):
        return self._permissions.authorize(telegram_id, feature)


class RecoveryFlowTests(Base):
    def test_recovery_cannot_use_disabled_edit_through_another_feature(self):
        from dataclasses import replace
        from core.permissions import PermissionService, AccessDenied
        from core.bg_recovery import recover_connections

        self.give(A, Plan.PRO)
        cid = self.connect_test_account(A, "synthetic-price-shop")
        ctx = self.perms.authorize(A, Feature.EDIT_ITEMS).for_connection(cid)
        change = ctx.scope.price_enqueue("price-item", 100, 90, "manual")
        ctx.scope.price_claim_due(1, iso(self.now - timedelta(minutes=31)))
        perms = PermissionService(self.repo, replace(self.config, disabled_features=frozenset({"edit_items"})))
        with self.assertRaises(AccessDenied):
            perms.authorize(A, Feature.EDIT_ITEMS, audit=False)
        self.assertNotIn(Feature.EDIT_ITEMS, perms.authorize(A, Feature.RELIST_EXPIRED, audit=False).enabled_features)

        class Client:
            edits = []
            async def get_item(self, item_id):
                return {"id": item_id, "price": 100, "status": "APPROVED"}
            async def edit_item(self, item_id, payload):
                self.edits.append((item_id, payload))
        client = Client()
        class Manager:
            async def get_client(self, *args):
                return client
        recovery = RecoveryService(self.repo, pricing=PricingService(self.repo))
        asyncio.run(recover_connections(self.repo, perms, Manager(), recovery, startup=True))
        self.assertEqual(client.edits, [])
        self.assertEqual(ctx.scope.price_list()[0]["id"], change)
        self.assertNotEqual(ctx.scope.price_list()[0]["status"], "applied")

    def test_pricing_recovery_reads_before_write_and_does_not_duplicate(self):
        self.give(A, Plan.PRO)
        ctx = self.perms.authorize(A, Feature.EDIT_ITEMS)
        change_id = ctx.scope.price_enqueue("price-item", 100, 90, "manual")
        claimed = ctx.scope.price_claim_due(1, iso(self.now - timedelta(minutes=30)))
        self.assertEqual(claimed[0]["id"], change_id)

        class Client:
            edits = 0
            async def get_item(self, item_id):
                return {"id": item_id, "price": 90, "status": "APPROVED"}
            async def edit_item(self, item_id, payload):
                self.edits += 1

        client = Client()
        report = asyncio.run(PricingService(self.repo, sleep=lambda _: asyncio.sleep(0)).recover_stale(
            ctx, client, stale_before=iso(self.now)
        ))
        self.assertEqual(report["recovered"], 1)
        self.assertEqual(client.edits, 0)
        self.assertEqual(ctx.scope.price_list()[0]["status"], "applied")


    def test_restart_recovers_in_flight_price_after_database_reopen(self):
        self.give(A, Plan.PRO)
        ctx = self.perms.authorize(A, Feature.EDIT_ITEMS)
        change_id = ctx.scope.price_enqueue("crashed-price", 100, 90, "manual")
        self.assertEqual(ctx.scope.price_claim_due(1, iso(self.now - timedelta(minutes=30)))[0]["id"], change_id)

        restarted_db = Database(self.db.path)
        restarted_db.migrate()
        restart_time = self.now + timedelta(minutes=31)
        restarted_repo = Repository(restarted_db, clock=lambda: restart_time)
        restarted_perms = PermissionServiceForTest(restarted_repo, self.config)
        restarted_ctx = restarted_perms.authorize(A, Feature.EDIT_ITEMS)

        class Client:
            edits = 0
            async def get_item(self, item_id):
                return {"id": item_id, "price": 90, "status": "APPROVED"}
            async def edit_item(self, item_id, payload):
                self.edits += 1
                raise AssertionError("recovery must verify the already-applied price")

        client = Client()
        report = asyncio.run(PricingService(restarted_repo, sleep=lambda _: asyncio.sleep(0)).recover_stale(
            restarted_ctx, client, stale_before=iso(restart_time)
        ))
        self.assertEqual(report["recovered"], 1)
        self.assertEqual(client.edits, 0)
        self.assertEqual(restarted_ctx.scope.price_list()[0]["status"], "applied")

    def test_relist_recovery_verifies_current_status_without_republishing(self):
        self.give(A, Plan.START)
        ctx = self.perms.authorize(A, Feature.RELIST_EXPIRED)
        self.assertTrue(ctx.scope.relist_begin("expired-item"))
        ctx.scope.relist_finish("expired-item", "unknown", "interrupted")

        class Client:
            publishes = 0
            async def get_item(self, item_id):
                return {"id": item_id, "status": "APPROVED", "price": 100}
            async def publish_item(self, *args):
                self.publishes += 1

        client = Client()
        report = asyncio.run(RelistService(self.repo, sleep=lambda _: asyncio.sleep(0)).recover_pending(ctx, client))
        self.assertEqual(report["verified"], 1)
        self.assertEqual(ctx.scope.relist_get("expired-item")["status"], "verified")
        self.assertEqual(client.publishes, 0)

    def test_interrupted_customer_delivery_becomes_unknown_and_is_not_resent(self):
        self.give(A, Plan.ULTRA)
        self.connect_test_account(A)
        ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY)
        ctx.scope.set_customer_delivery_item("item-1", "secret-ref")
        delivery_id, created = self.repo.begin_customer_delivery(
            ctx.user_id, "deal-1", "item-1", "chat-1", "secret-ref", connection_id=ctx.scope.connection_id
        )
        self.assertTrue(created)
        self.assertIsNotNone(self.repo.claim_customer_delivery(delivery_id, ctx.user_id, connection_id=ctx.scope.connection_id))
        self.now += timedelta(minutes=11)

        class Client:
            sends = 0
            async def get_deal(self, deal_id):
                raise AssertionError("unknown delivery must not be retried")
            async def send_message(self, chat_id, text):
                self.sends += 1

        client = Client()
        service = CustomerDelivery(secret_store=object(), repo=self.repo, perms=self.perms, manager=self.delivery_manager())
        report = asyncio.run(service.recover(ctx, client))
        saved = self.repo.get_customer_delivery(ctx.user_id, "deal-1", ctx.scope.connection_id)
        self.assertEqual(report["interrupted"], 1)
        self.assertEqual(saved["status"], "unknown")
        self.assertEqual(client.sends, 0)


    def test_recreate_recovery_preserves_saved_copy_without_any_io(self):
        self.give(A, Plan.ULTRA)
        self.connect_test_account(A, "recovery-shop")
        ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)
        expected = {"name": "Existing copy", "price": 100, "description": "Description"}
        state, _ = ctx.scope.recreate_begin("old-item", json.dumps({"old": {"id": "old-item"}, "expected": expected}))
        self.assertEqual(state, "new")
        ctx.scope.recreate_update("old-item", "created", "saved-copy")

        class Client:
            status = "DRAFT"
            creates = 0
            publishes = 0
            async def get_item(self, item_id):
                if item_id == "saved-copy":
                    return {"id": item_id, **expected, "status": self.status}
                return {"id": item_id, "status": "APPROVED"}
            async def free_priority_status(self, item_id, price):
                return "free"
            async def publish_item(self, item_id, priority_id):
                self.publishes += 1
                self.status = "APPROVED"
            async def remove_item(self, item_id, expected_status=None):
                return item_id == "old-item" and expected_status == "APPROVED"
            async def create_recreated_item(self, *_args, **_kwargs):
                self.creates += 1
                return "duplicate-copy"

        from unittest.mock import Mock
        client = Mock(wraps=Client())
        service = RecreateService(sleep=lambda _: asyncio.sleep(0))
        before = ctx.scope.recreate_get("old-item")
        report = asyncio.run(service.recover_pending(ctx, client, force=True))
        self.assertEqual(client.mock_calls, [])
        self.assertEqual(report["done"], [])
        self.assertEqual(report["failed"], [])
        self.assertIn("вручную", report["stopped"])
        self.assertEqual(ctx.scope.recreate_get("old-item"), before)

    def test_interrupted_recreation_preserves_unknown_and_attempt_history(self):
        from unittest.mock import AsyncMock
        self.give(A, Plan.ULTRA)
        self.connect_test_account(A, "interrupted-shop")
        ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)
        ctx.scope.recreate_begin("old", "{}")
        ctx.scope.recreate_update("old", "unknown", error="TimeoutError")
        ctx.scope.operation_attempt_begin("recreate", "old")
        self.now += timedelta(hours=1)
        client, worker = AsyncMock(), AsyncMock()
        recovery = RecoveryService(self.repo, recreate=worker)

        def records():
            with self.db.tx(write=False) as db:
                return [[tuple(row) for row in db.execute("SELECT * FROM " + table)]
                        for table in ("operation_attempts", "recreate_operations")]

        before = records()
        for startup in (True, False):
            report = asyncio.run(recovery.recover(ctx, client, startup=startup))
            self.assertIn("вручную", report["recreate"]["stopped"])
            asyncio.run(RecreateService().recover_pending(ctx, client, force=startup))
            self.assertEqual(records(), before)
            self.assertEqual(worker.mock_calls, [])
            self.assertEqual(client.mock_calls, [])

    def test_seller_radar_reports_interrupted_recovery_attempt(self):
        self.give(A, Plan.ULTRA)
        ctx = self.perms.authorize(A, Feature.OPERATIONS_HEALTH)
        ctx.scope.operation_attempt_begin("recreate", "interrupted-copy")
        self.now += timedelta(minutes=16)
        service = OperationsHealthService(self.repo)
        snapshot = asyncio.run(service.snapshot(ctx))
        self.assertEqual(snapshot.recovery_interrupted, 1)
        incidents = asyncio.run(service.refresh_radar(ctx, snapshot))
        self.assertIn("recovery_interrupted", {row.incident_key for row in incidents})


    def test_service_autodelivery_records_per_delivery_recovery_attempt(self):
        ctx = self.perms.authorize_basic(1)  # OWNER
        delivery_id, created = self.repo.begin_delivery(
            "license-deal", "subscription-item", "buyer", "chat", "hashed-code", "1234",
            Plan.PRO, 30, "encrypted-code-ref"
        )
        self.assertTrue(created)

        class SecretStore:
            def get(self, ref, user_id):
                return "ONE-TIME-CODE"
            def delete(self, ref, user_id):
                return None

        class Client:
            messages = []

            async def get_deal(self, deal_id):
                return {"id": deal_id, "status": "PAID", "direction": "OUT", "quantity": None}

            async def send_message(self, chat_id, text):
                self.messages.append((chat_id, text))

        client = Client()
        service = AutoDelivery(self.repo, SecretStore(), self.config)
        self.assertEqual(asyncio.run(service.retry_due(ctx, client)), 1)
        self.assertEqual(ctx.scope.operation_attempts_attention(iso(self.now - timedelta(minutes=15))),
                         {"failed": 0, "unknown": 0, "interrupted": 0})
        with self.db.tx(write=False) as conn:
            row = conn.execute(
                "SELECT operation_key,status FROM operation_attempts WHERE operation_type='service_delivery'"
            ).fetchone()
        self.assertEqual((row["operation_key"], row["status"]), (str(delivery_id), "succeeded"))
        self.assertNotIn("ONE-TIME-CODE", row["operation_key"])

    def test_service_autodelivery_unknown_is_never_retried(self):
        ctx = self.perms.authorize_basic(1)
        delivery_id, created = self.repo.begin_delivery(
            "uncertain-deal", "subscription-item", "buyer", "chat", "hashed-code", "1234",
            Plan.PRO, 30, "encrypted-code-ref"
        )
        self.assertTrue(created)

        class SecretStore:
            def get(self, ref, user_id):
                return "ONE-TIME-CODE"
            def delete(self, ref, user_id):
                return None

        class Client:
            sends = 0

            async def get_deal(self, deal_id):
                return {"id": deal_id, "status": "PAID", "direction": "OUT", "quantity": None}

            async def send_message(self, chat_id, text):
                self.sends += 1
                raise RuntimeError("connection reset after request")

        client = Client()
        service = AutoDelivery(self.repo, SecretStore(), self.config)
        self.assertEqual(asyncio.run(service.retry_due(ctx, client)), 0)
        self.assertEqual(self.repo.get_delivery("uncertain-deal")["status"], "unknown")
        self.assertEqual(asyncio.run(service.retry_due(ctx, client)), 0)
        self.assertEqual(client.sends, 1)
        with self.db.tx(write=False) as conn:
            row = conn.execute(
                "SELECT status FROM operation_attempts WHERE operation_type='service_delivery' AND operation_key=?",
                (str(delivery_id),)
            ).fetchone()
        self.assertEqual(row["status"], "unknown")

    def test_parallel_recovery_is_rejected_by_sqlite_lease(self):
        self.give(A, Plan.PRO)
        ctx = self.perms.authorize(A, Feature.EDIT_ITEMS)
        entered, release = asyncio.Event(), asyncio.Event()

        class SlowPricing:
            async def recover_stale(self, *_args, **_kwargs):
                entered.set()
                await release.wait()
                return {"recovered": 0}

        service = RecoveryService(self.repo, pricing=SlowPricing())

        async def scenario():
            first = asyncio.create_task(service.recover(ctx, object()))
            await entered.wait()
            second = await service.recover(ctx, object())
            release.set()
            completed = await first
            return second, completed

        busy, completed = asyncio.run(scenario())
        self.assertEqual(busy["status"], "busy")
        self.assertEqual(completed["status"], "ok")
