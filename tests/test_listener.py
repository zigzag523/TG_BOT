import asyncio
import sys
import time
import types
import unittest
from datetime import timedelta

from bot.service import BotService
from core.connections import ClientAuthError, ClientRateLimited, ClientTransientError, ConnectionManager
from core.permissions import Feature
from database.models import Plan
from modules.auto_confirm import AutoConfirm
from playerok.listener import ListenerManager

from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_connect_flow import KEY as TOKEN


def deal(i, status, direction="OUT", price=100.0, name="Товар"):
    return {"id": i, "status": status, "direction": direction, "item_name": name, "item_price": price}


class EvClient:
    def __init__(self, creds, runs, history=None):
        self.creds, self.runs, self.closed = creds, runs, False
        self.history = history if history is not None else {}
        self.deals = {}

    async def list_my_deals(self, cursor=None, first=20):
        value = self.history.get(self.creds, {}).get(cursor, {"items": [], "has_next": False, "end_cursor": None})
        if isinstance(value, Exception):
            raise value
        return value

    async def whoami(self):
        return "acc-" + self.creds

    def verified_account_id(self):
        return "acc-" + self.creds

    async def get_balance(self):
        return {"available": 100, "value": 100}

    async def get_deal(self, deal_id):
        return dict(self.deals[str(deal_id)])

    async def mark_deal_sent(self, deal_id):
        deal = self.deals[str(deal_id)]
        if deal.get("direction") != "OUT" or deal.get("status") != "PAID":
            raise ValueError("deal_not_paid")
        deal["status"] = "SENT"
        return dict(deal)

    async def confirm_deal(self, deal_id):
        deal = self.deals[str(deal_id)]
        if deal.get("status") != "SENT":
            raise ValueError("deal_not_sent")
        deal["status"] = "CONFIRMED"
        return dict(deal)

    async def close(self):
        self.closed = True

    async def run_deal_events(self, on_deal, on_message=None):
        steps = self.runs.pop(0) if self.runs else []
        for step in steps:
            if isinstance(step, Exception):
                raise step
            if step.get("id"):
                self.deals.setdefault(str(step["id"]), dict(step))
            await on_deal(step)
        await asyncio.Event().wait()           # как настоящий слушатель: блокируется, пока соединение живо


class EvFactory:
    def __init__(self):
        self.runs, self.history, self.calls, self.clients = {}, {}, [], {}

    async def create(self, creds):
        self.calls.append(creds)
        client = EvClient(creds, self.runs.setdefault(creds, []), self.history)
        self.clients[creds] = client
        return client


async def until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.01)
    return False


class ListenerBase(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START, 30)
        self.give(B, Plan.START, 60)
        self.factory, self.sleeps, self.notified = EvFactory(), [], []

        async def fake_sleep(d):
            self.sleeps.append(d)
            await asyncio.sleep(0)

        async def notify(tid, text):
            self.notified.append((tid, text))

        self.mgr = ConnectionManager(self.repo, self.secrets, self.factory, self.config, sleep=fake_sleep)
        self.lm = ListenerManager(self.repo, self.mgr, self.perms, notify=notify, sleep=fake_sleep,
                                  sync_page_pause=0)
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config, listeners=self.lm)
        self.ctx = {t: self.perms.authorize_basic(t) for t in (A, B)}
        self.cid = {t: self.mgr.add_connection(self.ctx[t], f"tok{n}") for t, n in ((A, "A"), (B, "B"))}
        self.ctx = {t: self.ctx[t].for_connection(self.cid[t]) for t in (A, B)}     # контекст активного аккаунта

    async def asyncTearDown(self):
        await self.lm.stop_all()

    def report(self, tid):
        return self.svc.callback(tid, "stats_day").text


