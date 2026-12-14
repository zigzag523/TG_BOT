from __future__ import annotations

import asyncio
from types import SimpleNamespace

from bot.service import BotService
from core.permissions import Feature
from database.models import Plan
from tests.base import A, B, Base


class EditableClient:
    def __init__(self):
        self.items = {
            "item-a": {"id": "item-a", "name": "Premium access account", "price": 150,
                       "status": "ACTIVE", "description": "Исходное описание карточки товара."}
        }
        self.edits: list[tuple[str, dict]] = []

    async def get_item(self, item_id: str):
        if item_id not in self.items:
            raise ValueError("not_found")
        return dict(self.items[item_id])

    async def edit_item(self, item_id: str, changes: dict):
        self.edits.append((item_id, dict(changes)))
        self.items[item_id].update(changes)
        return dict(self.items[item_id])


class Stage84ServiceTests(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.connection_id = self.connect_test_account(A, "stage84-card")
        self.client = EditableClient()
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.repo = self.repo
        self.service.connections = SimpleNamespace(
            get_client=lambda ctx, connection_id: self._get_client(ctx, connection_id)
        )
        self.service._ctx = lambda telegram_id: self.perms.authorize_basic(telegram_id)
        self.service._active_conn = BotService._active_conn
        self.service._miniapp_card_pending = {}

    async def _get_client(self, ctx, connection_id):
        if ctx.telegram_id != A or connection_id != self.connection_id:
            raise AssertionError("cross-account client access")
        return self.client

    def test_card_draft_needs_fresh_confirm_and_is_idempotent(self):
        async def scenario():
            preview = await self.service.miniapp_card_draft_preview(
                A, "item-a", "Выдача выполняется автоматически. Поддержка включена."
            )
            token = preview["confirmation_token"]
            self.assertIn("Исходное описание", preview["draft"])
            result = await self.service.miniapp_card_draft_confirm(A, token)
            self.assertEqual(result["status"], "updated")
            self.assertEqual(len(self.client.edits), 1)
            self.assertEqual((await self.client.get_item("item-a"))["description"], preview["draft"])
            with self.assertRaises(ValueError):
                await self.service.miniapp_card_draft_confirm(A, token)
            self.assertEqual(len(self.client.edits), 1)
        asyncio.run(scenario())

    def test_card_draft_rejects_changed_description_after_preview(self):
        async def scenario():
            preview = await self.service.miniapp_card_draft_preview(A, "item-a", "Доставка цифровая.")
            self.client.items["item-a"]["description"] = "Описание изменено извне после предпросмотра."
            with self.assertRaises(ValueError):
                await self.service.miniapp_card_draft_confirm(A, preview["confirmation_token"])
            self.assertEqual(self.client.edits, [])
        asyncio.run(scenario())

    def test_card_review_only_reads_current_own_item(self):
        async def scenario():
            reviewed = await self.service.miniapp_card_review(A, "item-a")
            self.assertEqual(reviewed["item_id"], "item-a")
            with self.assertRaises(ValueError):
                await self.service.miniapp_card_review(A, "someone-elses-item")
        asyncio.run(scenario())
