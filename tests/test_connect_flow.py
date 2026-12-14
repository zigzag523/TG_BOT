import sqlite3
import unittest
from datetime import timedelta
from pathlib import Path

from bot.service import BotService
from core.connections import ClientAuthError, ClientTransientError
from database.models import Plan
from playerok.auth import AuthUnavailable, OtpRejected, OtpSendError, TwoFactorRequired

from tests.base import A, B
from tests.test_bot_service import ServiceBase

EMAIL, CODE, TOKEN = "seller@example.com", "482913", "TOKEN-" + "x" * 26
EMAIL_B, CODE_B = "other@example.com", "111222"


class FakeSession:
    def __init__(self, auth):
        self.auth, self.email, self.closed = auth, None, False

    async def send(self, email):
        if self.auth.send_error:
            raise self.auth.send_error
        self.email = email
        self.auth.sent.append(email)

    async def confirm(self, code):
        if self.auth.confirm_error:
            raise self.auth.confirm_error
        token = self.auth.codes.get((self.email, code))
        if token is None:
            raise OtpRejected("HTTP 401")
        return token

    async def close(self):
        self.closed = True


class FakeAuth:
    def __init__(self):
        self.sessions, self.sent, self.send_error, self.confirm_error = [], [], None, None
        self.codes = {(EMAIL, CODE): TOKEN, (EMAIL_B, CODE_B): TOKEN}      # оба email ведут на один аккаунт

    def begin(self):
        s = FakeSession(self)
        self.sessions.append(s)
        return s


