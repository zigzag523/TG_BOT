import asyncio
import unittest
from datetime import timedelta

from core.permissions import Feature
from database.models import Plan
from database.repository import DeliveryStockEmpty
from modules.customer_delivery import CustomerDelivery
from modules.digest import DigestService
from modules.recreate import (RecreateInputError, RecreateService, age_days_from_settings,
                               expiry_days_from_settings, normalize_age_days, remaining_days_from_approval)
from modules.recreate_schedule import RecreateSchedule
from tests.base import A, B, OWNER
from tests.test_bot_service import ServiceBase
from tests.test_priority1 import OldCardClient, nosleep


def run(coro):
    return asyncio.run(coro)


class TestAgeSetting(ServiceBase):
    def test_range_1_to_29(self):
        self.assertEqual([normalize_age_days(x) for x in ("1", 29, " 7 ")], [1, 29, 7])
        for bad in ("0", "30", "abc", "-1", "1.5", ""):
            with self.assertRaises(RecreateInputError):
                normalize_age_days(bad)
        self.assertEqual(age_days_from_settings({"recreate_age_days": 99}), 15)
        # Старый ключ сохраняет прежнюю выборку, новый — окно до окончания.
        self.assertEqual(age_days_from_settings({"recreate_age_days": 7}), 7)
        self.assertEqual(expiry_days_from_settings({"recreate_age_days": 7}), 23)
        self.assertEqual(age_days_from_settings({"recreate_expiry_days": 7}), 23)
        self.assertEqual(expiry_days_from_settings({"recreate_expiry_days": 7}), 7)
        self.assertEqual(remaining_days_from_approval("2026-11-16T12:00:00Z", self.now), 15)

    def test_scan_uses_age(self):                 # одобрено 2026-11-10, «сейчас» 2026-12-01 → 21 день
        self.give(A, Plan.ULTRA)
        svc = RecreateService(nosleep, clock=lambda: self.now)
        for age, found in ((15, 1), (21, 1), (22, 0), (29, 0)):
            self.assertEqual(len(run(svc.find_older_than(OldCardClient(), 1, None, age))[0]), found, age)

    def test_command_persists_and_checks_plan(self):
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.PRO)
        self.assertIn("🚫", run(self.svc.recreate_age_set(B, "7")).text)
        self.assertIn("⚠️", run(self.svc.recreate_age_set(A, "30")).text)
        self.assertIn("✅", run(self.svc.recreate_age_set(A, "7")).text)
        self.assertEqual(self.scope(A).get_settings()["recreate_expiry_days"], 7)
        self.assertNotIn("recreate_age_days", self.scope(A).get_settings())
        self.assertNotIn("recreate_age_days", self.scope(B).get_settings())


class TestDeliveryLimit(ServiceBase):
    class Client:
        async def get_item(self, item_id): return {"id": item_id}
        async def get_deal(self, deal_id): return {"id": deal_id, "direction": "OUT", "status": "PAID", "item_id": "i1", "chat_id": "c"}
        async def send_message(self, chat_id, text): self.sent.append(text)
        sent: list

    def test_limit_alerts_and_stops_without_duplicates(self):
        self.give(A, Plan.ULTRA)
        told, client = [], self.Client()
        client.sent = []

        async def notify(tid, text): told.append(text)
        cd = CustomerDelivery(self.secrets, self.repo, notify=notify, perms=self.perms, manager=self.delivery_manager())
        self.connect_test_account(A)
        ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY)

        async def go():
            self.cache_delivery_client(cd.manager, ctx, client)
            await cd.add_item(ctx, client, "i1", "SECRET")
            self.assertTrue(await cd.set_limit(ctx, "i1", 2, 1))
            deal = lambda n: {"direction": "OUT", "status": "PAID", "id": f"d{n}", "item_id": "i1", "chat_id": "c"}
            res = [await cd.handle(ctx, client, deal(n)) for n in (1, 2, 3)]
            self.assertEqual(res, ["sent", "sent", "no_stock"])
            await cd.handle(ctx, client, deal(3))                                  # повтор события: второго предупреждения нет
            await cd.handle(ctx, client, deal(1))                                  # повтор уже выданной сделки: лимит не списывается
        run(go())
        self.assertEqual(len(client.sent), 2)
        self.assertEqual(len(told), 3)                                             # осталось 1, осталось 0, сделка d3
        self.assertEqual(ctx.scope.get_customer_delivery_item("i1")["stock_left"], 0)
        self.assertFalse(any("SECRET" in t for t in told))

    def test_no_limit_means_unlimited_and_repo_raises_at_zero(self):
        self.give(A, Plan.ULTRA)
        scope = self.scope(A)
        scope.set_customer_delivery_item("i1", "ref")
        for n in range(3):
            self.repo.begin_customer_delivery(scope.user_id, f"d{n}", "i1", "c", "ref")
        scope.set_customer_delivery_stock("i1", 0)
        with self.assertRaises(DeliveryStockEmpty):
            self.repo.begin_customer_delivery(scope.user_id, "dx", "i1", "c", "ref")
        self.assertIsNone(self.repo.get_customer_delivery(scope.user_id, "dx"))


