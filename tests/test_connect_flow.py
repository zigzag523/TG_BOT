from pathlib import Path
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from core.connections import ClientAuthError, ClientForbidden, ClientRateLimited, ClientTransientError
from core.logsafe import redact
from database.models import Plan
from playerok.client import PlayerokClientFactory
from tests.base import A, B
from tests.test_bot_service import ServiceBase

KEY = "plk_" + "offline-fixture"


class TestConnectFlow(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)

    async def full(self, key=KEY):
        self.svc.connect_begin(A)
        return await self.svc.connect_input(A, key)

    async def test_private_state_expiry_and_cancel(self):
        self.svc.connect_begin(A)
        self.assertFalse(self.svc.awaiting_input(B))
        self.assertNotIn("plk_", self.svc.connect_begin(B).text)
        self.now += timedelta(minutes=11)
        self.assertFalse(self.svc.awaiting_input(A))
        self.svc.connect_begin(A)
        await self.svc.cancel(A)
        self.assertFalse(self.svc.awaiting_input(A))
        self.assertNotIn(KEY, (await self.svc.connect_input(A, KEY)).text)
        self.assertFalse(self.mgr.factory.calls)

    async def test_bad_key_and_lockout(self):
        for _ in range(5):
            self.assertIn("API-ключ", (await self.full("invalid")).text)
        self.assertIn("попыток", (await self.full()).text)
        self.assertFalse(self.mgr.factory.calls)

    async def test_secret_only_in_encrypted_store(self):
        with self.assertLogs("bot.service", level="INFO") as logs, patch("tests.test_connections.FakeClient.whoami", AsyncMock(return_value="seller")):
            reply = await self.full()
        self.assertTrue(reply.text.startswith("✅"), reply.text)
        self.assertTrue(reply.delete_source)
        row, = self.scope(A).list_connections()
        self.assertEqual(self.secrets.get(row.credentials_ref, row.user_id), KEY)
        self.assertNotIn(KEY, str(logs.output) + reply.text + redact(KEY))
        self.assertNotIn(KEY.encode(), Path(self.db.path).read_bytes())
        self.assertIn("лимит", self.svc.connect_begin(A).text.lower())

    async def test_errors_never_write_secret(self):
        with patch.object(self.secrets, "put", wraps=self.secrets.put) as put:
            for exc, hint in [(ClientAuthError(), "API-ключ"), (ClientForbidden(), "разрешения"),
                              (ClientRateLimited(), "Лимит"), (ClientTransientError(), "сеть")]:
                self.mgr.factory.script[KEY] = [exc]
                self.assertIn(hint, (await self.full()).text)
            put.assert_not_called()
        self.assertFalse(self.scope(A).list_connections())

    async def test_same_account_cannot_serve_two_users(self):
        self.give(B, Plan.START)
        await self.full()
        self.svc.connect_begin(B)
        reply = await self.svc.connect_input(B, KEY)
        self.assertIn("уже подключён", reply.text)
        self.assertFalse(self.scope(B).list_connections())

    async def test_legacy_never_reaches_sdk(self):
        self.mgr.factory = PlayerokClientFactory()
        ctx = self.perms.authorize_basic(A)
        legacy = '{"__playerok_session_v1__":1,"token":"legacy"}'
        cid = await self.mgr.add_connection_async(ctx, legacy)
        with patch("PlayerokAPI.Account") as sdk, self.assertRaises(ClientAuthError):
            await self.mgr.connect(ctx, cid)
        sdk.assert_not_called()
        row = ctx.scope.get_connection(cid)
        self.assertEqual(row.status, "auth_failed")
        self.assertEqual(self.secrets.get(row.credentials_ref, ctx.user_id), legacy)
