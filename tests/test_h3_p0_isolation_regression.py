"""H3 P0 isolation / one-time regression probes for #29 and #31.

All fixtures are synthetic: temporary SQLite, fake Playerok clients, fake
listener/factory and a signed local Mini App initData. No live Telegram or
Playerok operations are performed and no real secrets are used.

These tests assert the safe behavior described by the current #29/#31
findings. On the pinned base SHA they are expected to expose the outstanding
defects; do not weaken them to match the pre-fix behavior.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from bot.miniapp.server import MiniAppJobManager, create_app
from config import Config
from core.connections import ConnectionManager
from core.permissions import Feature
from core.secret_store import EncryptedFileSecretStore
from database.jobs import MiniAppJobStore
from database.models import Plan
from database.repository import DeliveryStockEmpty
from modules.auto_confirm import AutoConfirm
from modules.customer_delivery import CustomerDelivery
from playerok.listener import ListenerManager
from tests.base import A, B, OWNER, Base


TOKEN = "123456789:unit-test-token-not-real"


def _signed_init_data(user_id: int = A, auth_date: int | None = None) -> str:
    fields = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "user": json.dumps({"id": user_id, "first_name": "Synthetic"},
                           separators=(",", ":")),
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


async def _fake_sleep(_delay: float) -> None:
    await asyncio.sleep(0.01)


class _StoreClient:
    """Minimal fake Playerok client; records sends instead of calling anything."""

    def __init__(self, creds: str, factory: "_StoreFactory") -> None:
        self.creds = creds
        self.factory = factory
        self.sent: list[tuple[str, str]] = []
        self.deals: dict[str, dict] = {}

    async def run_deal_events(self, on_deal, on_message=None) -> None:
        for event in self.factory.events.get(self.creds, []):
            await on_deal(dict(event))
        await asyncio.Event().wait()

    async def list_my_deals(self, cursor=None, first=20) -> dict:
        return {"items": [], "has_next": False, "end_cursor": None}

    async def get_deal(self, deal_id: str) -> dict:
        value = self.deals.get(str(deal_id))
        if value is None:
            value = self.factory.deals.get(str(deal_id), {})
        return dict(value)

    async def send_message(self, chat_id: str, text: str) -> None:
        self.sent.append((str(chat_id), str(text)))

    async def list_chats(self, cursor=None, first=20) -> dict:
        return dict(self.factory.chat_pages.get(
            self.creds, {"items": [], "has_next": False, "end_cursor": None}
        ))

    async def get_balance(self) -> dict:
        return {"available": 100, "frozen": 0, "value": 100}

    async def whoami(self) -> str:
        return {"tok-store-1": "acc-store-1", "tok-store-2": "acc-store-2"}.get(
            self.creds, "acc-" + self.creds
        )


class _StoreFactory:
    def __init__(self) -> None:
        self.events: dict[str, list[dict]] = {}
        self.chat_pages: dict[str, dict] = {}
        self.deals: dict[str, dict] = {}
        self.clients: dict[str, _StoreClient] = {}
        self.calls: list[str] = []

    async def create(self, creds: str) -> _StoreClient:
        self.calls.append(creds)
        client = _StoreClient(creds, self)
        self.clients[creds] = client
        return client


class ListenerScopeRegressionTests(Base):
    """#29: event from store 1 must never inherit the active UI store 2 scope."""

    def setUp(self) -> None:
        super().setUp()
        self.give(A, Plan.ULTRA, 30)
        self.secrets = EncryptedFileSecretStore(
            Path(self.tmp.name) / "secrets", Fernet.generate_key().decode()
        )
        self.factory = _StoreFactory()
        self.mgr = ConnectionManager(self.repo, self.secrets, self.factory, self.config)
        self.lm = ListenerManager(
            self.repo, self.mgr, self.perms, sleep=_fake_sleep, sync_page_pause=0,
        )
        self.uid = self.repo.find_user_by_telegram_id(A).id

        async def connect() -> tuple[int, int]:
            basic = self.perms.authorize_basic(A)
            first = await self.mgr.add_connection_async(basic, "tok-store-1")
            second = await self.mgr.add_connection_async(basic, "tok-store-2")
            scope = self.perms.authorize_basic(A).scope
            self.assertTrue(scope.set_connection_status(first, "active", "acc-store-1"))
            self.assertTrue(scope.set_connection_status(second, "active", "acc-store-2"))
            return first, second

        self.store1, self.store2 = asyncio.run(connect())

    def _configure_delivery(self, connection_id: int, code: str) -> None:
        ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(connection_id)
        marker = self.secrets.put(self.uid, f"template-{code}")
        ctx.scope.set_customer_delivery_item("*", marker)
        asyncio.run(CustomerDelivery(self.secrets, self.repo).add_stock(ctx, "*", [code]))

    def test_chat_resolve_cache_must_include_connection_id(self) -> None:
        self.factory.chat_pages["tok-store-1"] = {
            "items": [{"id": "chat-store-1", "deal_ids": ["shared-deal"]}],
            "has_next": False, "end_cursor": None,
        }
        self.factory.chat_pages["tok-store-2"] = {
            "items": [{"id": "chat-store-2", "deal_ids": ["shared-deal"]}],
            "has_next": False, "end_cursor": None,
        }
        payload = {"id": "shared-deal", "buyer_id": "buyer-1"}

        async def scenario() -> tuple[str | None, str | None]:
            ctx1 = self.perms.authorize_basic(A).for_connection(self.store1)
            ctx2 = self.perms.authorize_basic(A).for_connection(self.store2)
            client1 = await self.mgr.get_client(ctx1, self.store1)
            client2 = await self.mgr.get_client(ctx2, self.store2)
            first = await self.lm._resolve_chat(ctx1, client1, payload)
            second = await self.lm._resolve_chat(ctx2, client2, payload)
            return first, second

        first, second = asyncio.run(scenario())
        self.assertEqual(first, "chat-store-1")
        self.assertEqual(second, "chat-store-2")

    def test_listener_event_uses_originating_connection_not_active_ui_store(self) -> None:
        self._configure_delivery(self.store1, "CODE-STORE-1")
        self._configure_delivery(self.store2, "CODE-STORE-2")
        # The UI has store 2 selected while the WebSocket event arrived on store 1.
        self.assertTrue(self.perms.authorize_basic(A).scope.set_active_connection(self.store2))
        deal = {
            "id": "shared-deal", "status": "PAID", "direction": "OUT",
            "item_name": "Товар", "item_price": 100.0,
            "item_id": "shared-item", "chat_id": "chat-store-1",
            "buyer_id": "buyer-1",
        }
        self.factory.deals["shared-deal"] = dict(deal)
        self.factory.events["tok-store-1"] = [dict(deal)]
        self.lm.customer_delivery = CustomerDelivery(self.secrets, self.repo)

        async def scenario() -> _StoreClient:
            ctx1 = self.perms.authorize_basic(A).for_connection(self.store1)
            await self.lm.start(ctx1, self.store1)
            client1 = await self.mgr.get_client(ctx1, self.store1)
            for _ in range(200):
                if client1.sent:
                    break
                await asyncio.sleep(0.01)
            await self.lm.stop_all()
            return client1

        client1 = asyncio.run(scenario())
        client2 = self.factory.clients.get("tok-store-2")
        self.assertEqual(
            client1.sent, [("chat-store-1", "CODE-STORE-1")],
            "event from store 1 was delivered with the template/stock of the active store 2",
        )
        self.assertEqual(client2.sent if client2 is not None else [], [])
        row_store1 = self.repo.get_customer_delivery(self.uid, "shared-deal", self.store1)
        row_store2 = self.repo.get_customer_delivery(self.uid, "shared-deal", self.store2)
        self.assertIsNotNone(row_store1)
        self.assertIsNone(row_store2)
        summary1 = self.perms.authorize_basic(A).for_connection(self.store1).scope.customer_delivery_stock_summary()
        summary2 = self.perms.authorize_basic(A).for_connection(self.store2).scope.customer_delivery_stock_summary()
        self.assertEqual((summary1[0]["sent"], summary1[0]["available"]), (1, 0))
        self.assertEqual((summary2[0]["sent"], summary2[0]["available"]), (0, 1))


