import unittest
from pathlib import Path

from cryptography.fernet import Fernet

from bot.service import BotService
from core.connections import ConnectionManager
from core.permissions import Feature, PermissionService
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from tests.base import A, B, Base


class BuyerClient:
    def __init__(self):
        self.deals = {}
        self.sent_messages = []
        self.closed = False

    async def whoami(self):
        return "buyer-test-account"

    async def close(self):
        self.closed = True

    async def get_chat(self, chat_id):
        if chat_id != "chat-A":
            raise ValueError("chat not found")
        return {"id": chat_id, "deal_ids": ["deal-confirm", "deal-refund"]}

    async def send_message(self, chat_id, text):
        if chat_id != "chat-A":
            raise ValueError("chat not found")
        self.sent_messages.append((chat_id, text))

    async def get_deal(self, deal_id):
        deal = self.deals.get(deal_id)
        if deal is None:
            raise ValueError("deal not found")
        return dict(deal)

    async def confirm_deal(self, deal_id):
        deal = self.deals[deal_id]
        if deal["direction"] != "OUT" or deal["status"] != "SENT":
            raise ValueError("cannot confirm")
        deal["status"] = "CONFIRMED"
        return dict(deal)

    async def rollback_deal(self, deal_id):
        deal = self.deals[deal_id]
        if deal["direction"] != "OUT" or deal["status"] not in {"PAID", "PENDING", "SENT"}:
            raise ValueError("cannot refund")
        deal["status"] = "ROLLED_BACK"
        return dict(deal)


class BuyerFactory:
    def __init__(self, client):
        self.client = client

    async def create(self, credentials):
        return self.client


class TestBuyerActions(Base, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.setUp(self)
        self.give(A, Plan.START, 30)
        self.client = BuyerClient()
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key().decode())
        self.connections = ConnectionManager(self.repo, self.secrets, BuyerFactory(self.client), self.config)
        self.ctx = self.perms.authorize(A, Feature.NEW_SALES)

    async def make_service(self):
        await self.connections.add_connection_async(self.ctx, "fake-account-token")
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.connections, self.config)

    async def test_reply_is_scoped_to_connected_account_and_sends_text(self):
        await self.make_service()
        prompt = await self.svc.buyer_reply_start(A, "chat-A")
        self.assertIn("Ответ покупателю", prompt.text)
        self.assertTrue(self.svc.dialog_active(A))
        sent = await self.svc.dialog_input(A, "Здравствуйте, сейчас проверю.")
        self.assertIn("✅", sent.text)
        self.assertEqual(self.client.sent_messages, [("chat-A", "Здравствуйте, сейчас проверю.")])
        self.assertFalse(self.svc.dialog_active(A))

    async def test_confirm_checks_fresh_status_before_write(self):
        await self.make_service()
        self.client.deals["deal-confirm"] = {"id": "deal-confirm", "direction": "OUT", "status": "PAID"}
        early = await self.svc.buyer_confirm(A, "deal-confirm")
        self.assertIn("после передачи", early.text)
        self.assertEqual(self.client.deals["deal-confirm"]["status"], "PAID")
        self.client.deals["deal-confirm"]["status"] = "SENT"
        done = await self.svc.buyer_confirm(A, "deal-confirm")
        self.assertIn("подтверждена", done.text)
        self.assertEqual(self.client.deals["deal-confirm"]["status"], "CONFIRMED")

    async def test_refund_has_separate_confirmation_and_rechecks_status(self):
        await self.make_service()
        self.client.deals["deal-refund"] = {"id": "deal-refund", "direction": "OUT", "status": "SENT"}
        preview = await self.svc.buyer_refund_prepare(A, "deal-refund")
        self.assertIn("Подтвердите возврат", preview.text)
        self.assertEqual(len(preview.menu), 2)
        done = await self.svc.buyer_refund(A, "deal-refund")
        self.assertIn("ROLLED_BACK", done.text)
        self.assertEqual(self.client.deals["deal-refund"]["status"], "ROLLED_BACK")

    async def test_user_without_own_connection_cannot_send_to_another_chat(self):
        await self.make_service()
        self.give(B, Plan.START, 30)
        denied = await self.svc.buyer_reply_start(B, "chat-A")
        self.assertIn("подключите", denied.text.lower())
        self.assertEqual(self.client.sent_messages, [])

    async def test_refund_unknown_outcome_keeps_claim_and_never_blindly_replays(self):
        from unittest.mock import AsyncMock
        from core.connections import ClientTransientError

        await self.make_service()
        self.client.deals["deal-refund"] = {"id": "deal-refund", "direction": "OUT", "status": "PAID"}
        # Playerok may have accepted the refund while the read side still shows PAID.
        self.client.rollback_deal = AsyncMock(side_effect=ClientTransientError("timeout"))
        first = await self.svc.buyer_refund(A, "deal-refund")
        second = await self.svc.buyer_refund(A, "deal-refund")
        self.assertIn("неизвест", first.text.lower())
        self.assertIn("проверьте", second.text.lower())
        self.assertEqual(self.client.rollback_deal.await_count, 1)

    async def test_confirmation_unknown_outcome_keeps_claim(self):
        from unittest.mock import AsyncMock
        from core.connections import ClientTransientError

        await self.make_service()
        self.client.deals["deal-confirm"] = {"id": "deal-confirm", "direction": "OUT", "status": "SENT"}
        self.client.confirm_deal = AsyncMock(side_effect=ClientTransientError("timeout"))
        await self.svc.buyer_confirm(A, "deal-confirm")
        await self.svc.buyer_confirm(A, "deal-confirm")
        self.assertEqual(self.client.confirm_deal.await_count, 1)

    async def test_refund_explicit_pre_send_failure_releases_claim(self):
        from unittest.mock import AsyncMock
        from core.connections import ClientNotSent

        await self.make_service()
        self.client.deals["deal-refund"] = {"id": "deal-refund", "direction": "OUT", "status": "PAID"}
        self.client.rollback_deal = AsyncMock(side_effect=[ClientNotSent("before send"),
                                                            {"status": "ROLLED_BACK"}])
        await self.svc.buyer_refund(A, "deal-refund")
        result = await self.svc.buyer_refund(A, "deal-refund")
        self.assertIn("ROLLED_BACK", result.text)
        self.assertEqual(self.client.rollback_deal.await_count, 2)
