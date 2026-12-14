import unittest
from pathlib import Path

from bot.service import BotService
from database.models import Plan
from playerok.auth import OtpRejected, OtpSendError

from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_connect_flow import CODE, EMAIL, EMAIL_B, CODE_B, TOKEN, FakeAuth

TOKEN2 = "TOKEN2-" + "y" * 25


class TestReauth(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.auth = FakeAuth()
        self.auth.codes[(EMAIL_B, CODE_B)] = "TOKEN-B-" + "z" * 24          # у B свой аккаунт
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config, auth=self.auth)
        self.sec = Path(self.tmp.name) / "sec"

    def files(self):
        return list(self.sec.glob("*.secret"))

    async def flow(self, tid, email=EMAIL, code=CODE):
        self.svc.connect_begin(tid)
        await self.svc.connect_input(tid, email)
        return await self.svc.connect_input(tid, code)

    async def break_access(self, tid):
        ctx = self.perms.authorize_basic(tid)
        await self.mgr.on_auth_error(ctx, ctx.scope.list_connections()[0].id)   # Playerok отклонил токен

    async def test_reauth_replaces_rejected_connection(self):
        await self.flow(A)
        await self.break_access(A)
        self.assertIn("отклонил", self.svc.connect_begin(A).text)             # раньше был тупик «уже подключён»
        self.auth.codes[(EMAIL, CODE)] = TOKEN2
        await self.svc.connect_input(A, EMAIL)
        self.assertIn("✅", (await self.svc.connect_input(A, CODE)).text)
        rows = self.scope(A).list_connections()
        self.assertEqual([(r.status) for r in rows], ["active"])
        self.assertEqual(self.secrets.get(rows[0].credentials_ref, self.scope(A).user_id), TOKEN2)
        self.assertEqual(len(self.files()), 1)                                  # старый токен стёрт

    async def test_no_reauth_while_connection_is_healthy(self):
        await self.flow(A)
        self.assertIn("/accounts", self.svc.connect_begin(A).text)

    async def test_failed_reauth_keeps_state_for_retry(self):
        await self.flow(A)
        await self.break_access(A)
        self.svc.connect_begin(A)
        self.auth.send_error = OtpSendError("HTTP 500", "X")
        self.assertIn("Не удалось запросить код", (await self.svc.connect_input(A, EMAIL)).text)
        self.assertEqual(self.scope(A).list_connections()[0].status, "auth_failed")   # старая запись не потеряна
        self.assertEqual(len(self.files()), 1)
        self.auth.send_error = None
        self.assertIn("отклонил", self.svc.connect_begin(A).text)                     # можно повторить

    async def test_reauth_of_one_user_does_not_touch_other(self):
        await self.flow(A)
        await self.flow(B, EMAIL_B, CODE_B)
        b_row = self.scope(B).list_connections()[0]
        await self.break_access(A)
        self.auth.codes[(EMAIL, CODE)] = TOKEN2
        await self.flow(A)
        self.assertEqual(self.scope(B).list_connections()[0].id, b_row.id)
        self.assertEqual(self.scope(B).list_connections()[0].status, "active")
        self.assertEqual(self.secrets.get(b_row.credentials_ref, self.scope(B).user_id), "TOKEN-B-" + "z" * 24)
        self.assertEqual(len(self.files()), 2)

    async def test_error_codes_go_to_log_without_secrets(self):
        self.svc.connect_begin(A)
        await self.svc.connect_input(A, EMAIL)
        self.auth.confirm_error = OtpRejected("HTTP 401", "INVALID_OTP")
        await self.svc.connect_input(A, CODE)
        logs = " ".join(l["details"] for l in self.scope(A).list_logs())
        self.assertIn("otp_rejected:INVALID_OTP", logs)
        for secret in (EMAIL, CODE):
            self.assertNotIn(secret, logs)


if __name__ == "__main__":
    unittest.main()
