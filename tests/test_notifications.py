import asyncio
import sys
import types
import unittest
from datetime import timedelta

from modules.notifications import EventNotifier

from tests.base import A, B
from tests.test_listener import EvClient, EvFactory, ListenerBase, deal, until


def msg(i, chat="chat-1", text="Здравствуйте, есть в наличии?"):
    return {"id": i, "chat_id": chat, "text": text}


class MsgClient(EvClient):
    async def run_deal_events(self, on_deal, on_message=None):
        for step in (self.runs.pop(0) if self.runs else []):
            if isinstance(step, Exception):
                raise step
            if "text" in step:
                if on_message:
                    await on_message(step)
            else:
                await on_deal(step)
        await asyncio.Event().wait()


class MsgFactory(EvFactory):
    async def create(self, creds):
        self.calls.append(creds)
        return MsgClient(creds, self.runs.setdefault(creds, []))


class NotifyBase(ListenerBase):
    def setUp(self):
        super().setUp()
        self.sent, self.fail_next = [], 0

        async def send(tid, text):
            if self.fail_next:
                self.fail_next -= 1
                raise RuntimeError("Telegram недоступен")
            self.sent.append((tid, text))

        self.mgr.factory = self.factory = MsgFactory()
        self.lm.notifier = EventNotifier(send)

    async def run_events(self, tid, steps):
        self.factory.runs["tokA" if tid == A else "tokB"] = [steps]
        await self.lm.start(self.ctx[tid], self.cid[tid])

    def to(self, tid):
        return [t for who, t in self.sent if who == tid]


class TestSaleNotifications(NotifyBase):
    async def test_only_profile_owner_gets_it(self):
        await self.run_events(A, [deal("d1", "PAID", price=300, name="Игра")])
        await self.run_events(B, [])
        self.assertTrue(await until(lambda: len(self.sent) == 1))
        await asyncio.sleep(0.05)
        self.assertEqual([who for who, _ in self.sent], [A])
        self.assertIn("Игра", self.to(A)[0])
        self.assertIn("300 ₽", self.to(A)[0])
        self.assertEqual(self.to(B), [])

    async def test_one_notification_per_deal_across_status_changes(self):
        await self.run_events(A, [deal("d1", "PAID"), deal("d1", "SENT"), deal("d1", "CONFIRMED"), deal("d1", "PAID")])
        self.assertTrue(await until(lambda: len(self.sent) == 1))
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.sent), 1)

    async def test_refunds_and_failed_deals_notify_separately_from_sales(self):
        await self.run_events(A, [deal("p", "PENDING"), deal("r", "ROLLED_BACK"), deal("f", "FAILED"),
                                  deal("i", "PAID", "IN"), deal("p", "PAID", name="Оплачен позже")])
        self.assertTrue(await until(lambda: len(self.sent) == 3))
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.sent), 3)
        self.assertTrue(any("Оплачен позже" in text for text in self.to(A)))
        self.assertTrue(any("возврат средств" in text for text in self.to(A)))
        self.assertTrue(any("неуспешно" in text for text in self.to(A)))

    async def test_refund_notifications_can_be_silenced_without_disabling_sales(self):
        self.ctx[A].scope.update_settings({"notify_refunds": False})
        await self.run_events(A, [deal("r", "ROLLED_BACK"), deal("d", "PAID")])
        self.assertTrue(await until(lambda: len(self.sent) == 1))
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Новая продажа", self.to(A)[0])

    async def test_telegram_failure_is_retried_on_next_event(self):
        self.fail_next = 1
        await self.run_events(A, [deal("d1", "PAID"), deal("d1", "SENT")])
        self.assertTrue(await until(lambda: len(self.sent) == 1))
        self.assertIn("товар передан", self.to(A)[0])
        self.assertEqual(len(self.ctx[A].scope.list_deals()), 1)            # сделка записана в любом случае

    async def test_setting_off_silences_but_stats_still_collected(self):
        self.ctx[A].scope.update_settings({"notify_sales": False})
        await self.run_events(A, [deal("d1", "PAID"), deal("d1", "CONFIRMED", price=100)])
        self.assertTrue(await until(lambda: self.ctx[A].scope.get_deal_by_playerok_id("d1") is not None
                                    and self.ctx[A].scope.get_deal_by_playerok_id("d1").category == "success"))
        self.assertEqual(self.sent, [])
        self.now += timedelta(seconds=1)
        self.assertIn("Продано: 1 на 100", self.report(A))


