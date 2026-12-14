import json as jsonlib
import unittest
from types import SimpleNamespace

from playerok.auth import AuthUnavailable, OtpRejected, OtpSendError, PlayerokOtpAuth, TwoFactorRequired

EMAIL, CODE, TOKEN = "seller@example.com", "482913", "TOKEN-VALUE-xyz-0123456789"


class Resp:
    def __init__(self, status=200, data=None, cookie=None):
        self.status_code, self._data, self.cookie = status, data, cookie
        self.content = b"" if data is None else jsonlib.dumps(data).encode()

    def json(self):
        return self._data


class FakeHttp:
    """Подставной HTTP-клиент: handler(path, json) -> Resp или исключение."""
    def __init__(self, handler):
        self.handler, self.calls, self.closed = handler, [], False
        self.cookies = SimpleNamespace(jar=[])

    async def post(self, url, json=None):
        path = url.split("/auth/v1/auth")[1]
        self.calls.append((path, json))
        resp = self.handler(path, json)
        if resp.cookie:
            self.cookies.jar.append(SimpleNamespace(name="token", value=resp.cookie))
        return resp

    async def aclose(self):
        self.closed = True


def make(handler):
    client = FakeHttp(handler)
    return PlayerokOtpAuth(lambda: client), client


def ok_flow(path, body):
    return Resp(200, {}) if path == "/send-otp" else Resp(200, {"requiresTwoFactor": False}, cookie=TOKEN)


class TestOtpAuth(unittest.IsolatedAsyncioTestCase):
    async def test_happy_path_uses_same_requests_as_good36(self):
        auth, client = make(ok_flow)
        s = auth.begin()
        await s.send(EMAIL)
        self.assertEqual(await s.confirm(CODE), TOKEN)
        self.assertEqual(client.calls, [("/send-otp", {"email": EMAIL}),
                                        ("/confirm-otp", {"email": EMAIL, "otpCode": CODE})])
        await s.close()
        self.assertTrue(client.closed)

    async def test_409_on_send_is_accepted(self):
        await make(lambda p, b: Resp(409))[0].begin().send(EMAIL)

    async def test_send_failures_do_not_leak_email(self):
        with self.assertRaises(OtpSendError):
            await make(lambda p, b: Resp(500))[0].begin().send(EMAIL)

        def boom(path, body):
            raise ConnectionError("нет сети " + EMAIL)
        with self.assertRaises(OtpSendError) as ctx:
            await make(boom)[0].begin().send(EMAIL)
        self.assertNotIn(EMAIL, str(ctx.exception))

    async def test_wrong_code_and_service_down(self):
        s = make(lambda p, b: Resp(200) if p == "/send-otp" else Resp(401, {"code": "INVALID"}))[0].begin()
        await s.send(EMAIL)
        with self.assertRaises(OtpRejected) as ctx:
            await s.confirm("000000")
        self.assertNotIn("000000", str(ctx.exception))
        s2 = make(lambda p, b: Resp(200) if p == "/send-otp" else Resp(503))[0].begin()
        await s2.send(EMAIL)
        with self.assertRaises(AuthUnavailable):
            await s2.confirm(CODE)

    async def test_two_factor_and_missing_token(self):
        s = make(lambda p, b: Resp(200) if p == "/send-otp" else Resp(200, {"requiresTwoFactor": True}, cookie=TOKEN))[0].begin()
        await s.send(EMAIL)
        with self.assertRaises(TwoFactorRequired):
            await s.confirm(CODE)                                  # токен при 2FA не используем
        s2 = make(lambda p, b: Resp(200, {}))[0].begin()
        await s2.send(EMAIL)
        with self.assertRaises(AuthUnavailable):
            await s2.confirm(CODE)

    async def test_confirm_before_send(self):
        with self.assertRaises(AuthUnavailable):
            await make(lambda p, b: Resp(200))[0].begin().confirm(CODE)


if __name__ == "__main__":
    unittest.main()


class TestPortedFromGood37(unittest.IsolatedAsyncioTestCase):
    async def test_409_reports_already_sent(self):
        s = make(lambda p, b: Resp(409))[0].begin()
        self.assertEqual(await s.send(EMAIL), "already_sent")
        s2 = make(ok_flow)[0].begin()
        self.assertEqual(await s2.send(EMAIL), "sent")

    async def test_server_error_code_kept_and_sanitized(self):
        s = make(lambda p, b: Resp(400, {"code": "BAD_EMAIL<script>"}))[0].begin()
        with self.assertRaises(OtpSendError) as ctx:
            await s.send(EMAIL)
        self.assertEqual(ctx.exception.code, "BAD_EMAILscript")
        self.assertNotIn(EMAIL, str(ctx.exception))
        s2 = make(lambda p, b: Resp(200) if p == "/send-otp" else Resp(401, {"code": "INVALID_OTP"}))[0].begin()
        await s2.send(EMAIL)
        with self.assertRaises(OtpRejected) as ctx2:
            await s2.confirm(CODE)
        self.assertEqual(ctx2.exception.code, "INVALID_OTP")
        self.assertNotIn(CODE, str(ctx2.exception))

    async def test_429_on_confirm_is_service_limit_not_wrong_code(self):
        s = make(lambda p, b: Resp(200) if p == "/send-otp" else Resp(429))[0].begin()
        await s.send(EMAIL)
        with self.assertRaises(AuthUnavailable):
            await s.confirm(CODE)

    async def test_non_dict_error_body_is_safe(self):
        s = make(lambda p, b: Resp(500, ["не", "словарь"]))[0].begin()
        with self.assertRaises(OtpSendError) as ctx:
            await s.send(EMAIL)
        self.assertEqual(ctx.exception.code, "")


