from __future__ import annotations

import unittest
from types import SimpleNamespace

from bot.service import BotService
from core.permissions import Feature


class _Scope:
    def __init__(self):
        self.claimed: set[tuple[str, str]] = set()
        self.logs: list[tuple[str, str, str]] = []

    def claim_event(self, event_type: str, event_id: str) -> bool:
        key = (event_type, event_id)
        if key in self.claimed:
            return False
        self.claimed.add(key)
        return True

    def log(self, operation: str, result: str, details: str = "") -> None:
        self.logs.append((operation, result, details))


class _Client:
    def __init__(self, *, fail_send: bool = False):
        self.fail_send = fail_send
        self.send_calls = 0

    async def get_chat(self, chat_id: str) -> dict:
        return {"id": chat_id}

    async def send_message(self, chat_id: str, text: str) -> None:
        self.send_calls += 1
        if self.fail_send:
            raise TimeoutError("uncertain delivery")


class TestMiniAppChatSendStage83(unittest.IsolatedAsyncioTestCase):
    def service(self, client: _Client):
        scope = _Scope()
        ctx = SimpleNamespace(scope=scope)
        service = object.__new__(BotService)

        async def api(telegram_id: int, feature: Feature):
            self.assertEqual(feature, Feature.NEW_MESSAGES)
            return ctx, 17, client

        service._api = api
        return service, scope

    async def test_request_id_prevents_second_send(self):
        client = _Client()
        service, scope = self.service(client)
        first = await service.miniapp_chat_send(1001, "chat-1", "Hello", "request-id-00001")
        second = await service.miniapp_chat_send(1001, "chat-1", "Hello", "request-id-00001")
        self.assertEqual(first["status"], "sent")
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(client.send_calls, 1)
        self.assertEqual(scope.logs[-1][1], "ok")

    async def test_unknown_outcome_is_never_retried_automatically(self):
        client = _Client(fail_send=True)
        service, scope = self.service(client)
        first = await service.miniapp_chat_send(1001, "chat-1", "Hello", "request-id-00002")
        second = await service.miniapp_chat_send(1001, "chat-1", "Hello", "request-id-00002")
        self.assertEqual(first["status"], "unknown")
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(client.send_calls, 1)
        self.assertEqual(scope.logs[-1][1], "unknown")


if __name__ == "__main__":
    unittest.main()
