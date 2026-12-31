from contextlib import AsyncExitStack
from types import SimpleNamespace

import asyncio
from PlayerokAPI.types import Chat, ChatMessage

from bot.service import BotService
from core.permissions import Feature
from playerok.client import PlayerokClient


def test_sdk_chat_origin_survives_adapter_and_miniapp_projection():
    asyncio.run(_scenario())


async def _scenario():
    chats = [
        Chat.from_dict({"id": "notifications", "type": "NOTIFICATIONS", "unreadMessagesCounter": 2}),
        Chat.from_dict({"id": "support", "type": "SUPPORT"}),
        Chat.from_dict({"id": "regular", "type": "PM", "participants": [{"id": "buyer"}]}),
        Chat.from_dict({"id": "unknown", "type": "UNRECOGNIZED"}),
    ]
    messages = [
        ChatMessage.from_dict({"id": "event", "text": "Notification", "event": "CHAT_STARTED", "user": {"id": "buyer"}}),
        ChatMessage.from_dict({"id": "code", "text": "{{ITEM_PAID}}", "deal": {"id": "deal"}, "user": {"id": "buyer"}}),
        ChatMessage.from_dict({"id": "plain", "text": "{{ITEM_PAID}}", "user": {"id": "buyer"}}),
        ChatMessage.from_dict({"id": "no-origin", "text": "Unknown sender"}),
        ChatMessage.from_dict({"id": "other-event", "text": "Unknown event", "event": "UNRECOGNIZED"}),
    ]

    async def search(**_):
        return SimpleNamespace(items=chats, has_next_page=False, end_cursor=None)

    async def get(chat_id):
        return next(row for row in chats if row.id == chat_id)

    async def history(chat_id, limit):
        assert chat_id == "notifications" and limit == 30
        return SimpleNamespace(items=messages)

    async def me():
        return SimpleNamespace(raw={"unreadChatsCounter": 2})

    account = SimpleNamespace(chats=SimpleNamespace(search=search, get=get, messages=history), get_me=me)
    async with AsyncExitStack() as stack:
        client = PlayerokClient(account, stack)
        service = object.__new__(BotService)
        scope = SimpleNamespace(buyer_crm_list=lambda _: [{"buyer_id": "buyer", "buyer_display_name": "Buyer"}])

        async def api(telegram_id, feature):
            assert telegram_id == 123 and feature == Feature.NEW_MESSAGES
            return SimpleNamespace(scope=scope), 1, client

        service._api = api
        inbox = await service.miniapp_chats(123)
        assert [row.get("chat_type") for row in inbox["items"]] == ["NOTIFICATIONS", "SUPPORT", "PM", None]
        assert inbox["items"][2]["participants"] == [{"id": "buyer", "label": "Buyer"}]
        detail = await service.miniapp_chat_detail(123, "notifications")
        assert detail["chat_type"] == "NOTIFICATIONS"
        assert [row.get("system_message", False) for row in detail["messages"]] == [True, True, False, False, False]
        assert detail["messages"][2]["sender_id"] == "buyer"
