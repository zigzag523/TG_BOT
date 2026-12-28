import unittest
from unittest.mock import AsyncMock, patch

from core.connections import ClientAuthError
from database.models import Plan
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_connect_flow import KEY


class TestReplaceKey(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        ctx = self.perms.authorize_basic(A)
        self.cid = self.mgr.add_connection(ctx, "old-cookie")
        ctx.scope.set_connection_status(self.cid, "auth_failed", "acc-" + KEY)
        ctx.scope.set_active_connection(self.cid)
        self.shop = self.scope(A)
        self.shop.update_settings({"sales_sync_cursor": "page42"})
        self.shop.record_deal("sale-1", "CONFIRMED", "item", 500)
        self.original = self.shop.get_connection(self.cid)
        self.svc.listeners = AsyncMock()

    async def test_wrong_key_foreign_id_and_rejected_key_preserve_data(self):
        self.mgr.factory.script[KEY] = [ClientAuthError()]
        for tid, key in [(A, KEY), (A, KEY + "other"), (B, KEY)]:
            result = await self.svc.submit_playerok_key(tid, key, self.cid)
            self.assertFalse(result.text.startswith("✅"))
            self.assertEqual(self.shop.get_connection(self.cid), self.original)
            self.assertEqual(self.secrets.get(self.original.credentials_ref, self.shop.user_id), "old-cookie")
        self.svc.listeners.stop_connection.assert_not_called()

    async def test_replace_preserves_id_settings_and_sales(self):
        self.svc.connect_begin(A)
        reply = await self.svc.connect_input(A, KEY)
        self.assertTrue(reply.text.startswith("✅"), reply.text)
        row, = self.scope(A).list_connections()
        self.assertEqual((row.id, row.status), (self.cid, "active"))
        self.assertNotEqual(row.credentials_ref, self.original.credentials_ref)
        self.assertEqual(self.secrets.get(row.credentials_ref, row.user_id), KEY)
        self.assertEqual(self.scope(A).get_settings()["sales_sync_cursor"], "page42")
        self.assertIsNotNone(self.scope(A).get_deal_by_playerok_id("sale-1"))
        self.svc.listeners.stop_connection.assert_awaited_once_with(self.cid)
        self.svc.listeners.start.assert_awaited_once()

    async def test_failed_cas_keeps_old_reference(self):
        with patch.object(type(self.shop), "replace_connection_credentials_ref", return_value=False):
            reply = await self.svc.submit_playerok_key(A, KEY, self.cid)
        self.assertFalse(reply.text.startswith("✅"))
        self.assertEqual(self.shop.get_connection(self.cid), self.original)
        self.svc.listeners.stop_connection.assert_not_called()
