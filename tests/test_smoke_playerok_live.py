import io
import json
import logging
import unittest
import warnings
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

import httpx
from PlayerokAPI import Account

from tools import smoke_playerok_live as smoke

KEY = "plk_" + "offline-only"
PRIVATE = "private-fixture"


class SmokeTest(unittest.TestCase):
    def invoke(self, status=200, fail_at=None, tty=True, echo=False):
        calls = []
        stream = io.StringIO()

        def prompt(*args):
            if echo:
                warnings.warn(KEY, smoke.getpass.GetPassWarning)
            return KEY

        async def respond(transport, request):
            body = json.loads(request.content)
            calls.append((body["operationName"], body["query"].strip().split()[0]))
            logging.warning("%s %s", KEY, PRIVATE)
            if calls[-1][0] == fail_at:
                if status == 0:
                    raise RuntimeError(KEY + PRIVATE)
                return httpx.Response(status, json={"errors": [
                    {"message": PRIVATE + KEY, "extensions": {"code": "FORBIDDEN"}}]})
            page = {"edges": [], "totalCount": 0, "pageInfo": {"hasNextPage": False}}
            viewer = {"id": PRIVATE, "username": PRIVATE, "balance": {"available": 987654, "frozen": 0}}
            return httpx.Response(200, json={"data": {"viewer": viewer, "items": page, "deals": page,
                                                     "chats": page, "transactions": page}})

        with (patch("PlayerokAPI.Account", Account), patch.object(smoke.sys, "argv", ["smoke"]),
              patch.object(smoke.sys.stdin, "isatty", return_value=tty),
              patch.object(smoke.getpass, "getpass", side_effect=prompt),
              patch.object(httpx.AsyncHTTPTransport, "handle_async_request", respond),
              patch("playerok.client.PlayerokClient._reserve_api_slot"),
              redirect_stdout(stream), redirect_stderr(stream)):
            code = smoke.main()
        output = stream.getvalue()
        for secret in (KEY, PRIVATE, "987654", "Traceback"):
            self.assertNotIn(secret, output)
        self.assertTrue(all(kind == "query" for _, kind in calls))
        return code, output.splitlines(), [op for op, _ in calls]

    def test_empty_pages_pass_through_real_adapter(self):
        code, lines, calls = self.invoke()
        self.assertEqual(lines, ["PASS " + name for name in smoke.PROBES])
        self.assertEqual(code, 0)
        self.assertLessEqual(len(calls), 12)
        self.assertIn("Transactions", calls)

    def test_stop_before_adapter_fallback_or_next_probe(self):
        for status, reason in [(401, "auth_401"), (403, "permission_403"), (429, "rate_limit_429"),
                               (200, "permission_403"), (0, "adapter_or_network")]:
            with self.subTest(status=status):
                code, lines, calls = self.invoke(status, "DealsWithUpdatedAt")
                self.assertEqual(code, 1)
                self.assertEqual(lines[-3:], ["FAIL deals " + reason, "SKIP chats previous_failure",
                                              "SKIP transactions previous_failure"])
                self.assertEqual(calls[-1], "DealsWithUpdatedAt")
                self.assertEqual(calls.count("DealsWithUpdatedAt"), 1)

    def test_no_echo_fallback_or_pipe(self):
        for kwargs in ({"tty": False}, {"echo": True}):
            code, lines, calls = self.invoke(**kwargs)
            self.assertEqual(code, 2)
            self.assertFalse(calls)
            self.assertEqual(len(lines), len(smoke.PROBES))
            self.assertTrue(all(line.startswith("SKIP ") for line in lines))
