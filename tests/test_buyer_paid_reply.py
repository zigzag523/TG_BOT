import asyncio
import unittest
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from database.models import Plan
from modules.auto_replies import AutoReplies
from playerok.listener import ListenerManager
from tests.base import A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class BuyerPaidReplyTests(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.cid = self.connect_test_account(A, "seller")
        self.ctx = self.perms.authorize_basic(A).for_connection(self.cid)
        self.ctx.scope.record_deal("previous", "CONFIRMED", buyer_id="buyer")
        self.ctx.scope.update_settings({"paid_reply_enabled": True, "paid_reply_text": "Общий ответ"})
        self.client = SimpleNamespace(
            get_deal=AsyncMock(), get_chat=AsyncMock(), send_message=AsyncMock(),
            list_my_deals=AsyncMock(),
        )

    async def set_rule(self, text="Личный ответ {buyer_name}", enabled=True):
        return await self.svc.miniapp_buyer_paid_reply(A, "buyer", self.cid, {
            "connection_id": self.cid, "text": text, "enabled": enabled,
        })

    def paid(self, deal_id, buyer_id="buyer", **changes):
        return {"id": deal_id, "buyer_id": buyer_id, "direction": "OUT", "status": "PAID",
                "chat_id": f"chat-{deal_id}", "buyer_name": "Имя покупателя",
                "created_at": self.now.isoformat(),
                "paid_at": self.now.isoformat(), "completed_at": self.now.isoformat(),
                **changes}

    def listener(self, *events, ctx=None):
        ctx = ctx or self.ctx
        connections = SimpleNamespace(
            get_client=AsyncMock(return_value=self.client),
            is_current_client=lambda bound, client: bound.scope.connection_id == ctx.scope.connection_id
            and client is self.client,
        )
        manager = ListenerManager(self.repo, connections, self.perms, auto_replies=AutoReplies(), sync_page_pause=0)

        async def play_events(_ctx, client, on_deal, _connection_id):
            for event, fresh, chat in events:
                client.get_deal.return_value = fresh
                client.get_chat.return_value = chat
                await on_deal(event)
            raise asyncio.CancelledError

        manager._run_events_with_history = play_events
        return manager

    async def play(self, *events, ctx=None):
        ctx = ctx or self.ctx
        manager = self.listener(*events, ctx=ctx)
        with self.assertRaises(asyncio.CancelledError):
            await manager._run(ctx, ctx.scope.connection_id)

    def event(self, paid, *, fresh=None, **chat_changes):
        fresh = fresh if fresh is not None else paid
        return paid, fresh, {"id": fresh["chat_id"], "texting_allowed": True,
                             "user_ids": ["seller", fresh.get("buyer_id")], **chat_changes}

    async def test_settings_on_signed_crm_route(self):
        config = replace(self.config, telegram_bot_token=TOKEN)
        async with TestClient(TestServer(create_app(config, self.svc))) as http:
            headers = {"Origin": str(http.make_url("/").origin()), "Authorization": "tma " + signed_init_data(A)}
            url = "/api/buyers/buyer/paid-reply"
            response = await http.get(url, headers=headers, params={"connection_id": self.cid})
            self.assertEqual(await response.json(), {"text": "", "enabled": False})
            body = {"connection_id": self.cid, "text": "  Спасибо!  ", "enabled": True}
            for changes in ({"enabled": "true"}, {"text": " "}, {"text": "x" * 1501}, {"chat_id": "other"}):
                self.assertEqual((await http.patch(url, headers=headers, json={**body, **changes})).status, 400)
            self.assertEqual((await http.patch(url, headers=headers, json={**body, "connection_id": self.cid + 1})).status, 403)
            self.assertEqual((await http.patch(url.replace("/buyer/", "/foreign/"), headers=headers, json=body)).status, 403)
            response = await http.patch(url, headers=headers, json=body)
            self.assertEqual(await response.json(), {"text": "Спасибо!", "enabled": True})
            response = await http.patch(url, headers=headers, json={**body, "text": "Благодарю!"})
            self.assertEqual(await response.json(), {"text": "Благодарю!", "enabled": True})
            response = await http.patch(url, headers=headers, json={**body, "text": "Благодарю!", "enabled": False})
            self.assertEqual(await response.json(), {"text": "Благодарю!", "enabled": False})
            response = await http.get(url, headers=headers, params={"connection_id": self.cid})
            self.assertEqual(await response.json(), {"text": "Благодарю!", "enabled": False})
        self.client.send_message.assert_not_awaited()

    async def test_custom_default_disabled_and_other_connection(self):
        await self.set_rule()
        self.now += timedelta(seconds=5)
        custom = self.paid("custom")
        other = self.paid("other", "buyer-2")
        await self.play(self.event(custom), self.event(other))
        await self.set_rule(enabled=False)
        self.now += timedelta(seconds=5)
        await self.play(self.event(self.paid("disabled")))

        await self.set_rule(enabled=True)
        cid2 = self.connect_test_account(A, "second-seller")
        ctx2 = self.ctx.for_connection(cid2)
        ctx2.scope.update_settings({"paid_reply_enabled": True, "paid_reply_text": "Ответ другого аккаунта"})
        self.now += timedelta(seconds=5)
        await self.play(self.event(custom, user_ids=["second-seller", "buyer"]), ctx=ctx2)
        self.assertEqual([call.args for call in self.client.send_message.await_args_list], [
            ("chat-custom", "Личный ответ {buyer_name}"), ("chat-other", "Общий ответ"),
            ("chat-disabled", "Общий ответ"), ("chat-custom", "Ответ другого аккаунта"),
        ])

    async def test_duplicate_on_restart_after_uncertain_send_and_disable(self):
        await self.set_rule()
        self.now += timedelta(seconds=5)
        paid = self.event(self.paid("uncertain"))
        self.client.send_message.side_effect = TimeoutError
        await self.play(paid, paid)
        self.assertTrue(self.ctx.scope.has_event("paid_reply", "uncertain"))
        self.client.send_message.side_effect = None
        await self.play(paid)
        await self.set_rule(enabled=False)
        await self.play(paid)
        self.client.send_message.assert_awaited_once_with("chat-uncertain", "Личный ответ {buyer_name}")

    async def test_chat_permission_fresh_identity_and_quantity(self):
        await self.set_rule()
        self.now += timedelta(seconds=5)
        events = [self.event(self.paid("denied"), texting_allowed=False),
                  self.event(self.paid("unknown"), texting_allowed=None),
                  self.event(self.paid("group"), user_ids=["seller", "buyer", "other"]),
                  self.event(self.paid("wrong-buyer"), fresh=self.paid("wrong-buyer", "foreign")),
                  self.event(self.paid("bulk", quantity={"quantity": 2})),
                  self.event(self.paid("fresh-bulk"), fresh=self.paid("fresh-bulk", quantity={"quantity": 2}))]
        await self.play(*events)
        self.client.send_message.assert_not_awaited()
        fresh = self.paid("real")
        await self.play(self.event({**fresh, "buyer_id": "", "chat_id": "spoofed"}, fresh=fresh))
        self.client.send_message.assert_awaited_once_with("chat-real", "Личный ответ {buyer_name}")

    async def test_custom_paid_reply_requires_explicit_payment_time(self):
        await self.set_rule()
        self.now += timedelta(seconds=5)
        for i, value in enumerate((None, "not-a-time", "2026-12-10T08:00:00", True)):
            deal_id = f"unknown-payment-{i}"
            await self.play(self.event(self.paid(deal_id, paid_at=value)))
            self.client.send_message.assert_not_awaited()
            self.assertFalse(self.ctx.scope.has_event("paid_reply", deal_id))
        # No replay or substitute inference: a separate fresh event carrying an
        # explicit payment timestamp still follows the normal guarded path.
        await self.play(self.event(self.paid("known-payment")))
        self.client.send_message.assert_awaited_once_with("chat-known-payment", "Личный ответ {buyer_name}")

    async def test_rule_and_payment_same_second_sends_and_retry_does_not_stick(self):
        await self.set_rule()
        # Правило и оплата в одну секунду: раньше это давало stale и держало claim.
        same_second = self.paid("same-second")
        await self.play(self.event(same_second))
        self.client.send_message.assert_awaited_once_with("chat-same-second", "Личный ответ {buyer_name}")
        self.assertTrue(self.ctx.scope.has_event("paid_reply", "same-second"))
        # Повтор после сдвига времени не должен получать duplicate из-за застрявшего маркера.
        self.now += timedelta(seconds=5)
        await self.play(self.event(self.paid("same-second", created_at=self.now.isoformat(),
                                            paid_at=self.now.isoformat(), completed_at=self.now.isoformat())))
        self.assertEqual(self.client.send_message.await_count, 1)

    async def test_history_import_replay_and_old_unseen_order(self):
        old = self.paid("old")
        # Старый заказ создан до правила: правило не должно применяться к нему.
        self.now += timedelta(seconds=30)
        await self.set_rule()
        self.now += timedelta(seconds=5)
        imported = self.paid("imported")
        self.client.list_my_deals.return_value = {"items": [imported], "has_next": False}
        self.assertEqual(await self.listener()._sync_sales_history(self.ctx, self.client), (1, 1))
        self.assertIsNotNone(self.ctx.scope.get_deal_by_playerok_id("imported"))
        self.client.send_message.assert_not_awaited()
        await self.play(self.event(imported), self.event(old))
        self.client.send_message.assert_not_awaited()
