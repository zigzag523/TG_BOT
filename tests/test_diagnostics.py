import io
import socket
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from types import SimpleNamespace

from bot.service import BOT_VERSION, BotService
from database.models import Plan

from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_connect_flow import CODE, EMAIL, TOKEN, FakeAuth
from tools import check_playerok as cp


class TestConnectDiagnostics(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config, auth=FakeAuth())

    def test_hint_instead_of_silence_only_for_login_like_text(self):
        self.assertIn("/connect", self.svc.not_waiting_hint(A, EMAIL).text)
        self.assertIn("/connect", self.svc.not_waiting_hint(A, "123456").text)
        for other in ("привет", "как дела?", "", "12", "a b"):
            self.assertIsNone(self.svc.not_waiting_hint(A, other))
        self.svc.connect_begin(A)
        self.assertIsNone(self.svc.not_waiting_hint(A, EMAIL))               # ввод ждём — подсказка не нужна

    async def test_status_shows_version_and_step_per_user(self):
        t0 = self.svc.connect_status(A).text
        self.assertIn(BOT_VERSION, t0)
        self.assertIn("ввода не жду", t0)
        self.svc.connect_begin(A)
        self.assertIn("жду ваш email", self.svc.connect_status(A).text)
        await self.svc.connect_input(A, EMAIL)
        self.assertIn("жду код из письма", self.svc.connect_status(A).text)
        self.assertIn("ввода не жду", self.svc.connect_status(B).text)       # состояние A у B не видно
        self.now += timedelta(minutes=11)
        self.assertIn("ввода не жду", self.svc.connect_status(A).text)

    async def test_every_step_is_logged_without_secrets(self):
        with self.assertLogs("bot.service", level="INFO") as logs:
            self.svc.connect_begin(A)
            await self.svc.connect_input(A, EMAIL)
            await self.svc.connect_input(A, CODE)
        text = "\n".join(logs.output)
        for expected in ("жду email", "email принят", "Playerok принял запрос кода", "код получен"):
            self.assertIn(expected, text)
        for secret in (EMAIL, CODE, TOKEN):
            self.assertNotIn(secret, text)


class TestCheckTool(unittest.TestCase):
    def run_capture(self, fn, *a, **k):
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = fn(*a, **k)
        return result, buf.getvalue()

    def test_dns_ok_and_failure(self):
        ok = lambda host, port, type=0: [(socket.AF_INET, 0, 0, "", ("1.2.3.4", 443)), (socket.AF_INET6, 0, 0, "", ("::1", 443, 0, 0))]
        found, out = self.run_capture(cp.check_dns, "h", ok)
        self.assertEqual(found, [("IPv4", "1.2.3.4"), ("IPv6", "::1")])
        self.assertIn("DNS: ок", out)

        def dead(*a, **k):
            raise socket.gaierror("нет")
        found, out = self.run_capture(cp.check_dns, "h", dead)
        self.assertEqual(found, [])
        self.assertIn("ОШИБКА", out)

    def test_tcp_reports_each_family(self):
        class Sock:
            def close(self):
                pass

        def connector(addr, timeout):
            if addr[0] == "::1":
                raise TimeoutError()
            return Sock()
        res, out = self.run_capture(cp.check_tcp, [("IPv4", "1.2.3.4"), ("IPv6", "::1")], connector)
        self.assertEqual(res, {"IPv4": True, "IPv6": False})
        self.assertIn("TCP IPv6: ОШИБКА", out)

    def test_send_otp_explains_status_and_never_prints_email(self):
        mk = lambda status, data: SimpleNamespace(post=lambda url, json: SimpleNamespace(status_code=status, json=lambda: data))
        for status, word in ((200, "письмо должно прийти"), (409, "уже отправлялся"), (429, "слишком много"), (403, "отклонён")):
            _, out = self.run_capture(cp.check_send_otp, mk(status, {"code": "X"}), EMAIL)
            self.assertIn(f"HTTP {status}", out)
            self.assertIn(word, out)
            self.assertNotIn(EMAIL, out)

        def boom(url, json):
            raise TimeoutError(EMAIL)
        _, out = self.run_capture(cp.check_send_otp, SimpleNamespace(post=boom), EMAIL)
        self.assertIn("ОШИБКА (TimeoutError)", out)
        self.assertNotIn(EMAIL, out)

    def test_explain_gives_actionable_advice(self):
        _, out = self.run_capture(cp.explain, {"IPv4": False})
        self.assertIn("недоступен", out)
        self.assertIn("Wi-Fi", out)
        _, out = self.run_capture(cp.explain, {"IPv4": True, "IPv6": False})
        self.assertIn("IPv6", out)
        _, out = self.run_capture(cp.explain, {"IPv4": True})
        self.assertEqual(out, "")                                          # всё хорошо — лишнего не пишем
        _, out = self.run_capture(cp.explain, {})
        self.assertEqual(out, "")

    def test_main_does_not_crash_offline_without_httpx(self):
        import builtins
        real_import = builtins.__import__

        def no_httpx(name, *a, **k):
            if name == "httpx":
                raise ImportError
            return real_import(name, *a, **k)
        builtins.__import__ = no_httpx
        old_dns = cp.check_dns
        cp.check_dns = lambda *a, **k: []
        try:
            code, out = self.run_capture(cp.main)
        finally:
            builtins.__import__, cp.check_dns = real_import, old_dns
        self.assertEqual(code, 0)
        self.assertIn("пропущена", out)


if __name__ == "__main__":
    unittest.main()