class ContextSettingsScopeTests(Base):
    """#29: trading automation settings must not silently leak across stores."""

    def setUp(self) -> None:
        super().setUp()
        self.give(A, Plan.ULTRA, 30)
        self.store1 = self.connect_test_account(A, "settings-store-1")
        self.store2 = self.connect_test_account(A, "settings-store-2")

    def test_auto_confirm_toggle_is_not_shared_between_stores(self) -> None:
        ctx1 = self.perms.authorize(A, Feature.AUTO_CONFIRM).for_connection(self.store1)
        ctx2 = self.perms.authorize(A, Feature.AUTO_CONFIRM).for_connection(self.store2)
        asyncio.run(AutoConfirm().set_enabled(ctx1, True))
        self.assertTrue(ctx1.scope.get_settings().get("auto_confirm_enabled") is True)
        self.assertIsNot(
            ctx2.scope.get_settings().get("auto_confirm_enabled"), True,
            "auto_confirm_enabled written for store 1 is visible in store 2",
        )


class CustomerDeliveryOneTimeRegressionTests(Base):
    """#31: unknown delivery must be immutable; sent/unknown codes never reused."""

    def setUp(self) -> None:
        super().setUp()
        self.give(A, Plan.ULTRA, 30)
        self.give(B, Plan.ULTRA, 30)
        self.cid_a = self.connect_test_account(A, "delivery-store-a1")
        self.cid_a2 = self.connect_test_account(A, "delivery-store-a2")
        self.cid_b = self.connect_test_account(B, "delivery-store-b")
        self.uid_a = self.repo.find_user_by_telegram_id(A).id
        self.uid_b = self.repo.find_user_by_telegram_id(B).id
        self.ctx_a = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(self.cid_a)
        self.ctx_a2 = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(self.cid_a2)
        self.ctx_b = self.perms.authorize(B, Feature.AUTO_DELIVERY).for_connection(self.cid_b)
        self.secrets = EncryptedFileSecretStore(
            Path(self.tmp.name) / "secrets", Fernet.generate_key().decode()
        )
        self.delivery = CustomerDelivery(self.secrets, self.repo)

    def _template(self, ctx, payload: str = "TEMPLATE-FALLBACK") -> str:
        ref = self.secrets.put(ctx.user_id, payload)
        ctx.scope.set_customer_delivery_item("*", ref)
        return ref

    def test_claim_customer_delivery_rejects_unknown_status(self) -> None:
        ref = self._template(self.ctx_a)
        delivery_id, _created = self.repo.begin_customer_delivery(
            self.uid_a, "unknown-deal", "item-1", "chat-1", ref, "*", self.cid_a,
        )
        self.repo.finish_customer_delivery(
            delivery_id, self.uid_a, "unknown", "concurrent_unknown", connection_id=self.cid_a,
        )
        claimed = self.repo.claim_customer_delivery(delivery_id, self.uid_a, connection_id=self.cid_a)
        self.assertIsNone(claimed, "unknown delivery must be held/reconciled, never reclaimed")

    def test_unknown_outcome_between_check_and_claim_never_resends_code(self) -> None:
        ref = self._template(self.ctx_a, "ONE-TIME-CODE")
        delivery_id, created = self.repo.begin_customer_delivery(
            self.uid_a, "race-deal", "item-1", "chat-1", ref, "*", self.cid_a,
        )
        self.assertTrue(created)
        deal = {
            "id": "race-deal", "item_id": "item-1", "item_name": "Товар",
            "chat_id": "chat-1", "direction": "OUT", "status": "PAID",
        }
        sent: list[tuple[str, str]] = []

        class Client:
            async def get_deal(self, _deal_id: str) -> dict:
                return dict(deal)

            async def send_message(self, chat_id: str, text: str) -> None:
                sent.append((chat_id, text))

        original_claim = self.repo.claim_customer_delivery

        def claim_after_external_unknown(delivery_id, user_id, max_attempts=5, connection_id=None):
            # Simulate the concurrent actor that records unknown after the
            # caller's separate status read and before the claim transaction.
            self.repo.finish_customer_delivery(
                delivery_id, user_id, "unknown", "concurrent_unknown", connection_id=connection_id,
            )
            return original_claim(delivery_id, user_id, max_attempts, connection_id)

        with patch.object(self.repo, "claim_customer_delivery", new=claim_after_external_unknown):
            result = asyncio.run(self.delivery.handle(self.ctx_a, Client(), deal))
        self.assertEqual(result, "unknown")
        self.assertEqual(sent, [], "a code was sent again after the delivery became unknown")
        row = self.repo.get_customer_delivery(self.uid_a, "race-deal", self.cid_a)
        self.assertEqual(row["status"], "unknown")

    def test_sent_and_unknown_stock_codes_are_never_reused(self) -> None:
        self._template(self.ctx_a)
        added = asyncio.run(self.delivery.add_stock(self.ctx_a, "*", ["CODE-ONE", "CODE-TWO"]))
        self.assertEqual(added["available"], 2)
        sent: list[tuple[str, str]] = []

        class OkClient:
            async def get_deal(self, deal_id: str) -> dict:
                return {
                    "id": deal_id, "item_id": "item-1", "item_name": "Товар",
                    "chat_id": "chat-1", "direction": "OUT", "status": "PAID",
                }

            async def send_message(self, chat_id: str, text: str) -> None:
                sent.append((chat_id, text))

        class FailAfterSendAttempt:
            async def get_deal(self, deal_id: str) -> dict:
                return {
                    "id": deal_id, "item_id": "item-1", "item_name": "Товар",
                    "chat_id": "chat-1", "direction": "OUT", "status": "PAID",
                }

            async def send_message(self, _chat_id: str, _text: str) -> None:
                raise RuntimeError("network outcome unknown")

        deal1 = {"id": "deal-1", "item_id": "item-1", "item_name": "Товар",
                 "chat_id": "chat-1", "direction": "OUT", "status": "PAID"}
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx_a, OkClient(), deal1)), "sent")
        self.assertEqual(sent, [("chat-1", "CODE-ONE")])
        # Duplicate event for an already sent deal must not send the code again.
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx_a, OkClient(), deal1)), "sent")
        self.assertEqual(len(sent), 1)

        deal2 = dict(deal1, id="deal-2")
        self.assertEqual(
            asyncio.run(self.delivery.handle(self.ctx_a, FailAfterSendAttempt(), deal2)),
            "unknown",
        )
        self.assertEqual(
            asyncio.run(self.delivery.retry_failed(self.ctx_a, OkClient())), 0,
            "unknown delivery must not be retried automatically",
        )
        self.assertEqual(len(sent), 1)
        with self.assertRaises(DeliveryStockEmpty):
            self.repo.begin_customer_delivery(
                self.uid_a, "deal-3", "item-1", "chat-1",
                self._template(self.ctx_a), "*", self.cid_a,
            )
        summary = self.ctx_a.scope.customer_delivery_stock_summary()[0]
        self.assertEqual((summary["sent"], summary["unknown"], summary["available"]), (1, 1, 0))

    def test_wrong_connection_or_other_seller_cannot_claim_or_send(self) -> None:
        ref = self._template(self.ctx_a)
        delivery_id, _created = self.repo.begin_customer_delivery(
            self.uid_a, "owned-deal", "item-1", "chat-1", ref, "*", self.cid_a,
        )
        self.repo.finish_customer_delivery(
            delivery_id, self.uid_a, "failed", "network", None, connection_id=self.cid_a,
        )
        sent: list[tuple[str, str]] = []

        class WrongClient:
            async def get_deal(self, _deal_id: str) -> dict:
                return {"id": "owned-deal", "item_id": "item-1", "direction": "OUT", "status": "PAID"}

            async def send_message(self, chat_id: str, text: str) -> None:
                sent.append((chat_id, text))

        self.assertIsNone(self.repo.claim_customer_delivery(
            delivery_id, self.uid_a, connection_id=self.cid_a2,
        ))
        self.assertIsNone(self.repo.claim_customer_delivery(
            delivery_id, self.uid_b, connection_id=self.cid_b,
        ))
        self.assertEqual(asyncio.run(self.delivery.retry_failed(self.ctx_a2, WrongClient())), 0)
        self.assertEqual(asyncio.run(self.delivery.retry_failed(self.ctx_b, WrongClient())), 0)
        self.assertEqual(sent, [])
        row = self.repo.get_customer_delivery(self.uid_a, "owned-deal", self.cid_a)
        self.assertEqual((row["status"], row["attempts"]), ("failed", 0))