class TestFeedback(ServiceBase):
    def test_feedback_available_without_subscription_and_owner_only(self):
        prompt = self.svc.feedback_start(A, "suggestion")
        self.assertIn("предложение", prompt.text)
        self.assertTrue(self.svc.dialog_uses_menu_panel(A))
        self.assertFalse(self.svc.dialog_keeps_input(A))
        saved = run(self.svc.dialog_input(A, "Добавьте фильтр по статусу товара"))
        self.assertIn("Спасибо", saved.text)
        self.assertFalse(self.svc.dialog_active(A))
        self.assertIn("Добавьте фильтр", self.svc.owner_feedback_list(OWNER).text)
        self.assertIn("только владельцу", self.svc.owner_feedback_list(A).text)

    def test_feedback_redacts_labelled_credentials_before_persisting(self):
        self.svc.feedback_start(A, "other")
        self.assertFalse(self.svc.dialog_keeps_input(A, "Пароль: super-secret-123"))
        run(self.svc.dialog_input(A, "Не работает. Пароль: super-secret-123, token=abc123"))
        owner_view = self.svc.owner_feedback_list(OWNER).text
        self.assertIn("[скрыто]", owner_view)
        self.assertNotIn("super-secret-123", owner_view)
        self.assertNotIn("abc123", owner_view)



class TestRecreateSchedule(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.connect_test_account(A, "stage38-account")
        self.told = []

        async def notify(tid, text): self.told.append(text)
        self.rec = RecreateService(nosleep, clock=lambda: self.now)
        self.sched = RecreateSchedule(self.rec, self.repo, notify=notify)
        self.ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)

    def manual_done(self, client):
        rep = run(self.rec.run_older_items(self.ctx, client, ["old"]))
        self.assertEqual(rep["done"], ["old"])

    def test_needs_manual_run_and_valid_args(self):
        with self.assertRaises(RecreateInputError):
            run(self.sched.create(self.ctx, 60))
        self.manual_done(OldCardClient())
        for bad in ((30,), (60, 6), (60, 3, 2, 0), (60, 1, 1, 169)):
            with self.assertRaises(RecreateInputError):
                run(self.sched.create(self.ctx, *bad))
        task = run(self.sched.create(self.ctx, 60, 1, 3, 24))
        self.assertEqual(task.settings["per_day"], 3)
        with self.assertRaises(RecreateInputError):                                  # второе расписание не создаётся
            run(self.sched.create(self.ctx, 60))

    def test_failure_quarantine_backoff_and_release(self):
        client = OldCardClient()
        self.manual_done(client)
        run(self.sched.create(self.ctx, 60, 1, 5, 24))
        client.mismatch_copy = True
        self.now += timedelta(hours=2)
        self.assertEqual(run(self.sched.run_due(self.ctx, client)), 1)
        st = run(self.sched._task(self.ctx)).settings
        self.assertEqual(st["consecutive_failures"], 1)
        self.assertGreater(st["quarantine_until"], self.repo.now_iso())
        self.assertTrue(any("карантин 24 ч" in t for t in self.told))
        calls = len(client.calls)
        self.now += timedelta(hours=3)
        self.assertEqual(run(self.sched.run_due(self.ctx, client)), 0)               # карантин: к Playerok не обращаемся
        self.assertEqual(len(client.calls), calls)
        self.assertTrue(run(self.sched.release_quarantine(self.ctx)))
        self.now += timedelta(hours=3)
        self.assertEqual(run(self.sched.run_due(self.ctx, client)), 1)               # копия прошлой попытки на месте → снова сбой
        self.assertEqual(run(self.sched._task(self.ctx)).settings["consecutive_failures"], 1)

    def test_blocked_by_unknown_until_ack_and_daily_limit(self):
        client = OldCardClient()
        self.manual_done(client)
        run(self.sched.create(self.ctx, 60, 1, 1, 24))
        self.now += timedelta(hours=2)
        self.assertEqual(run(self.sched.run_due(self.ctx, client)), 0)               # за 24 ч уже 1 из 1
        self.assertTrue(run(self.sched._task(self.ctx)).settings["last_result"]["daily_limit"])
        self.ctx.scope.recreate_begin("x", '{"old":{"id":"x"}}')
        self.ctx.scope.recreate_update("x", "unknown", error="TimeoutError")
        self.now += timedelta(hours=30)
        calls = len(client.calls)
        self.assertEqual(run(self.sched.run_due(self.ctx, client)), 0)
        self.assertEqual(len(client.calls), calls)
        self.assertTrue(any("приостановлено" in t for t in self.told))
        self.assertTrue(self.ctx.scope.recreate_ack("x"))
        self.assertEqual(self.ctx.scope.recreate_blocking(), [])


