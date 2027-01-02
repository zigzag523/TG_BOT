"""Regression tests for the atomic customer delivery queue claim (#31)."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import asyncio
from unittest.mock import patch
from pathlib import Path

from cryptography.fernet import Fernet

from core.permissions import Feature
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from database.repository import iso
from modules.customer_delivery import CustomerDelivery
from tests.base import A, B, Base


class CustomerDeliveryClaimTests(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        self.cid = self.connect_test_account(A, "claim-a")
        self.cid2 = self.connect_test_account(A, "claim-a2")
        self.other = self.repo.find_user_by_telegram_id(B).id
        self.uid = self.repo.find_user_by_telegram_id(A).id
        self.ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(self.cid)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key().decode())
        self.ref = self.secrets.put(self.uid, "synthetic payload")
        self.ctx.scope.set_customer_delivery_item("*", self.ref)

    def begin(self, deal_id):
        return self.repo.begin_customer_delivery(
            self.uid, deal_id, "item-1", "chat-1", self.ref, "*", self.cid,
        )[0]

    def claim(self, delivery_id, max_attempts=5):
        return self.repo.claim_customer_delivery(delivery_id, self.uid, max_attempts, self.cid)

    def test_terminal_states_and_attempt_limit(self):
        for status in ("unknown", "sent", "abandoned", "sending"):
            with self.subTest(status=status):
                did = self.begin(status)
                if status == "sending":
                    self.assertIsNotNone(self.claim(did))
                else:
                    self.repo.finish_customer_delivery(did, self.uid, status, connection_id=self.cid)
                before = self.repo.get_customer_delivery(self.uid, status, self.cid)
                self.assertIsNone(self.claim(did))
                self.assertEqual(self.repo.get_customer_delivery(self.uid, status, self.cid), before)
        did = self.begin("limit")
        self.assertIsNotNone(self.claim(did, 1))
        self.repo.finish_customer_delivery(did, self.uid, "failed", connection_id=self.cid)
        self.assertIsNone(self.claim(did, 1))

    def test_backoff_and_known_unsent_retry(self):
        did = self.begin("retry")
        self.assertEqual(self.claim(did)["attempts"], 1)
        self.repo.finish_customer_delivery(
            did, self.uid, "failed", "get_deal_failed",
            iso(self.now + timedelta(minutes=5)), self.cid,
        )
        self.assertIsNone(self.claim(did))
        self.now += timedelta(minutes=5)
        self.assertEqual(self.claim(did)["attempts"], 2)

    def test_exact_owner_connection_including_null(self):
        did = self.begin("scoped")
        self.assertIsNone(self.repo.claim_customer_delivery(did, self.other, connection_id=self.cid))
        self.assertIsNone(self.repo.claim_customer_delivery(did, self.uid, connection_id=self.cid2))
        self.assertIsNone(self.repo.claim_customer_delivery(did, self.uid))
        self.assertIsNotNone(self.claim(did))
        self.repo.finish_customer_delivery(did, self.uid, "failed", connection_id=self.cid)
        self.assertEqual(self.repo.due_customer_deliveries(self.uid), [])
        self.assertEqual(self.repo.due_customer_deliveries(self.uid, connection_id=self.cid2), [])
        self.assertEqual(self.repo.due_customer_deliveries(self.uid, connection_id=self.cid), [])
        self.assertIsNone(self.claim(did))
        legacy, _ = self.repo.begin_customer_delivery(self.uid, "legacy", "item", "chat", self.ref)
        self.assertIsNone(self.claim(legacy))
        self.assertIsNone(self.repo.claim_customer_delivery(legacy, self.uid))

    def test_concurrent_claim_has_one_winner(self):
        did = self.begin("concurrent")
        with ThreadPoolExecutor(max_workers=6) as pool:
            claimed = list(pool.map(self.claim, [did] * 12))
        self.assertEqual(sum(record is not None for record in claimed), 1)
        self.assertEqual(self.repo.get_customer_delivery(self.uid, "concurrent", self.cid)["attempts"], 1)

    def test_unknown_between_precheck_and_claim_never_sends(self):
        deal = dict(id="race", item_id="item-1", item_name="Fixture", chat_id="chat-1",
                    direction="OUT", status="PAID")
        sends = []

        class Client:
            async def get_deal(self, _id):
                return dict(deal)

            async def send_message(self, chat, payload):
                sends.append((chat, payload))

        client = Client()
        manager = self.delivery_manager()
        self.cache_delivery_client(manager, self.ctx, client)
        original = self.repo.claim_customer_delivery

        def race(delivery_id, user_id, max_attempts=5, connection_id=None, **kwargs):
            self.repo.finish_customer_delivery(
                delivery_id, user_id, "unknown", "concurrent_unknown", connection_id=connection_id,
            )
            return original(delivery_id, user_id, max_attempts, connection_id, **kwargs)

        with patch.object(self.repo, "claim_customer_delivery", new=race):
            result = asyncio.run(CustomerDelivery(self.secrets, self.repo, perms=self.perms, manager=manager).handle(self.ctx, client, deal))
        self.assertEqual(result, "unknown")
        self.assertEqual(sends, [])
        record = self.repo.get_customer_delivery(self.uid, "race", self.cid)
        self.assertEqual((record["status"], record["attempts"]), ("unknown", 0))