class TestBuyerNotificationActions(NotifyBase):
    async def test_sale_notification_has_reply_confirm_and_refund_actions(self):
        captured = []

        async def send_actions(tid, text, actions):
            captured.append((tid, text, actions))

        notifier = EventNotifier(lambda tid, text: asyncio.sleep(0), send_actions=send_actions)
        result = await notifier.on_deal(
            self.ctx[A],
            {"id": "deal-77", "status": "PAID", "direction": "OUT", "item_name": "Test",
             "item_price": 150, "chat_id": "chat-77"},
        )
        self.assertEqual(result, "sent")
        self.assertEqual(captured[0][0], A)
        self.assertEqual({action for _label, action, _ref in captured[0][2]}, {"reply", "confirm", "refund"})
        self.assertIn(("✉️ Ответить покупателю", "reply", "chat-77"), captured[0][2])

    async def test_message_notification_has_reply_action(self):
        captured = []

        async def send_actions(tid, text, actions):
            captured.append((tid, text, actions))

        notifier = EventNotifier(lambda tid, text: asyncio.sleep(0), send_actions=send_actions)
        result = await notifier.on_message(self.ctx[A], {"id": "msg-77", "chat_id": "chat-77", "text": "Здравствуйте"})
        self.assertEqual(result, "sent")
        self.assertEqual(captured[0][2], [("✉️ Ответить покупателю", "reply", "chat-77")])


class TestBuyerNotificationActions(NotifyBase):
    async def test_sale_notification_has_reply_confirm_and_refund_actions(self):
        captured = []

        async def send_actions(tid, text, actions):
            captured.append((tid, text, actions))

        notifier = EventNotifier(lambda tid, text: asyncio.sleep(0), send_actions=send_actions)
        result = await notifier.on_deal(
            self.ctx[A],
            {"id": "deal-77", "status": "PAID", "direction": "OUT", "item_name": "Test",
             "item_price": 150, "chat_id": "chat-77"},
        )
        self.assertEqual(result, "sent")
        self.assertEqual(captured[0][0], A)
        self.assertEqual({action for _label, action, _ref in captured[0][2]}, {"reply", "confirm", "refund"})
        self.assertIn(("✉️ Ответить покупателю", "reply", "chat-77"), captured[0][2])

    async def test_message_notification_has_reply_action(self):
        captured = []

        async def send_actions(tid, text, actions):
            captured.append((tid, text, actions))

        notifier = EventNotifier(lambda tid, text: asyncio.sleep(0), send_actions=send_actions)
        result = await notifier.on_message(self.ctx[A], {"id": "msg-77", "chat_id": "chat-77", "text": "Здравствуйте"})
        self.assertEqual(result, "sent")
        self.assertEqual(captured[0][2], [("✉️ Ответить покупателю", "reply", "chat-77")])


