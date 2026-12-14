import sqlite3
import unittest
from datetime import timedelta
from pathlib import Path

from bot.service import BotService
from database.models import Plan
from playerok.auth import AuthUnavailable, OtpRejected, OtpSession, SdkOtpSession, TwoFactorRequired

from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_connect_flow import CODE, EMAIL, TOKEN, FakeAuth, FakeSession

TFA = "654321"


class Session2FA(FakeSession):
    supports_two_factor = True

    async def confirm(self, code):
        if self.auth.tfa_email == self.email and code == CODE:
            raise TwoFactorRequired("2FA")
        return await super().confirm(code)

    async def confirm_two_factor(self, code):
        if self.auth.tfa_error:
            raise self.auth.tfa_error
        if code != TFA:
            raise OtpRejected("HTTP 401", "INVALID_2FA")
        return TOKEN


class Auth2FA(FakeAuth):
    tfa_email, tfa_error = EMAIL, None

    def begin(self):
        s = Session2FA(self)
        self.sessions.append(s)
        return s


class TestTwoFactor(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.auth = Auth2FA()
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config, auth=self.auth)

    def conns(self, tid):
        return self.scope(tid).list_connections()

    async def to_2fa(self, tid=A):
        self.svc.connect_begin(tid)
        await self.svc.connect_input(tid, EMAIL)
        return await self.svc.connect_input(tid, CODE)

    async def test_happy_path(self):
        r = await self.to_2fa()
        self.assertIn("аутентификатор", r.text)
        self.assertTrue(r.delete_source)
        self.assertTrue(self.svc.awaiting_input(A))
        r2 = await self.svc.connect_input(A, TFA)
        self.assertIn("✅", r2.text)
        self.assertTrue(r2.delete_source)
        self.assertEqual(self.conns(A)[0].status, "active")
        self.assertTrue(self.auth.sessions[0].closed)

    async def test_wrong_code_retry_then_lockout(self):
        await self.to_2fa()
        for _ in range(5):
            self.assertIn("Неверный код аутентификатора", (await self.svc.connect_input(A, "000000")).text)
        self.assertIn("Слишком много", (await self.svc.connect_input(A, TFA)).text)     # 6-я попытка: даже верный код
        self.assertFalse(self.svc.awaiting_input(A))
        self.assertEqual(self.conns(A), [])
        self.now += timedelta(minutes=11)
        await self.to_2fa()
        self.assertIn("✅", (await self.svc.connect_input(A, TFA)).text)

    async def test_bad_format_and_service_error(self):
        await self.to_2fa()
        self.assertIn("4–8 цифр", (await self.svc.connect_input(A, "abc")).text)
        self.auth.tfa_error = AuthUnavailable("HTTP 503")
        self.assertIn("Не удалось подтвердить", (await self.svc.connect_input(A, TFA)).text)
        self.assertFalse(self.svc.awaiting_input(A))
        self.assertEqual(self.conns(A), [])

    async def test_secrets_not_in_logs_replies_or_db(self):
        replies = [await self.to_2fa(), await self.svc.connect_input(A, TFA)]
        logs = " ".join(l["details"] for l in self.scope(A).list_logs())
        conn = sqlite3.connect(self.db.path)
        dump = "\n".join(conn.iterdump()).replace("acc-" + TOKEN, "")
        conn.close()
        for secret in (EMAIL, CODE, TFA, TOKEN):
            self.assertNotIn(secret, logs)
            self.assertNotIn(secret, dump)
            self.assertTrue(all(secret not in r.text for r in replies))

    async def test_expiry_and_user_isolation(self):
        await self.to_2fa()
        self.assertFalse(self.svc.awaiting_input(B))
        self.assertIn("/connect", (await self.svc.connect_input(B, TFA)).text)         # B не может завершить вход A
        self.assertEqual(self.conns(B), [])
        self.now += timedelta(minutes=11)
        self.assertFalse(self.svc.awaiting_input(A))
        self.assertIn("/connect", (await self.svc.connect_input(A, TFA)).text)

    async def test_unsupported_session_keeps_old_behavior(self):
        self.auth.begin_orig = self.auth.begin
        self.auth.begin = lambda: self._plain()
        self.svc.connect_begin(A)
        await self.svc.connect_input(A, EMAIL)
        r = await self.svc.connect_input(A, CODE)
        self.assertIn("не поддерживаются", r.text)
        self.assertFalse(self.svc.awaiting_input(A))

    def _plain(self):
        class Plain(Session2FA):
            supports_two_factor = False
        s = Plain(self.auth)
        self.auth.sessions.append(s)
        return s

    async def test_legacy_adapter_keeps_2fa_disabled_but_sdk_adapter_supports_it(self):
        self.assertFalse(OtpSession.supports_two_factor)
        self.assertTrue(SdkOtpSession.supports_two_factor)


if __name__ == "__main__":
    unittest.main()