class JobIsolationRegressionTests(Base):
    """#29: job identity must bind connection/params; job reads need fresh auth."""

    def setUp(self) -> None:
        super().setUp()
        self.give(A, Plan.ULTRA, 30)

    def test_store_idempotency_key_must_be_scoped_by_connection(self) -> None:
        store1 = self.connect_test_account(A, "job-store-1")
        store2 = self.connect_test_account(A, "job-store-2")
        store = MiniAppJobStore(self.db, clock=lambda: self.now)
        self.assertTrue(store.create(
            "job-a", A, "promotion_purchase", idempotency_key="same-request-id",
            connection_id=store1,
        ))
        self.assertTrue(
            store.create(
                "job-b", A, "promotion_purchase", idempotency_key="same-request-id",
                connection_id=store2,
            ),
            "same idempotency key in another store collapsed onto the first store job",
        )
        self.assertEqual(store.get(A, "job-b")["connection_id"], store2)

    def test_job_manager_does_not_reuse_key_for_different_request_payload(self) -> None:
        store = MiniAppJobStore(self.db, clock=lambda: self.now)
        manager = MiniAppJobManager(store=store)

        async def scenario():
            calls: list[str] = []

            async def first():
                calls.append("store-1")
                return {"message": "store-1"}

            async def second():
                calls.append("store-2")
                return {"message": "store-2"}

            one = manager.start(A, "deal_problem_report", first, idempotency_key="req-1")
            for _ in range(50):
                await asyncio.sleep(0.01)
                if manager.get(A, one["job_id"])["status"] != "running":
                    break
            two = manager.start(A, "deal_problem_report", second, idempotency_key="req-1")
            for _ in range(50):
                await asyncio.sleep(0.01)
                if manager.get(A, two["job_id"])["status"] != "running":
                    break
            await manager.close()
            return one, two, calls

        one, two, calls = asyncio.run(scenario())
        self.assertFalse(two["reused"])
        self.assertNotEqual(one["job_id"], two["job_id"])
        self.assertEqual(calls, ["store-1", "store-2"])

    def _job_client(self):
        config = Config(
            db_path=self.db.path, owner_telegram_id=OWNER, license_pepper="p" * 32,
            telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600,
        )
        service = SimpleNamespace(repo=self.repo, perms=self.perms)
        return TestClient(TestServer(create_app(config, service)))

    def test_job_status_denied_after_user_blocked(self) -> None:
        store = MiniAppJobStore(self.db, clock=lambda: self.now)
        store.create("job-blocked", A, "promotion_purchase", connection_id=1)
        store.finish("job-blocked", "succeeded", {"message": "secret-result"})
        user = self.repo.find_user_by_telegram_id(A)
        self.users.set_blocked(OWNER, user.id, True)

        async def scenario():
            client = self._job_client()
            await client.start_server()
            try:
                response = await client.get(
                    "/api/jobs/job-blocked",
                    headers={"Authorization": "tma " + _signed_init_data(A)},
                )
                return response.status, await response.text()
            finally:
                await client.close()

        status, body = asyncio.run(scenario())
        self.assertIn(status, (401, 403, 404), body)

    def test_job_status_denied_after_feature_subscription_expired(self) -> None:
        store = MiniAppJobStore(self.db, clock=lambda: self.now)
        store.create("job-expired", A, "promotion_purchase", connection_id=1)
        store.finish("job-expired", "succeeded", {"message": "secret-result"})
        self.now = self.now.replace(year=self.now.year + 1)

        async def scenario():
            client = self._job_client()
            await client.start_server()
            try:
                response = await client.get(
                    "/api/jobs/job-expired",
                    headers={"Authorization": "tma " + _signed_init_data(A)},
                )
                return response.status, await response.text()
            finally:
                await client.close()

        status, body = asyncio.run(scenario())
        self.assertIn(status, (401, 403, 404), body)


if __name__ == "__main__":
    unittest.main()
