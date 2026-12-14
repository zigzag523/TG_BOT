import asyncio
import unittest
from pathlib import Path
from cryptography.fernet import Fernet

from bot.service import BotService
from config import Config
from core.connections import ConnectionManager
from core.permissions import Feature, PermissionService
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from tests.base import A, B, Base


class BulkClient:
    def __init__(self, account_id="playerok-account"):
        self.account_id = account_id
        self.items = {
            "item-a": {"id": "item-a", "name": "Alpha", "price": 10.0, "description": "old", "status": "APPROVED"},
            "item-b": {"id": "item-b", "name": "Beta", "price": 20.0, "description": "old", "status": "APPROVED"},
        }
        self.calls = []

    async def whoami(self):
        return self.account_id

    async def close(self):
        pass

    async def get_item(self, item_id):
        if item_id not in self.items:
            raise ValueError("not found")
        return dict(self.items[item_id])

    async def edit_item(self, item_id, changes):
        self.calls.append((item_id, dict(changes)))
        self.items[item_id].update(changes)
        return dict(self.items[item_id])


class BulkFactory:
    def __init__(self, client):
        self.client = client
        self.clients_by_credentials = {}

    async def create(self, credentials):
        return self.clients_by_credentials.get(credentials, self.client)


class TestBulkManage(Base, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.setUp(self)
        self.give(A, Plan.ULTRA)
        self.client = BulkClient()
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key().decode())
        self.factory = BulkFactory(self.client)
        self.mgr = ConnectionManager(self.repo, self.secrets, self.factory, self.config)
        self.ctx = self.perms.authorize(A, Feature.BULK_MANAGE)
        self.mgr.add_connection(self.ctx, "private-test-token")
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config)
        self.svc.api_pause = 0

    async def test_preview_does_not_change_items_and_confirmation_executes(self):
        preview = await self.svc.bulk_edit_preview(A, "item-a,item-b", "price", "250")
        self.assertEqual(self.client.items["item-a"]["price"], 10.0)
        self.assertEqual(self.client.items["item-b"]["price"], 20.0)
        self.assertIn("Предварительный просмотр", preview.text)
        self.assertEqual(len(preview.menu), 2)
        key = preview.menu[0][1]
        result = await self.svc.callback_async(A, key)
        self.assertIn("2 из 2", result.text)
        self.assertEqual(self.client.items["item-a"]["price"], 250.0)
        self.assertEqual(self.client.items["item-b"]["price"], 250.0)
        again = await self.svc.callback_async(A, key)
        self.assertIn("уже использовано", again.text)
        self.assertEqual(len(self.client.calls), 2)

    async def test_other_user_cannot_consume_or_confirm_pending_operation(self):
        preview = await self.svc.bulk_edit_preview(A, "item-a", "name", "Changed")
        key = preview.menu[0][1]
        foreign = await self.svc.callback_async(B, key)
        self.assertIn("принадлежит другому пользователю", foreign.text)
        self.assertEqual(self.client.items["item-a"]["name"], "Alpha")
        own = await self.svc.callback_async(A, key)
        self.assertIn("1 из 1", own.text)

    async def test_stale_item_is_skipped_after_preview(self):
        preview = await self.svc.bulk_edit_preview(A, "item-a,item-b", "price", "300")
        self.client.items["item-a"]["price"] = 99.0
        result = await self.svc.callback_async(A, preview.menu[0][1])
        self.assertIn("значение изменилось", result.text)
        self.assertEqual(self.client.items["item-a"]["price"], 99.0)
        self.assertEqual(self.client.items["item-b"]["price"], 300.0)

    async def test_cancel_and_duplicate_ids(self):
        bad = await self.svc.bulk_edit_preview(A, "item-a,item-a", "price", "300")
        self.assertIn("уникальными", bad.text)
        preview = await self.svc.bulk_edit_preview(A, "item-a", "price", "300")
        result = await self.svc.callback_async(A, preview.menu[1][1])
        self.assertIn("отменена", result.text)
        self.assertEqual(self.client.items["item-a"]["price"], 10.0)

    async def test_start_plan_is_denied_server_side(self):
        self.give(B, Plan.START)
        result = await self.svc.bulk_edit_preview(B, "item-a", "price", "100")
        self.assertIn("🚫", result.text)
        self.assertEqual(self.client.items["item-a"]["price"], 10.0)

    async def test_limit_is_fifty(self):
        ids = ",".join(f"x{i}" for i in range(51))
        result = await self.svc.bulk_edit_preview(A, ids, "price", "100")
        self.assertIn("от 1 до 50", result.text)


    async def test_confirmation_is_bound_to_preview_account(self):
        preview = await self.svc.bulk_edit_preview(A, "item-a", "price", "350")
        token = preview.menu[0][1].removeprefix("bulk_go_")

        # Create a second, separate Playerok account and make it active after preview.
        second_client = BulkClient("playerok-account-2")
        self.factory.clients_by_credentials["second-private-token"] = second_client
        ctx = self.perms.authorize(A, Feature.BULK_MANAGE)
        second_id = await self.mgr.add_connection_async(ctx, "second-private-token")
        ctx.scope.set_connection_status(second_id, "active", "playerok-account-2")
        ctx.scope.set_active_connection(second_id)

        result = await self.svc.bulk_edit_confirm(A, token)
        self.assertIn("аккаунт Playerok изменился", result.text)
        self.assertEqual(self.client.items["item-a"]["price"], 10.0)
        self.assertEqual(second_client.calls, [])

    async def test_bulk_description_confirmation_is_also_account_bound(self):
        preview = await self.svc.bulk_desc_preview(A, "replace", "id:item-a", "new description")
        token = preview.menu[0][1].removeprefix("bulk_go_")

        second_client = BulkClient("playerok-account-2")
        self.factory.clients_by_credentials["second-private-token"] = second_client
        ctx = self.perms.authorize(A, Feature.BULK_MANAGE)
        second_id = await self.mgr.add_connection_async(ctx, "second-private-token")
        ctx.scope.set_connection_status(second_id, "active", "playerok-account-2")
        ctx.scope.set_active_connection(second_id)

        result = await self.svc.bulk_edit_confirm(A, token)
        self.assertIn("аккаунт Playerok изменился", result.text)
        self.assertEqual(self.client.items["item-a"]["description"], "old")
        self.assertEqual(second_client.calls, [])

    async def test_expired_confirmation_fails_closed(self):
        preview = await self.svc.bulk_edit_preview(A, "item-a", "price", "400")
        token = preview.menu[0][1].removeprefix("bulk_go_")
        self.svc._bulk_pending[token]["expires"] = 0
        result = await self.svc.callback_async(A, f"bulk_go_{token}")
        self.assertIn("истекло", result.text)
        self.assertEqual(self.client.items["item-a"]["price"], 10.0)


if __name__ == "__main__":
    unittest.main()