class TestListener(ListenerBase):
    async def test_quantity_recorded_and_notified_without_automation(self):
        from unittest.mock import AsyncMock

        self.give(A, Plan.ULTRA, 30)
        self.lm.notifier = AsyncMock()
        self.lm.customer_delivery = AsyncMock()
        self.lm.auto_replies = AsyncMock()
        self.lm.auto_confirm = AutoConfirm()
        self.ctx[A].scope.set_connection_status(self.cid[A], "active", "acc-tokA")
        await self.lm.auto_confirm.set_enabled(self.perms.authorize(A, Feature.AUTO_CONFIRM), True)
        paid = dict(deal("bulk", "PAID"), quantity={"quantity": 2}, item_id="i", chat_id="chat")
        self.factory.runs["tokA"] = [[paid]]
        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: self.lm.notifier.on_deal.await_count > 0))
        self.assertEqual(self.ctx[A].scope.get_deal_by_playerok_id("bulk").status, "PAID")
        self.lm.customer_delivery.handle.assert_not_awaited()
        self.lm.auto_replies.handle_paid.assert_not_awaited()
        self.assertEqual(self.factory.clients["tokA"].deals["bulk"]["status"], "PAID")

    async def test_real_delivery_triggers_paid_reply_without_automatic_status_mutation(self):
        self.give(A, Plan.ULTRA, 30)
        self.ctx[A].scope.set_connection_status(self.cid[A], "active", "acc-tokA")
        ctx = self.perms.authorize(A, Feature.AUTO_CONFIRM)
        await AutoConfirm().set_enabled(ctx, True)

        class PaidReply:
            def __init__(self):
                self.calls = []

            async def handle_paid(self, ctx, client, deal, *, new_order=False):
                self.calls.append(str(deal["id"]))
                return "sent"

            async def handle_incoming(self, ctx, client, message):
                return False

        class VerifiedDelivery:
            async def handle(self, ctx, client, deal):
                return "sent"

        paid_reply = PaidReply()
        self.lm.auto_replies = paid_reply
        self.lm.customer_delivery = VerifiedDelivery()
        self.lm.auto_confirm = AutoConfirm()
        paid = deal("auto-confirmed", "PAID")
        paid.update({"item_id": "item-1", "item_name": "Digital product", "chat_id": "chat-1"})
        self.factory.runs["tokA"] = [[paid]]

        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: bool(paid_reply.calls)))
        self.assertEqual(paid_reply.calls, ["auto-confirmed"])
        await asyncio.sleep(0.05)
        self.assertFalse(self.ctx[A].scope.has_event("auto_confirm_delivery_verified", "auto-confirmed"))
        self.assertEqual(self.factory.clients["tokA"].deals["auto-confirmed"]["status"], "PAID")
        stored = self.ctx[A].scope.get_deal_by_playerok_id("auto-confirmed")
        self.assertEqual(stored.status, "PAID")

    async def test_real_numbers_reach_report_and_users_stay_separate(self):
        self.factory.runs["tokA"] = [[deal("d1", "PAID", price=100), deal("d1", "CONFIRMED", price=100),
                                      deal("d2", "PAID", price=50), deal("x", "CONFIRMED", "IN", 999)]]
        self.factory.runs["tokB"] = [[deal("d1", "PAID", price=7), deal("d1", "CONFIRMED", price=7)]]   # тот же ID сделки
        await self.lm.start(self.ctx[A], self.cid[A])
        await self.lm.start(self.ctx[B], self.cid[B])
        def settled():     # ждём КОНЕЧНОГО состояния: d1 подтверждена у обоих, d2 у A оплачена
            da, db = self.ctx[A].scope.get_deal_by_playerok_id("d1"), self.ctx[B].scope.get_deal_by_playerok_id("d1")
            return (da and da.category == "success" and db and db.category == "success"
                    and self.ctx[A].scope.get_deal_by_playerok_id("d2") is not None)
        self.assertTrue(await until(settled))
        self.now += timedelta(seconds=1)  # событие попадает внутрь скользящего интервала
        ra, rb = self.report(A), self.report(B)
        self.assertIn("Продано: 1 на 100", ra)
        self.assertIn("Оплачено, ждёт подтверждения (сейчас): 1 на 50", ra)
        self.assertNotIn("999", ra)                              # покупка самого пользователя (IN) не считается
        self.assertIn("Продано: 1 на 7", rb)

    async def test_confirmed_sale_uses_playerok_completed_at(self):
        completed = "2026-11-30T20:30:00Z"
        event = deal("dated", "CONFIRMED", price=25)
        event["completed_at"] = completed
        self.factory.runs["tokA"] = [[event]]
        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: self.ctx[A].scope.get_deal_by_playerok_id("dated") is not None))
        stored = self.ctx[A].scope.get_deal_by_playerok_id("dated")
        self.assertEqual(stored.success_at, completed)

    async def test_history_backfill_recovers_missed_outgoing_sales_across_pages(self):
        first = deal("missed-1", "CONFIRMED", price=120, name="Историческая продажа")
        first["completed_at"] = "2026-12-02T10:00:00Z"
        waiting = deal("missed-2", "PAID", price=40, name="Ожидающая сделка")
        waiting["created_at"] = "2026-12-02T09:30:00Z"
        second = deal("missed-3", "CONFIRMED", price=75, name="Продажа со второй страницы")
        second["completed_at"] = "2026-12-02T11:00:00Z"
        self.factory.history["tokA"] = {
            None: {"items": [first, waiting], "has_next": True, "end_cursor": "page-2", "total": 3},
            "page-2": {"items": [second], "has_next": False, "end_cursor": "page-2", "total": 3},
        }
        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: len(self.ctx[A].scope.list_deals()) == 3))
        rows = {d.playerok_deal_id: d for d in self.ctx[A].scope.list_deals()}
        self.assertEqual(rows["missed-1"].category, "success")
        self.assertEqual(rows["missed-1"].success_at, "2026-12-02T10:00:00Z")
        self.assertEqual(rows["missed-2"].category, "active")
        # PAID без доказанного времени оплаты не получает created_at как оплату.
        self.assertIsNone(rows["missed-2"].paid_at)
        self.assertFalse(rows["missed-2"].paid_at_verified)
        self.assertEqual(rows["missed-3"].category, "success")
        self.assertTrue(await until(lambda: "sales_sync_cursor" not in self.ctx[A].scope.get_settings()))   # курсор снимается после завершения

    async def test_history_backfill_enriches_websocket_sale_with_exact_completion_time(self):
        scope = self.ctx[A].scope
        scope.record_deal("exact-date", "CONFIRMED", "Товар", 1199)
        first = scope.get_deal_by_playerok_id("exact-date")
        self.assertEqual(first.success_at, "2026-12-01T12:00:00Z")

        result = scope.record_deal("exact-date", "CONFIRMED", "Товар", 1199,
                                   success_at="2026-12-02T12:15:30Z")
        updated = scope.get_deal_by_playerok_id("exact-date")
        self.assertEqual(result, "updated")
        self.assertEqual(updated.success_at, "2026-12-02T12:15:30Z")

    async def test_historical_completion_time_can_enrich_already_refunded_sale(self):
        scope = self.ctx[A].scope
        scope.record_deal("refunded-date", "CONFIRMED", "Товар", 1199)
        scope.record_deal("refunded-date", "ROLLED_BACK", "Товар", 1199)

        result = scope.record_deal("refunded-date", "CONFIRMED", "Товар", 1199,
                                   success_at="2026-11-30T12:15:30Z")
        updated = scope.get_deal_by_playerok_id("refunded-date")
        self.assertEqual(result, "updated")
        self.assertEqual(updated.category, "refund")
        self.assertEqual(updated.success_at, "2026-11-30T12:15:30Z")

    async def test_all_time_refund_summary_counts_refunds_without_api_timestamp(self):
        scope = self.ctx[A].scope
        scope.record_deal("undated-refund", "ROLLED_BACK", "Товар", 75,
                          historical=True, refund_at=None)
        self.assertEqual(scope.category_summary("refund"), (1, 75.0, 0, 1))
        self.assertEqual(scope.period_summary("refund_at", "2026-12-01T00:00:00Z",
                                               "2026-12-02T00:00:00Z")[0], 0)

    async def test_history_refund_uses_event_time_and_preserves_live_timestamp(self):
        scope = self.ctx[A].scope
        scope.record_deal("refund-time", "PAID", "Товар", 50,
                          paid_at="2026-11-01T09:00:00Z")
        scope.record_deal("refund-time", "ROLLED_BACK", "Товар", 50)  # live event timestamp is approximate
        before = scope.get_deal_by_playerok_id("refund-time")
        self.assertEqual(before.category, "refund")
        self.assertEqual(before.refund_at, "2026-12-01T12:00:00Z")  # timestamp live event in test clock

        result = scope.record_deal("refund-time", "ROLLED_BACK", "Товар", 50,
                                   refund_at="2026-11-02T11:12:13Z", historical=True)
        corrected = scope.get_deal_by_playerok_id("refund-time")
        self.assertEqual(result, "updated")
        self.assertEqual(corrected.refund_at, "2026-11-02T11:12:13Z")

        scope.record_deal("refund-time", "ROLLED_BACK", "Товар", 50,
                          refund_at=None, historical=True)
        preserved = scope.get_deal_by_playerok_id("refund-time")
        self.assertEqual(preserved.refund_at, "2026-11-02T11:12:13Z")

    async def test_history_backfill_persists_cursor_and_resumes_after_failure(self):
        self.factory.history["tokA"] = {
            None: {"items": [deal("resume-1", "CONFIRMED")], "has_next": True, "end_cursor": "resume-cursor"},
            "resume-cursor": ClientTransientError("temporary"),
        }
        with self.assertRaises(ClientTransientError):
            await self.lm._sync_sales_history(self.ctx[A], await self.mgr.get_client(self.ctx[A], self.cid[A]))
        self.assertEqual(self.ctx[A].scope.get_settings().get("sales_sync_cursor"), "resume-cursor")
        self.factory.history["tokA"]["resume-cursor"] = {
            "items": [deal("resume-2", "CONFIRMED")], "has_next": False, "end_cursor": None,
        }
        client = await self.mgr.get_client(self.ctx[A], self.cid[A])
        pages, changed = await self.lm._sync_sales_history(self.ctx[A], client)
        self.assertEqual((pages, changed), (1, 1))
        self.assertIsNotNone(self.ctx[A].scope.get_deal_by_playerok_id("resume-2"))
        self.assertNotIn("sales_sync_cursor", self.ctx[A].scope.get_settings())

    async def test_history_sync_cursors_are_isolated_between_users(self):
        self.factory.history["tokA"] = {
            None: {"items": [], "has_next": True, "end_cursor": "cursor-A"},
            "cursor-A": ClientTransientError("temporary"),
        }
        self.factory.history["tokB"] = {
            None: {"items": [], "has_next": True, "end_cursor": "cursor-B"},
            "cursor-B": ClientTransientError("temporary"),
        }
        clients = await asyncio.gather(
            self.mgr.get_client(self.ctx[A], self.cid[A]),
            self.mgr.get_client(self.ctx[B], self.cid[B]),
        )
        results = await asyncio.gather(
            self.lm._sync_sales_history(self.ctx[A], clients[0]),
            self.lm._sync_sales_history(self.ctx[B], clients[1]),
            return_exceptions=True,
        )
        self.assertTrue(all(isinstance(result, ClientTransientError) for result in results))
        self.assertEqual(self.ctx[A].scope.get_settings().get("sales_sync_cursor"), "cursor-A")
        self.assertEqual(self.ctx[B].scope.get_settings().get("sales_sync_cursor"), "cursor-B")

    async def test_live_event_and_history_backfill_do_not_double_count(self):
        same = deal("same-time", "CONFIRMED", price=99)
        self.factory.history["tokA"] = {None: {"items": [same], "has_next": False}}
        self.factory.runs["tokA"] = [[same]]
        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: self.ctx[A].scope.get_deal_by_playerok_id("same-time") is not None))
        await asyncio.sleep(0.03)
        rows = self.ctx[A].scope.list_deals()
        self.assertEqual(len([d for d in rows if d.playerok_deal_id == "same-time"]), 1)

    async def test_duplicates_and_garbage_ignored(self):
        self.factory.runs["tokA"] = [[deal("d", "PAID"), deal("d", "PAID"), deal("d", "CONFIRMED"), deal("d", "CONFIRMED"),
                                      deal("u", "WEIRD"), deal("p", "PENDING"), deal("", "PAID")]]
        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: self.ctx[A].scope.get_deal_by_playerok_id("d") is not None
                                    and self.ctx[A].scope.get_deal_by_playerok_id("d").category == "success"))
        await asyncio.sleep(0.05)
        self.assertEqual([d.playerok_deal_id for d in self.ctx[A].scope.list_deals()], ["d"])

    async def test_auth_error_stops_notifies_and_does_not_touch_other_user(self):
        self.factory.runs["tokA"] = [[ClientAuthError()]]
        await self.lm.start(self.ctx[A], self.cid[A])
        await self.lm.start(self.ctx[B], self.cid[B])
        self.assertTrue(await until(lambda: self.ctx[A].scope.get_connection(self.cid[A]).status == "auth_failed"))
        self.assertTrue(await until(lambda: self.lm._tasks[self.cid[A]][1].done()))
        # Уведомление отправляется после смены статуса: ждём сам факт, а не только статус
        # (иначе тест падает по таймауту под нагрузкой полного прогона).
        self.assertTrue(await until(lambda: len(self.notified) == 1))
        self.assertEqual(len(self.notified), 1)
        self.assertEqual(self.notified[0][0], A)
        self.assertIn("/reauth", self.notified[0][1])
        self.assertFalse(self.lm._tasks[self.cid[B]][1].done())
        self.assertEqual(self.ctx[B].scope.get_connection(self.cid[B]).status, "active")

    async def test_reconnect_with_backoff_then_receives(self):
        self.factory.runs["tokA"] = [[ClientTransientError()], [ClientTransientError()], [deal("r", "CONFIRMED")]]
        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: self.ctx[A].scope.get_deal_by_playerok_id("r") is not None))
        self.assertEqual(self.sleeps[:2], [5.0, 10.0])

    async def test_rate_limit_waits_longer(self):
        self.factory.runs["tokA"] = [[ClientRateLimited()], [deal("r", "CONFIRMED")]]
        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: self.ctx[A].scope.get_deal_by_playerok_id("r") is not None))
        self.assertEqual(self.sleeps[0], 60.0)

    async def test_start_is_idempotent_and_stop_is_per_user(self):
        self.assertTrue(await self.lm.start(self.ctx[A], self.cid[A]))
        self.assertFalse(await self.lm.start(self.ctx[A], self.cid[A]))
        await self.lm.start(self.ctx[B], self.cid[B])
        self.assertTrue(await until(lambda: len(self.factory.calls) == 2))
        self.assertEqual(sorted(self.factory.calls), ["tokA", "tokB"])
        await self.lm.stop(self.ctx[A].user_id)
        self.assertNotIn(self.cid[A], self.lm._tasks)
        self.assertFalse(self.lm._tasks[self.cid[B]][1].done())

    async def test_sweep_stops_only_expired_user(self):
        await self.lm.start(self.ctx[A], self.cid[A])
        await self.lm.start(self.ctx[B], self.cid[B])
        await until(lambda: len(self.factory.calls) == 2)
        self.now += timedelta(days=31)                           # у A 30 дней, у B 60
        self.assertEqual(await self.lm.sweep(), [self.ctx[A].user_id])
        self.assertNotIn(self.cid[A], self.lm._tasks)
        self.assertFalse(self.lm._tasks[self.cid[B]][1].done())

    async def test_listener_restarts_after_subscription_is_renewed(self):
        await self.lm.start(self.ctx[A], self.cid[A])
        self.assertTrue(await until(lambda: self.ctx[A].scope.get_connection(self.cid[A]).status == "active"))
        self.now += timedelta(days=31)
        self.assertEqual(await self.mgr.sweep(self.perms), [self.ctx[A].user_id])
        self.assertEqual(await self.lm.sweep(), [self.ctx[A].user_id])
        self.assertNotIn(self.cid[A], self.lm._tasks)

        self.give(A, Plan.START, 30)  # новая подписка, прежнее подключение остаётся в БД
        self.assertEqual(await self.lm.start_all(), 1)
        self.assertTrue(await until(lambda: self.cid[A] in self.lm._tasks
                                    and len(self.factory.calls) >= 2))
        self.assertEqual(self.ctx[A].scope.get_connection(self.cid[A]).status, "active")

    async def test_start_all_after_restart_skips_failed_connections(self):
        await self.lm.start(self.ctx[A], self.cid[A])
        await self.lm.start(self.ctx[B], self.cid[B])
        await until(lambda: len(self.factory.calls) == 2)
        await self.lm.stop_all()
        fresh = ListenerManager(self.repo, self.mgr, self.perms)
        self.assertEqual(await fresh.start_all(), 2)
        await fresh.stop_all()
        source = await self.mgr.get_client(self.ctx[A], self.cid[A])
        await self.mgr.on_auth_error(self.ctx[A], self.cid[A], source_client=source)    # A требует нового входа
        fresh2 = ListenerManager(self.repo, self.mgr, self.perms)
        self.assertEqual(await fresh2.start_all(), 1)
        await fresh2.stop_all()

    async def test_connect_flow_starts_listener_and_disconnect_stops_it(self):
        self.give(5001, Plan.START)
        self.factory.runs[TOKEN] = [[deal("n1", "PAID", price=40), deal("n1", "CONFIRMED", price=40)]]
        svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config,
                         listeners=self.lm)
        svc.connect_begin(5001)
        self.assertIn("✅", (await svc.connect_input(5001, TOKEN)).text)
        uid = self.repo.find_user_by_telegram_id(5001).id
        scope = self.repo.scope(uid)
        self.assertTrue(await until(lambda: (scope.get_deal_by_playerok_id("n1") is not None
                                             and scope.get_deal_by_playerok_id("n1").category == "success")))
        self.now += timedelta(seconds=1)
        self.assertIn("Продано: 1 на 40", svc.callback(5001, "stats_day").text)
        cid = scope.list_connections()[0].id
        self.assertIn(cid, self.lm._tasks)
        await svc.disconnect(5001)
        self.assertNotIn(cid, self.lm._tasks)


