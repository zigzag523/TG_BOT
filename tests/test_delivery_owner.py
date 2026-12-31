import asyncio
import unittest
from datetime import timedelta
from pathlib import Path

from cryptography.fernet import Fernet

from bot.service import BotService
from core.connections import ClientAuthError, ClientRateLimited, ClientTransientError, ConnectionManager
from core.permissions import AccessDenied, FEATURE_MIN_PLAN, Feature
from core.secret_store import EncryptedFileSecretStore
from database.models import DEFAULT_FEATURES_BY_PLAN, Plan
from modules.auto_delivery import MAX_ATTEMPTS, AutoDelivery
from modules.auto_confirm import AutoConfirm
from playerok.listener import ListenerManager

from tests.base import A, B, OWNER, Base
from tests.test_bot_service import ServiceBase
from tests.test_listener import EvClient, EvFactory, until

ITEM, BAD_ITEM = "item-pro", "item-other"


class DeliveryClient(EvClient):
    deals, send_errors, sent, get_error = {}, [], [], None

    async def get_deal(self, deal_id):
        if DeliveryClient.get_error:
            raise DeliveryClient.get_error
        if str(deal_id) in self.deals:
            return dict(self.deals[str(deal_id)])
        return dict(DeliveryClient.deals[deal_id])

    async def send_message(self, chat_id, text):
        if DeliveryClient.send_errors:
            err = DeliveryClient.send_errors.pop(0)
            if err:
                raise err
        DeliveryClient.sent.append((chat_id, text))


class DFactory(EvFactory):
    async def create(self, creds):
        self.calls.append(creds)
        client = DeliveryClient(creds, self.runs.setdefault(creds, []))
        self.clients[creds] = client
        return client


def mk(i, status="PAID", item=ITEM, chat="chat-1", direction="OUT"):
    return {"id": i, "status": status, "direction": direction, "item_name": "Подписка", "item_price": 300.0,
            "item_id": item, "chat_id": chat, "buyer_id": "buyer-1"}