class TestDigest(ServiceBase):
    class Client:
        async def list_my_items(self, status, cursor, first=20):
            return {"items": [{"status": "EXPIRED"}] * 2, "has_next": True, "end_cursor": "x", "total": 7}

    def test_sent_once_per_local_day_inside_window(self):
        self.give(A, Plan.ULTRA)
        told = []

        async def notify(tid, text): told.append(text)
        svc, ctx = DigestService(self.repo, notify), self.perms.authorize_basic(A)

        async def client(): return self.Client()
        send = lambda: run(svc.send_if_due(ctx, client))
        self.assertFalse(send())                                                     # выключен по умолчанию
        ctx.scope.update_settings({"digest_enabled": True, "digest_hour": 13, "stats_timezone": "UTC"})
        self.assertFalse(send())                                                     # сейчас 12:00 UTC — рано
        ctx.scope.update_settings({"digest_hour": 12})
        self.assertTrue(send())
        self.assertFalse(send())                                                     # повтор в тот же день не уходит
        self.assertIn("EXPIRED: 7", told[0])
        self.assertIn("Автовыдача", told[0])
        self.now += timedelta(days=1)
        self.assertTrue(send())
        self.now += timedelta(days=1, hours=7)                                       # вне окна 12:00–18:00
        self.assertFalse(send())

    def test_failed_send_is_retried_and_api_failure_is_not_fatal(self):
        self.give(A, Plan.START)
        calls = []

        async def notify(tid, text):
            calls.append(text)
            if len(calls) == 1:
                raise RuntimeError("telegram down")
        svc, ctx = DigestService(self.repo, notify), self.perms.authorize_basic(A)
        ctx.scope.update_settings({"digest_enabled": True, "digest_hour": 12, "stats_timezone": "UTC"})

        async def broken(): raise RuntimeError("no connection")
        self.assertFalse(run(svc.send_if_due(ctx, broken)))
        self.assertTrue(run(svc.send_if_due(ctx, broken)))
        self.assertIn("EXPIRED: н/д", calls[1])


class TestDialogs(ServiceBase):
    def test_age_dialog_and_plan_check(self):
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.START)
        self.assertIn("🚫", run(self.svc.dialog_start(B, "age")).text)
        self.assertFalse(self.svc.dialog_active(B))
        r = run(self.svc.dialog_start(A, "age"))
        self.assertTrue(self.svc.dialog_active(A) and "m:dlg:cancel:" in self.labels(r))
        self.assertIn("⚠️", run(self.svc.dialog_input(A, "99")).text)
        self.assertTrue(self.svc.dialog_active(A))                                   # ошибка ввода не закрывает диалог
        self.assertIn("✅", run(self.svc.dialog_input(A, "7")).text)
        self.assertFalse(self.svc.dialog_active(A))
        self.assertEqual(self.scope(A).get_settings()["recreate_expiry_days"], 7)
        self.assertNotIn("recreate_age_days", self.scope(A).get_settings())

    def test_edit_steps_cancel_and_expiry(self):
        self.give(A, Plan.PRO)
        run(self.svc.dialog_start(A, "edit"))
        run(self.svc.dialog_input(A, "bad id"))
        self.assertEqual(self.svc._dialog[A].step, "item")
        run(self.svc.dialog_input(A, "item1"))
        run(self.svc.dialog_input(A, "color"))
        self.assertEqual(self.svc._dialog[A].step, "field")
        run(self.svc.dialog_input(A, "price"))
        self.assertEqual((self.svc._dialog[A].step, self.svc._dialog[A].data["field"]), ("value", "price"))
        self.assertIn("Отменено", self.svc.dialog_cancel(A).text)
        self.assertFalse(self.svc.dialog_active(A))
        run(self.svc.dialog_start(A, "edit"))
        self.now += timedelta(minutes=11)
        self.assertFalse(self.svc.dialog_active(A))

    def test_digest_supports_user_selected_hour_and_minute(self):
        self.give(A, Plan.START)
        reply = run(self.svc.digest_set(A, "on 12:30"))
        self.assertIn("12:30", reply.text)
        settings = self.scope(A).get_settings()
        self.assertEqual((settings["digest_hour"], settings["digest_minute"]), (12, 30))
        self.scope(A).update_settings({"stats_timezone": "UTC"})
        ctx = self.perms.authorize_basic(A)
        ctx = self.perms.authorize_basic(A)
        self.assertFalse(self.svc.digest.is_due(ctx))
        self.now += timedelta(minutes=30)
        self.assertTrue(self.svc.digest.is_due(ctx))

    def test_digest_command_toggle(self):
        self.give(A, Plan.START)
        self.assertIn("✅", run(self.svc.digest_set(A, "on 8")).text)
        self.assertEqual(self.scope(A).get_settings()["digest_hour"], 8)
        self.assertIn("⚠️", run(self.svc.digest_set(A, "on 25")).text)
        self.assertIn("🔕", run(self.svc.digest_set(A, "off")).text)
        self.assertFalse(self.scope(A).get_settings()["digest_enabled"])


if __name__ == "__main__":
    unittest.main()