class TestAdapterEvents(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        sys.modules.pop("PlayerokAPI", None)

    def install(self, events, raises=None):
        mod = types.ModuleType("PlayerokAPI")
        mod.EventType = types.SimpleNamespace(NEW_DEAL="NEW_DEAL", DEAL_UPDATED="DEAL_UPDATED")

        class UnauthorizedError(Exception): ...
        class RateLimitError(Exception): ...

        class Listener:
            def __init__(self):
                self.handlers = {}

            def on(self, ev):
                return lambda fn: self.handlers.setdefault(ev, fn)

            async def run(self):
                for ev, payload in events:
                    await self.handlers[ev](payload)
                if raises:
                    raise raises(mod)

        class Account:
            def listener(self, events):
                return Listener()

        mod.UnauthorizedError, mod.RateLimitError, mod.Account = UnauthorizedError, RateLimitError, Account
        sys.modules["PlayerokAPI"] = mod
        return Account()

    async def test_events_converted_to_plain_dicts_and_handler_errors_survive(self):
        from playerok.client import PlayerokClient
        enum = lambda v: types.SimpleNamespace(value=v)
        d = types.SimpleNamespace(id=77, status=enum("confirmed"), direction=enum("OUT"),
                                  created_at="2026-11-30T20:00:00Z", completed_at="2026-11-30T20:30:00Z",
                                  item=types.SimpleNamespace(name="Игра", price=199))
        acc = self.install([("NEW_DEAL", types.SimpleNamespace(deal=d)), ("DEAL_UPDATED", types.SimpleNamespace(deal=None)),
                            ("DEAL_UPDATED", types.SimpleNamespace(deal=d))])
        got = []

        async def on_deal(x):
            got.append(x)
            if len(got) == 1:
                raise RuntimeError("сбой записи")                # не должен оборвать соединение
        await PlayerokClient(acc, None).run_deal_events(on_deal)
        self.assertEqual(got, [{"id": "77", "status": "CONFIRMED", "direction": "OUT",
                                "created_at": "2026-11-30T20:00:00Z", "completed_at": "2026-11-30T20:30:00Z",
                                "refund_at": None, "item_name": "Игра", "item_price": None, "item_id": "", "chat_id": "", "buyer_id": "", "buyer_username": None, "buyer_name": None, "review": None}] * 2)

    async def test_rollback_websocket_event_fetches_api_timestamp_when_subscription_omits_it(self):
        from playerok.client import PlayerokClient
        enum = lambda v: types.SimpleNamespace(value=v)
        raw = types.SimpleNamespace(id="refund-1", status=enum("rolled_back"), direction=enum("OUT"),
                                    item=types.SimpleNamespace(id="item-1", name="Товар", price=100))
        acc = self.install([("DEAL_UPDATED", types.SimpleNamespace(deal=raw))])
        async def get_deal(deal_id):
            self.assertEqual(deal_id, "refund-1")
            return types.SimpleNamespace(id=deal_id, status=enum("rolled_back"), direction=enum("OUT"),
                                         updated_at="2026-12-02T11:12:13Z",
                                         item=types.SimpleNamespace(id="item-1", name="Товар", price=100))
        acc.deals = types.SimpleNamespace(get=get_deal)
        got = []
        async def on_deal(deal):
            got.append(deal)
        await PlayerokClient(acc, None).run_deal_events(on_deal)
        self.assertEqual(got[0]["refund_at"], "2026-12-02T11:12:13Z")

    async def test_list_my_deals_uses_documented_filter_and_cursor(self):
        from playerok.client import PlayerokClient
        enum = lambda v: types.SimpleNamespace(value=v)
        raw = types.SimpleNamespace(id="D-1", status=enum("confirmed"), direction=enum("OUT"),
                                   created_at=None, completed_at=None,
                                   item=types.SimpleNamespace(name="Товар", price=50))
        acc = self.install([])
        calls = []

        class Deals:
            async def search(self, **kwargs):
                calls.append(kwargs)
                return types.SimpleNamespace(items=[raw], has_next_page=True,
                                             end_cursor="cursor-next", total_count=21)

        acc.deals = Deals()
        page = await PlayerokClient(acc, None).list_my_deals(cursor="cursor-prev", first=20)
        self.assertEqual(calls, [{"filter": {"direction": "OUT"}, "first": 20, "after": "cursor-prev"}])
        self.assertEqual(page["items"][0]["id"], "D-1")
        self.assertTrue(page["has_next"])
        self.assertEqual(page["end_cursor"], "cursor-next")
        self.assertEqual(page["total"], 21)

    async def test_unauthorized_translated(self):
        from playerok.client import PlayerokClient
        acc = self.install([], raises=lambda mod: mod.UnauthorizedError("токен tok"))
        with self.assertRaises(ClientAuthError) as ctx:
            await PlayerokClient(acc, None).run_deal_events(lambda d: None)
        self.assertNotIn("tok", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