class DeliveryBase(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        DeliveryClient.deals, DeliveryClient.send_errors, DeliveryClient.sent, DeliveryClient.get_error = {}, [], [], None
        self.told = []

        async def notify(tid, text):
            self.told.append((tid, text))

        self.delivery = AutoDelivery(self.repo, self.secrets, self.config, notify=notify)
        self.ctx = self.perms.authorize_basic(OWNER)
        self.ctx.scope.update_settings({"delivery_enabled": True, "delivery_items": {ITEM: {"plan": "PRO", "days": 30}}})
        self.client = DeliveryClient("tokO", [])

    async def ev(self, deal, put=True):
        if put:
            DeliveryClient.deals[deal["id"]] = deal
        return await self.delivery.handle(self.ctx, self.client, deal)

    def sent_codes(self):
        return [t.split("код активации: ")[1].split("\n")[0] for _, t in DeliveryClient.sent]

    def n_licenses(self):
        return len(self.repo.list_licenses())

    def files(self):
        return list((Path(self.tmp.name) / "sec").glob("*.secret"))


class TestDelivery(DeliveryBase):
    async def test_manual_quantity_never_issues_or_resets(self):
        from unittest.mock import AsyncMock, patch

        self.svc.delivery = self.delivery
        with (patch.object(self.ctx.scope.__class__, "list_connections", return_value=[1]),
              patch.object(self.svc.connections, "get_client", AsyncMock(return_value=self.client)),
              patch("modules.auto_delivery.generate_code") as generate):
            for marker in ({}, 0, False, {"quantity": 3}):
                DeliveryClient.deals["d1"] = dict(mk("d1"), quantity=marker)
                reply = await self.svc.delivery_manual(OWNER, "d1 CONFIRM")
                self.assertIn("вручную в Playerok", reply.text)
            generate.assert_not_called()
        self.assertEqual((self.n_licenses(), self.files()), (0, []))
        self.assertIsNone(self.repo.get_delivery("d1"))
        DeliveryClient.send_errors = [ClientRateLimited()]
        await self.ev(mk("d1"))
        before = self.repo.get_delivery("d1")
        DeliveryClient.deals["d1"]["quantity"] = {}
        for confirmed in (False, True):
            result = await self.delivery.manual(self.ctx, self.client, "d1", confirm_unknown=confirmed)
            self.assertEqual(result, "quantity_manual_review")
            self.assertEqual(self.repo.get_delivery("d1"), before)
        self.now += timedelta(minutes=2)
        await self.delivery.retry_due(self.ctx, self.client)
        parked = self.repo.get_delivery("d1")
        self.assertEqual(parked["status"], "unknown")
        # Even a later incomplete response cannot clear the persisted review reason.
        DeliveryClient.deals["d1"] = mk("d1")
        for confirmed in (False, True):
            result = await self.delivery.manual(self.ctx, self.client, "d1", confirm_unknown=confirmed)
            self.assertEqual(result, "quantity_manual_review")
            self.assertEqual(self.repo.get_delivery("d1"), parked)
        self.assertEqual((self.n_licenses(), DeliveryClient.sent), (1, []))

    async def test_quantity_new_and_pending_license(self):
        deal = mk("d1")
        self.assertEqual(await self.ev(dict(deal, quantity={})), "needs_review")
        self.assertEqual(await self.ev(deal, put=False), "needs_review")
        self.assertEqual(self.n_licenses(), 0)
        DeliveryClient.send_errors = [ClientRateLimited()]
        self.assertEqual(await self.ev(deal), "issued")
        ref = self.repo.get_delivery("d1")["code_ref"]
        DeliveryClient.deals["d1"]["quantity"] = {"quantity": 2}
        self.now += timedelta(minutes=2)
        await self.delivery.retry_due(self.ctx, self.client)
        row = self.repo.get_delivery("d1")
        self.assertEqual((row["status"], row["code_ref"]), ("unknown", ref))
        self.assertEqual(DeliveryClient.sent, [])
        self.assertEqual(self.n_licenses(), 1)

    async def test_success_code_works_and_secret_cleared(self):
        self.assertEqual(await self.ev(mk("d1")), "issued")
        self.assertEqual(len(DeliveryClient.sent), 1)
        self.assertEqual(DeliveryClient.sent[0][0], "chat-1")
        row = self.repo.get_delivery("d1")
        self.assertEqual((row["status"], row["code_ref"]), ("sent", None))
        self.assertEqual(self.files(), [])                                  # открытый код удалён после доставки
        sub = self.lic.activate(A, self.sent_codes()[0])                     # покупатель активирует полученный код
        self.assertEqual(sub.plan, Plan.PRO)
        self.assertTrue(all(self.sent_codes()[0] not in t for _, t in self.told))   # в уведомлениях владельцу кода нет

    async def test_duplicate_and_concurrent_events_issue_once(self):
        results = await asyncio.gather(*[self.ev(mk("d1")) for _ in range(6)])
        self.assertEqual(len(DeliveryClient.sent), 1)
        self.assertEqual(self.n_licenses(), 1)
        self.assertEqual(results.count("issued"), 1)
        self.assertEqual(await self.ev(mk("d1")), "duplicate")
        self.assertEqual(len(DeliveryClient.sent), 1)

    async def test_not_paid_cancelled_and_event_vs_fresh_mismatch(self):
        for i, st in enumerate(("PENDING", "ROLLED_BACK", "FAILED", "CONFIRMED")):
            self.assertIn(await self.ev(mk(f"x{i}", st)), ("skipped",))
        DeliveryClient.deals["fresh"] = mk("fresh", "PENDING")             # событие говорит PAID, актуальный статус — нет
        self.assertEqual(await self.ev(mk("fresh", "PAID"), put=False), "not_paid")
        DeliveryClient.deals["r"] = mk("r", "ROLLED_BACK")
        self.assertEqual(await self.ev(mk("r", "PAID"), put=False), "not_paid")
        self.assertEqual((DeliveryClient.sent, self.n_licenses()), ([], 0))

    async def test_foreign_item_disabled_direction_and_non_owner(self):
        self.assertEqual(await self.ev(mk("a", item=BAD_ITEM)), "not_subscription_item")
        self.assertEqual(await self.ev(mk("b", direction="IN")), "skipped")
        DeliveryClient.deals["c"] = mk("c", item=BAD_ITEM)
        self.assertEqual(await self.ev(mk("c", item=ITEM), put=False), "item_mismatch")
        self.ctx.scope.update_settings({"delivery_enabled": False})
        self.assertEqual(await self.ev(mk("d")), "disabled")
        other = self.perms.authorize_basic(A)
        self.assertEqual(await self.delivery.handle(other, self.client, mk("e")), "not_owner")
        self.assertEqual((DeliveryClient.sent, self.n_licenses()), ([], 0))

    async def test_send_failure_keeps_code_and_retries_same_code(self):
        DeliveryClient.send_errors = [ClientRateLimited()]
        self.assertEqual(await self.ev(mk("d1")), "issued")
        row = self.repo.get_delivery("d1")
        self.assertEqual((row["status"], row["attempts"]), ("failed", 1))
        self.assertIsNotNone(row["code_ref"])                                # код не потерян
        self.assertTrue(any("пока не отправлен" in t for _, t in self.told))
        self.assertEqual(await self.delivery.retry_due(self.ctx, self.client), 0)   # рано: ещё не пришло время
        self.now += timedelta(minutes=2)
        self.assertEqual(await self.delivery.retry_due(self.ctx, self.client), 1)
        self.assertEqual(self.repo.get_delivery("d1")["status"], "sent")
        self.assertEqual(self.n_licenses(), 1)                              # новая лицензия не создавалась
        self.assertTrue(self.lic.activate(A, self.sent_codes()[0]))

    async def test_unknown_outcome_never_issues_new_code(self):
        DeliveryClient.send_errors = [ClientTransientError()]
        await self.ev(mk("d1"))
        self.assertEqual(self.repo.get_delivery("d1")["status"], "unknown")
        self.now += timedelta(minutes=2)
        await self.ev(mk("d1"))                                              # повтор события тоже не создаёт новый код
        await self.delivery.retry_due(self.ctx, self.client)
        self.assertEqual(self.n_licenses(), 1)
        self.assertEqual(len(DeliveryClient.sent), 0)  # таймаут: результат неизвестен, mock не подтвердил доставку
        self.assertEqual(await self.delivery.manual(self.ctx, self.client, "d1"), "needs_review")
        self.assertEqual(len(DeliveryClient.sent), 0)
        self.assertEqual(await self.delivery.manual(self.ctx, self.client, "d1", confirm_unknown=True), "sent")
        self.assertEqual(len(DeliveryClient.sent), 1)
        self.assertEqual(self.n_licenses(), 1)

    async def test_attempts_exhausted_then_manual_resend(self):
        DeliveryClient.send_errors = [ClientAuthError()] * 10
        await self.ev(mk("d1"))
        for _ in range(MAX_ATTEMPTS):
            self.now += timedelta(days=1)
            await self.delivery.retry_due(self.ctx, self.client)
        self.assertEqual(self.repo.get_delivery("d1")["status"], "abandoned")
        self.assertTrue(any("не доставлен" in t and "/deliver d1" in t for _, t in self.told))
        DeliveryClient.send_errors = []
        self.assertEqual(await self.delivery.manual(self.ctx, self.client, "d1"), "sent")
        self.assertEqual(self.n_licenses(), 1)
        self.assertEqual(await self.delivery.manual(self.ctx, self.client, "d1"), "already_sent")

    async def test_check_failure_issues_nothing_and_manual_works(self):
        DeliveryClient.deals["d1"] = mk("d1")
        DeliveryClient.get_error = ClientTransientError()
        self.assertEqual(await self.delivery.handle(self.ctx, self.client, mk("d1")), "check_failed")
        self.assertEqual((DeliveryClient.sent, self.n_licenses()), ([], 0))
        self.assertTrue(any("/deliver d1" in t for _, t in self.told))
        DeliveryClient.get_error = None
        self.assertEqual(await self.delivery.manual(self.ctx, self.client, "d1"), "issued")

    async def test_missing_chat_and_store_failure(self):
        self.assertEqual(await self.ev(mk("n", chat="")), "no_chat")
        real_put = self.secrets.put
        self.secrets.put = lambda *a: (_ for _ in ()).throw(OSError("диск"))
        self.assertEqual(await self.ev(mk("s")), "store_failed")
        self.secrets.put = real_put
        self.assertEqual((self.repo.get_delivery("s"), self.n_licenses(), DeliveryClient.sent), (None, 0, []))
        self.assertTrue(any("НЕ выдан" in t for _, t in self.told))

    async def test_two_subscriptions_in_a_row_queue(self):
        await self.ev(mk("d1"))
        await self.ev(mk("d2"))
        c1, c2 = self.sent_codes()
        self.assertNotEqual(c1, c2)
        s1, s2 = self.lic.activate(A, c1), self.lic.activate(A, c2)
        self.assertEqual(s2.starts_at, s1.expires_at)                        # второй период начинается после первого

    async def test_interrupted_sending_recovered_as_unknown(self):
        await self.ev(mk("d1"))
        DeliveryClient.send_errors = [ClientTransientError()]
        row = self.repo.get_delivery("d1")
        self.repo.finish_delivery(row["id"], "failed", "x", None)           # подготовить повтор
        claimed = self.repo.claim_delivery_for_send(row["id"], MAX_ATTEMPTS)  # «упали» после claim
        self.assertEqual(claimed["status"], "sending")
        self.now += timedelta(minutes=10)
        self.assertEqual(self.repo.recover_stale_sending("2099-01-01T00:00:00Z"), 1)
        self.assertEqual(self.repo.get_delivery("d1")["status"], "unknown")

    async def test_owner_listener_triggers_delivery_but_user_listener_does_not(self):
        self.give(A, Plan.ULTRA)
        factory = DFactory()
        mgr = ConnectionManager(self.repo, self.secrets, factory, self.config)
        auto_confirm = AutoConfirm()
        lm = ListenerManager(self.repo, mgr, self.perms, delivery=self.delivery, auto_confirm=auto_confirm)
        DeliveryClient.deals["w1"] = mk("w1")
        factory.runs["tokO"], factory.runs["tokA"] = [[mk("w1")]], [[mk("w1")]]
        cid_o = await mgr.add_connection_async(self.ctx, "tokO")
        self.ctx.scope.set_connection_status(cid_o, "active", "acc-tokO")
        await auto_confirm.set_enabled(self.perms.authorize(OWNER, Feature.AUTO_CONFIRM).for_connection(cid_o), True)
        ctx_a = self.perms.authorize_basic(A)
        cid_a = await mgr.add_connection_async(ctx_a, "tokA")
        await lm.start(ctx_a, cid_a)
        await asyncio.sleep(0.2)
        self.assertEqual(DeliveryClient.sent, [])                            # у обычного пользователя выдачи нет
        await lm.start(self.ctx, cid_o)
        self.assertTrue(await until(lambda: len(DeliveryClient.sent) == 1))
        self.assertTrue(await until(lambda: self.repo.get_delivery("w1")["status"] == "sent"))
        await asyncio.sleep(0.05)
        self.assertEqual(factory.clients["tokO"].deals["w1"]["status"], "PAID")
        self.assertEqual(self.repo.get_delivery("w1")["status"], "sent")
        await lm.stop_all()


class TestOwnerPanelAndTariffs(ServiceBase):
    def test_tariffs_follow_spec(self):
        self.assertEqual(FEATURE_MIN_PLAN[Feature.AUTOREPLY], Plan.PRO)
        self.assertEqual(FEATURE_MIN_PLAN[Feature.AUTO_DELIVERY], Plan.ULTRA)
        self.give(A, Plan.START)
        self.perms.authorize(A, Feature.ITEMS_LIST)                         # START: подключение и статистика
        with self.assertRaises(AccessDenied):
            self.perms.authorize(A, Feature.AUTOREPLY)

    def test_panel_is_owner_only(self):
        calls = [("owner_help",), ("owner_licenses",), ("owner_revoke", "1"), ("owner_user", str(B)),
                 ("owner_extend", str(B), "30", "PRO"), ("owner_setplan", str(B), "PRO"), ("owner_stats",),
                 ("delivery_add", "x", "PRO"), ("delivery_del", "x"), ("delivery_list",), ("delivery_toggle", True)]
        before = (len(self.repo.list_licenses()), self.repo.current_subscription(self.repo.find_user_by_telegram_id(B).id))
        for name, *args in calls:
            self.assertIn("только владельцу", getattr(self.svc, name)(A, *args).text, name)
        self.assertEqual((len(self.repo.list_licenses()), self.repo.current_subscription(self.repo.find_user_by_telegram_id(B).id)), before)

    def test_extend_adds_to_active_or_starts_new(self):
        self.give(A, Plan.PRO, 30)
        r = self.svc.owner_extend(OWNER, str(A), "30")
        self.assertIn("PRO: +30", r.text)
        subs = self.repo.list_subscriptions(self.repo.find_user_by_telegram_id(A).id)
        self.assertEqual(subs[1].starts_at, subs[0].expires_at)             # +30 к текущему сроку
        self.assertIn("укажите тариф", self.svc.owner_extend(OWNER, str(B), "30").text)
        self.assertIn("ULTRA: +10", self.svc.owner_extend(OWNER, str(B), "10", "ultra").text)
        self.assertEqual(self.repo.current_subscription(self.repo.find_user_by_telegram_id(B).id).plan, Plan.ULTRA)
        for bad in (("abc", "30"), (str(A), "0"), ("999999", "30"), (str(A), "x")):
            self.assertNotIn("✅", self.svc.owner_extend(OWNER, *bad).text)

    def test_setplan_keeps_plan_and_feature_flags_in_sync(self):
        self.give(A, Plan.START, 30)
        uid = self.repo.find_user_by_telegram_id(A).id

        upgraded = self.svc.owner_setplan(OWNER, str(A), "pro")
        self.assertIn("синхронизированы", upgraded.text)
        sub = self.repo.current_subscription(uid)
        self.assertEqual(sub.plan, Plan.PRO)
        self.assertEqual(set(sub.enabled_features), set(DEFAULT_FEATURES_BY_PLAN[Plan.PRO]))
        self.perms.authorize(A, Feature.AUTOREPLY)
        self.perms.authorize(A, Feature.PROFIT)

        self.assertIn("START", self.svc.owner_setplan(OWNER, str(A), "START").text)
        sub = self.repo.current_subscription(uid)
        self.assertEqual(sub.plan, Plan.START)
        self.assertEqual(set(sub.enabled_features), set(DEFAULT_FEATURES_BY_PLAN[Plan.START]))
        with self.assertRaises(AccessDenied):
            self.perms.authorize(A, Feature.AUTOREPLY)
        with self.assertRaises(AccessDenied):
            self.perms.authorize(A, Feature.PROFIT)

    def test_owner_can_inspect_and_toggle_plan_features_safely(self):
        self.give(A, Plan.PRO)
        shown = self.svc.owner_features(OWNER, str(A)).text
        self.assertIn("Автоответы (autoreply)", shown)
        self.assertIn("Экспорт Excel (excel_export)", shown)
        self.assertNotIn("Автовыдача покупателей", shown)

        self.assertIn("выключена", self.svc.owner_feature(OWNER, str(A), "autoreply", "off").text)
        with self.assertRaises(AccessDenied):
            self.perms.authorize(A, Feature.AUTOREPLY)
        self.assertIn("включена", self.svc.owner_feature(OWNER, str(A), "autoreply", "on").text)
        self.perms.authorize(A, Feature.AUTOREPLY)

        before = self.repo.current_subscription(self.repo.find_user_by_telegram_id(A).id)
        self.assertIn("доступна с тарифа ULTRA",
                      self.svc.owner_feature(OWNER, str(A), "auto_delivery", "on").text)
        self.assertFalse(self.repo.set_subscription_features(before.user_id, ("auto_delivery",)))
        after = self.repo.current_subscription(self.repo.find_user_by_telegram_id(A).id)
        self.assertEqual(before.enabled_features, after.enabled_features)
        self.assertIn("только владельцу", self.svc.owner_feature(A, str(A), "autoreply", "off").text)
        self.assertIn("Неизвестная функция", self.svc.owner_feature(OWNER, str(A), "unknown", "on").text)

    def test_setplan_revoke_user_and_licenses_list(self):
        self.give(A, Plan.START, 30)
        self.assertIn("✅", self.svc.owner_setplan(OWNER, str(A), "pro").text)
        self.assertEqual(self.repo.current_subscription(self.repo.find_user_by_telegram_id(A).id).plan, Plan.PRO)
        self.assertIn("нет действующей", self.svc.owner_setplan(OWNER, str(B), "PRO").text)
        self.assertIn("PRO до", self.svc.owner_user(OWNER, str(A)).text)
        self.assertIn("не найден", self.svc.owner_user(OWNER, "999999").text)
        text = self.svc.owner_licenses(OWNER).text
        self.assertIn(f", активировал {A}", text)
        lic_id = self.repo.list_licenses()[0].id
        self.assertIn("отозван", self.svc.owner_revoke(OWNER, str(lic_id)).text)
        self.assertIsNone(self.repo.current_subscription(self.repo.find_user_by_telegram_id(A).id))
        self.assertIn("revoked 1", self.svc.owner_stats(OWNER).text)

    def test_delivery_config_commands(self):
        self.assertIn("Сначала добавьте", self.svc.delivery_toggle(OWNER, True).text)
        self.assertIn("✅", self.svc.delivery_add(OWNER, "item-1", "pro", "30").text)
        self.assertIn("Формат", self.svc.delivery_add(OWNER, "item-2", "GOLD").text)
        self.assertIn("Формат", self.svc.delivery_add(OWNER, "item-2", "PRO", "0").text)
        self.assertIn("✅", self.svc.delivery_toggle(OWNER, True).text)
        text = self.svc.delivery_list(OWNER).text
        self.assertIn("ВКЛЮЧЕНА", text)
        self.assertIn("item-1 → PRO 30", text)
        self.assertIn("удалён", self.svc.delivery_del(OWNER, "item-1").text)
        self.assertIn("нет в списке", self.svc.delivery_del(OWNER, "item-1").text)


if __name__ == "__main__":
    unittest.main()