class TestMessageNotifications(NotifyBase):
    async def test_chat_messages_reach_only_their_owner_and_dedupe(self):
        await self.run_events(A, [msg("m1", "chat-A"), msg("m1", "chat-A"), msg("m2", "chat-A", "")])
        await self.run_events(B, [msg("b1", "chat-B", "Секрет клиента B")])
        self.assertTrue(await until(lambda: len(self.sent) == 3))
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.to(A)), 2)
        self.assertTrue(all("chat-A" in t for t in self.to(A)))
        self.assertTrue(all("Секрет клиента B" not in t for t in self.to(A)))
        self.assertEqual(len(self.to(B)), 1)
        self.assertIn("[без текста]", self.to(A)[1])

    async def test_no_chat_skipped_and_long_text_truncated(self):
        await self.run_events(A, [msg("m1", chat=""), msg("m2", text="x" * 1000)])
        self.assertTrue(await until(lambda: len(self.sent) == 1))
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.sent), 1)
        self.assertLess(len(self.to(A)[0]), 450)
        self.assertTrue(self.to(A)[0].endswith("…"))

    async def test_messages_setting_is_independent(self):
        self.ctx[A].scope.update_settings({"notify_messages": False})
        await self.run_events(A, [msg("m1"), deal("d1", "PAID")])
        self.assertTrue(await until(lambda: len(self.sent) == 1))
        self.assertIn("Новая продажа", self.to(A)[0])


class TestNotifyCommandAndAdapter(NotifyBase):
    def test_command_toggles_own_settings_only(self):
        self.assertIn("выключены", self.svc.set_notify(A, "sales", "off").text)
        self.assertFalse(self.ctx[A].scope.get_settings()["notify_sales"])
        self.assertNotIn("notify_sales", self.ctx[B].scope.get_settings())          # у B не изменилось
        self.assertIn("включены", self.svc.set_notify(A, "sales", "on").text)
        self.assertIn("выключены", self.svc.set_notify(A, "messages", "off").text)
        self.assertTrue(self.ctx[A].scope.get_settings()["notify_sales"])
        for bad in (("x", "on"), ("sales", "maybe"), ("", "")):
            self.assertIn("Формат", self.svc.set_notify(A, *bad).text)
        self.assertIn("🚫", self.svc.set_notify(5555, "sales", "on").text)           # без подписки

    async def test_adapter_filters_messages_and_registers_only_when_asked(self):
        from playerok.client import PlayerokClient
        mod = types.ModuleType("PlayerokAPI")
        mod.EventType = types.SimpleNamespace(NEW_DEAL="NEW_DEAL", DEAL_UPDATED="DEAL_UPDATED", NEW_MESSAGE="NEW_MESSAGE")
        requested, feed = [], []

        class Listener:
            def __init__(self):
                self.h = {}

            def on(self, ev):
                return lambda fn: self.h.setdefault(ev, fn)

            async def run(self):
                for m in feed:
                    if "NEW_MESSAGE" in self.h:
                        await self.h["NEW_MESSAGE"](types.SimpleNamespace(message=m))

        class Account:
            async def get_me(self):
                return types.SimpleNamespace(id="me-1")

            def listener(self, events):
                requested.append(list(events))
                return Listener()

        mod.Account = Account
        sys.modules["PlayerokAPI"] = mod
        self.addCleanup(lambda: sys.modules.pop("PlayerokAPI", None))
        M = types.SimpleNamespace
        feed.extend([M(id="1", chat_id="c", author_id="buyer", text="привет"),
                     M(id="2", chat_id="c", author_id="me-1", text="мой ответ"),
                     M(id="3", chat_id="c", author_id="buyer", text="sys", is_system=True),
                     M(id="4", chat_id="c", author_id="buyer", text="auto", is_auto_response=True),
                     M(id="5", chat_id="c", author_id="buyer", text="рассылка", is_bulk_messaging=True)])
        got = []

        async def on_msg(m):
            got.append(m)

        async def on_deal(d):
            pass
        client = PlayerokClient(Account(), None)
        await client.run_deal_events(on_deal, on_message=on_msg)
        self.assertEqual(got, [{"id": "1", "chat_id": "c", "text": "привет", "author_id": "buyer",
                                "buyer_name": None, "buyer_username": None}])
        self.assertIn("NEW_MESSAGE", requested[0])
        await client.run_deal_events(on_deal)                                       # без on_message сообщения не слушаем
        self.assertNotIn("NEW_MESSAGE", requested[1])


if __name__ == "__main__":
    unittest.main()