class TestOtpDiagnosticsAndRetry(unittest.IsolatedAsyncioTestCase):
    async def test_connect_error_retried_once_but_read_timeout_is_not(self):
        class ConnectError(Exception): ...
        class ReadTimeout(Exception): ...
        attempts = {"c": 0, "r": 0}

        def flaky(path, body):
            attempts["c"] += 1
            if attempts["c"] == 1:
                raise ConnectError("не дошло")
            return Resp(200)
        await make(flaky)[0].begin().send(EMAIL)
        self.assertEqual(attempts["c"], 2)                       # запрос заведомо не дошёл — повтор безопасен

        def slow(path, body):
            attempts["r"] += 1
            raise ReadTimeout("ответа нет")
        with self.assertRaises(OtpSendError):
            await make(slow)[0].begin().send(EMAIL)
        self.assertEqual(attempts["r"], 1)                       # возможно письмо уже ушло: второе не отправляем

    async def test_connect_error_twice_fails(self):
        class ConnectTimeout(Exception): ...

        def dead(path, body):
            raise ConnectTimeout(EMAIL)
        with self.assertRaises(OtpSendError) as ctx:
            await make(dead)[0].begin().send(EMAIL)
        self.assertNotIn(EMAIL, str(ctx.exception))


class TestSdkOtpAuth(unittest.IsolatedAsyncioTestCase):
    async def test_default_auth_uses_auth_service_and_keeps_session_token(self):
        import sys
        import types

        class FakeAccount:
            instance = None

            def __init__(self, headers=None, retries=3, rate_limit=None):
                self.token = None
                self.retries = retries
                self.rate_limit = rate_limit
                self.closed = False
                self.http = types.SimpleNamespace(client=types.SimpleNamespace(
                    cookies=types.SimpleNamespace(jar=[])))
                # 0.3.0 exposes both namespaces; the bot must use auth_service,
                # not the old acc.auth route that can return HTTP 500.
                self.auth_calls = []
                self.auth = types.SimpleNamespace(
                    send_otp=self.old_send_otp, confirm_otp=self.old_confirm_otp,
                    confirm_second_factor=self.old_confirm_second_factor,
                )
                self.auth_service = types.SimpleNamespace(
                    send_otp=self.send_otp, confirm_otp=self.confirm_otp,
                    confirm_second_factor=self.confirm_second_factor,
                )
                FakeAccount.instance = self
                self.second_factor_args = None

            async def old_send_otp(self, email):
                raise AssertionError("legacy acc.auth.send_otp must not be used")

            async def old_confirm_otp(self, email, code):
                raise AssertionError("legacy acc.auth.confirm_otp must not be used")

            async def old_confirm_second_factor(self, result, code):
                raise AssertionError("legacy acc.auth.confirm_second_factor must not be used")

            async def send_otp(self, email):
                self.auth_calls.append("send_otp")
                self.sent_email = email

            async def confirm_otp(self, email, code):
                self.auth_calls.append("confirm_otp")
                self.confirmed = (email, code)
                self.token = "session-token"
                self.http.client.cookies.jar.extend([
                    types.SimpleNamespace(name="token", value="session-token", domain=".playerok.com",
                                           path="/", secure=True, expires=None),
                    types.SimpleNamespace(name="access", value="access-cookie", domain=".playerok.com",
                                           path="/", secure=True, expires=None),
                    types.SimpleNamespace(name="refresh", value="refresh-cookie", domain=".playerok.com",
                                           path="/", secure=True, expires=None),
                ])
                return types.SimpleNamespace(requires_two_factor=False)

            async def confirm_second_factor(self, result, code):
                self.auth_calls.append("confirm_second_factor")
                self.second_factor_args = (result, code)
                self.token = "session-token-2fa"
                return None

            async def aclose(self):
                self.closed = True

        module = types.ModuleType("PlayerokAPI")
        module.Account = FakeAccount
        module.__path__ = []
        previous = sys.modules.get("PlayerokAPI")
        sys.modules["PlayerokAPI"] = module
        self.addCleanup(lambda: sys.modules.pop("PlayerokAPI", None) if previous is None
                        else sys.modules.__setitem__("PlayerokAPI", previous))

        auth = PlayerokOtpAuth()
        session = auth.begin()
        await session.send(EMAIL)
        bundle = jsonlib.loads(await session.confirm(CODE))
        self.assertEqual(bundle["__playerok_session_v1__"], 1)
        self.assertEqual(bundle["token"], "session-token")
        self.assertEqual({row["name"] for row in bundle["cookies"]}, {"token", "access", "refresh"})
        self.assertEqual(FakeAccount.instance.confirmed, (EMAIL, CODE))
        self.assertEqual(FakeAccount.instance.auth_calls, ["send_otp", "confirm_otp"])
        await session.close()
        self.assertTrue(FakeAccount.instance.closed)
