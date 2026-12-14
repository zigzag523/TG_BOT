import asyncio
import unittest

from database.models import Plan
from modules.notifications import EventNotifier

from tests.base import A, B
from tests.test_bot_service import ServiceBase


class TestProfileScreens(ServiceBase):
    def test_notify_cycle_and_isolation(self):
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.assertIn("со звуком", self.svc.notify_screen(A).text)
        self.assertIn("без звука", self.svc.notify_screen(A, "sales").text)
        self.assertIn("выключено", self.svc.notify_screen(A, "sales").text)
        self.assertIn("со звуком", self.svc.notify_screen(A, "sales").text)
        self.svc.notify_screen(A, "sales")                       # A: без звука
        self.assertEqual(self.svc._notify_mode(self.repo.scope(self.repo.find_user_by_telegram_id(A).id).get_settings(), "sales"), "silent")
        self.assertIn("🔔 со звуком", self.svc.notify_screen(B).text)   # у B настройки не изменились

    def test_notify_requires_feature(self):
        self.svc._ctx(A)                                         # без подписки
        self.assertTrue(self.svc.notify_screen(A, "sales").text.startswith("🚫"))

    def test_timezone_and_status_screens(self):
        self.give(A, Plan.PRO)
        self.assertIn("Europe/Moscow", self.svc.timezone_screen(A, "Europe/Moscow").text)
        self.assertEqual(self.svc.timezone_screen(A, "Bad/Zone ").text.count("Неизвестный"), 1)
        st = self.svc.status(A)
        self.assertIn("✅ PRO", st.text)
        self.assertEqual(st.menu[0][1], "m:main:activate:")
        self.assertEqual(len(self.svc.profile(A).menu), 6)

    def test_silent_flag_reaches_sender(self):
        self.give(A, Plan.START)
        self.svc.notify_screen(A, "sales")                       # без звука
        got = []

        async def send(tid, text, **kw):
            got.append(kw)
        ctx = self.svc.perms.authorize(A, __import__("core.permissions", fromlist=["Feature"]).Feature.NEW_SALES)
        deal = {"id": "d1", "direction": "OUT", "status": "PAID", "item_price": 10, "item_name": "x"}
        asyncio.run(EventNotifier(send).on_deal(ctx, deal))
        self.assertEqual(got, [{"silent": True}])


if __name__ == "__main__":
    unittest.main()


class TestReadAllChats(unittest.TestCase):
    def test_client_marks_only_unread_and_verifies(self):
        from types import SimpleNamespace as NS
        from playerok.client import PlayerokClient

        calls = []

        class Chats:
            async def search(self, first=20, after=None):
                return NS(items=[NS(id="c1", unread_messages_counter=2, participants=[], deals=[]),
                                 NS(id="c2", unread_messages_counter=0, participants=[], deals=[]),
                                 NS(id="c3", unread_messages_counter=1, participants=[], deals=[])],
                          has_next_page=False, end_cursor=None)

            async def mark_read(self, chat_id):
                calls.append(chat_id)
                return NS(unread_messages_counter=1 if chat_id == "c3" else 0)       # c3: Playerok не подтвердил

        class Acc:
            chats = Chats()
            async def get_me(self):
                return NS(unread_chats_counter=1)

        client = PlayerokClient(Acc(), None)
        result = asyncio.run(client.mark_all_chats_read())
        self.assertEqual(calls, ["c1", "c3"])
        self.assertEqual(result, {"marked": 1, "failed": 1, "unread_left": 1})


class TestEternalOnline(ServiceBase):
    def _run_loop(self, ticks=3):
        from playerok.listener import ListenerManager

        pings, sleeps = [], []

        class Client:
            async def whoami(self):
                pings.append(1)
                return "me"

        async def sleep(d):
            sleeps.append(d)
            if len(sleeps) >= ticks:
                raise asyncio.CancelledError

        lm = ListenerManager(self.repo, self.mgr, self.svc.perms, sleep=sleep)
        ctx = self.svc.perms.authorize_basic(A)
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(lm._online_keepalive_loop(ctx, Client()))
        return len(pings)

    def test_ping_only_when_enabled(self):
        self.give(A, Plan.START)
        self.assertEqual(self._run_loop(), 0)                    # по умолчанию выключено
        self.assertIn("включён", self.svc.online_toggle(A).text)
        self.assertEqual(self._run_loop(), 3)
        self.assertIn("выключен", self.svc.online_toggle(A).text)
        self.assertEqual(self._run_loop(), 0)

    def test_toggle_requires_access_and_is_per_user(self):
        self.assertTrue(self.svc.online_toggle(A).text.startswith("🚫"))   # без подписки
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.svc.online_toggle(A)
        self.assertIn("⚪ выкл", self.svc.profile(B).text)