class TestConnectFlow(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.auth = FakeAuth()
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config, auth=self.auth)
        self.sec_dir = Path(self.tmp.name) / "sec"

    def files(self):
        return list(self.sec_dir.glob("*.secret"))

    def conns(self, tid):
        return self.scope(tid).list_connections()

    async def full(self, tid, email=EMAIL, code=CODE):
        self.svc.connect_begin(tid)
        await self.svc.connect_input(tid, email)
        return await self.svc.connect_input(tid, code)

    async def test_requires_subscription_and_input_state(self):
        self.assertIn("🚫", self.svc.connect_begin(5555).text)
        self.assertFalse(self.svc.awaiting_input(5555))
        r = await self.svc.connect_input(5555, EMAIL)
        self.assertIn("/connect", r.text)
        self.assertEqual(self.auth.sent, [])                      # без подписки код у Playerok не запрашивается

    async def test_happy_path(self):
        self.assertIn("email", self.svc.connect_begin(A).text)
        r1 = await self.svc.connect_input(A, f"  {EMAIL} ")
        self.assertIn("Код отправлен", r1.text)
        self.assertTrue(r1.delete_source)
        self.assertEqual(self.auth.sent, [EMAIL])
        r2 = await self.svc.connect_input(A, CODE)
        self.assertIn("✅", r2.text)
        self.assertTrue(r2.delete_source)
        for r in (r1, r2):
            for secret in (EMAIL, CODE, TOKEN):
                self.assertNotIn(secret, r.text)
        self.assertFalse(self.svc.awaiting_input(A))
        self.assertTrue(self.auth.sessions[0].closed)             # сессия входа закрыта
        c = self.conns(A)[0]
        self.assertEqual(c.status, "active")
        self.assertEqual(self.secrets.get(c.credentials_ref, self.scope(A).user_id), TOKEN)
        for f in self.files():
            self.assertNotIn(TOKEN.encode(), f.read_bytes())

    async def test_email_code_token_never_in_logs_or_db(self):
        await self.full(A)
        logs = " ".join(l["details"] + l["operation"] for l in self.scope(A).list_logs())
        conn = sqlite3.connect(self.db.path)
        dump = "\n".join(conn.iterdump()).replace("acc-" + TOKEN, "")    # подставной клиент делает ID из токена
        conn.close()
        for secret in (EMAIL, CODE, TOKEN):
            self.assertNotIn(secret, logs)
            self.assertNotIn(secret, dump)

    async def test_bad_email_and_bad_code_format_keep_state(self):
        self.svc.connect_begin(A)
        self.assertIn("не похоже на email", (await self.svc.connect_input(A, "не email")).text)
        self.assertTrue(self.svc.awaiting_input(A))
        self.assertEqual(self.auth.sent, [])
        await self.svc.connect_input(A, EMAIL)
        self.assertIn("4–8 цифр", (await self.svc.connect_input(A, "abc")).text)
        self.assertIn("✅", (await self.svc.connect_input(A, CODE)).text)

    async def test_wrong_code_then_lockout(self):
        self.svc.connect_begin(A)
        await self.svc.connect_input(A, EMAIL)
        for _ in range(5):
            self.assertIn("Неверный", (await self.svc.connect_input(A, "000000")).text)
        self.assertIn("Слишком много", (await self.svc.connect_input(A, CODE)).text)   # даже верный код после блокировки
        self.assertFalse(self.svc.awaiting_input(A))
        self.assertEqual(self.conns(A), [])
        self.now += timedelta(minutes=11)
        self.assertIn("✅", (await self.full(A)).text)

    async def test_send_failure_ends_flow_cleanly(self):
        self.auth.send_error = OtpSendError("HTTP 500")
        self.svc.connect_begin(A)
        r = await self.svc.connect_input(A, EMAIL)
        self.assertIn("Не удалось запросить код", r.text)
        self.assertNotIn(EMAIL, r.text)
        self.assertFalse(self.svc.awaiting_input(A))
        self.assertTrue(self.auth.sessions[0].closed)
        self.auth.send_error = None
        self.assertIn("✅", (await self.full(A)).text)

    async def test_two_factor_and_unavailable(self):
        self.auth.confirm_error = TwoFactorRequired("2FA")
        r = await self.full(A)
        self.assertIn("двухфакторная", r.text)
        self.assertEqual((self.conns(A), self.files()), ([], []))
        self.auth.confirm_error = AuthUnavailable("HTTP 503")
        self.assertIn("не ответил", (await self.full(A)).text)
        self.assertEqual((self.conns(A), self.files()), ([], []))
        self.assertTrue(all(s.closed for s in self.auth.sessions))

    async def test_token_rejected_by_playerok_leaves_nothing(self):
        self.mgr.factory.script[TOKEN] = [ClientAuthError()]
        self.assertIn("не принял", (await self.full(A)).text)
        self.assertEqual((self.conns(A), self.files()), ([], []))
        self.mgr.factory.script.clear()
        self.assertIn("✅", (await self.full(A)).text)

    async def test_transient_failure_cleans_up(self):
        self.mgr.factory.script[TOKEN] = [ClientTransientError()] * 5
        self.assertIn("Не удалось проверить", (await self.full(A)).text)
        self.assertEqual((self.conns(A), self.files()), ([], []))

    async def test_same_account_cannot_serve_two_users(self):
        self.assertIn("✅", (await self.full(A)).text)
        r = await self.full(B, EMAIL_B, CODE_B)                   # другой email, но тот же аккаунт Playerok
        self.assertIn("уже подключён другим", r.text)
        self.assertEqual(self.conns(B), [])
        self.assertEqual(self.conns(A)[0].status, "active")
        self.assertEqual(len(self.files()), 1)

    async def test_already_connected(self):
        await self.full(A)
        self.assertIn("/accounts", self.svc.connect_begin(A).text)      # лимит тарифа достигнут

    async def test_state_is_per_user_expires_and_cancels(self):
        self.svc.connect_begin(A)
        await self.svc.connect_input(A, EMAIL)
        self.assertFalse(self.svc.awaiting_input(B))
        self.assertIn("/connect", (await self.svc.connect_input(B, CODE)).text)    # B не может воспользоваться входом A
        self.assertEqual(self.conns(B), [])
        self.now += timedelta(minutes=11)
        self.assertFalse(self.svc.awaiting_input(A))
        self.assertIn("/connect", (await self.svc.connect_input(A, CODE)).text)
        self.svc.connect_begin(A)
        await self.svc.connect_input(A, EMAIL)
        self.assertIn("Отменено", (await self.svc.cancel(A)).text)
        self.assertFalse(self.svc.awaiting_input(A))
        self.assertTrue(self.auth.sessions[-1].closed)

    async def test_otp_send_limit(self):
        for _ in range(3):
            self.svc.connect_begin(A)
            await self.svc.connect_input(A, EMAIL)
            await self.svc.cancel(A)
        self.svc.connect_begin(A)
        self.assertIn("Слишком много запросов", (await self.svc.connect_input(A, EMAIL)).text)
        self.assertEqual(len(self.auth.sent), 3)

    async def test_disconnect_then_reconnect(self):
        await self.full(A)
        await self.svc.disconnect(A)
        self.assertEqual(self.files(), [])
        self.assertIn("✅", (await self.full(A)).text)

    async def test_unavailable_without_auth(self):
        svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config)
        self.assertIn("недоступно", svc.connect_begin(A).text)


if __name__ == "__main__":
    unittest.main()


class TestOtpReasonShown(ServiceBase, unittest.IsolatedAsyncioTestCase):
    async def _fail_with(self, error):
        self.give(A, Plan.START)
        auth = FakeAuth()
        auth.send_error = error
        svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config, auth=auth)
        svc.connect_begin(A)
        return (await svc.connect_input(A, EMAIL)).text

    async def test_reasons_are_human_and_safe(self):
        self.assertIn("нет ответа от Playerok (таймаут)", await self._fail_with(OtpSendError("ReadTimeout")))
        self.assertIn("нет соединения", await self._fail_with(OtpSendError("ConnectError")))
        self.assertIn("нет соединения", await self._fail_with(OtpSendError("ConnectTimeout")))   # не «нет ответа»
        text = await self._fail_with(OtpSendError("HTTP 403", "CF_BLOCK"))
        self.assertIn("HTTP 403, CF_BLOCK", text)
        for t in (text, await self._fail_with(OtpSendError("ConnectTimeout"))):
            self.assertNotIn(EMAIL, t)
