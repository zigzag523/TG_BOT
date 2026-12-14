import asyncio
import unittest
from pathlib import Path

from cryptography.fernet import Fernet

from bot.service import BAD_CODE, GENERIC_ERROR, BotService
from config import Config
from core.connections import ConnectionManager
from core.permissions import PermissionService
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan

from tests.base import A, B, OWNER, Base
from tests.test_connections import FakeFactory


class ServiceBase(Base):
    def setUp(self):
        super().setUp()
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "sec", Fernet.generate_key().decode())
        self.mgr = ConnectionManager(self.repo, self.secrets, FakeFactory(), self.config)
        self.svc = self.make(self.config)

    def make(self, cfg):
        perms = PermissionService(self.repo, cfg)
        return BotService(self.repo, perms, self.users, self.lic, self.mgr, cfg)

    def labels(self, reply):
        return [b[1] for b in reply.menu]


class TestStartAndMenu(ServiceBase):
    def test_new_user_registered_without_rights(self):
        r = self.svc.start(5555)
        self.assertIn("/activate", r.text)
        self.assertEqual(self.labels(r), ["activate", "help"])
        self.svc.start(5555)
        self.assertEqual(self.repo.find_user_by_telegram_id(5555).telegram_id, 5555)
        self.assertEqual(len([1 for _ in [self.repo.find_user_by_telegram_id(5555)]]), 1)

    def test_blocked_user_gets_no_menu(self):
        self.users.set_blocked(OWNER, self.repo.find_user_by_telegram_id(A).id, True)
        r = self.svc.start(A)
        self.assertEqual(r.menu, ())
        self.assertIn("заблокирован", r.text)

    def test_menu_depends_on_plan(self):
        self.give(A, Plan.START)
        self.give(B, Plan.PRO)
        ma, mb = self.labels(self.svc.start(A)), self.labels(self.svc.start(B))
        self.assertIn("stats", ma)
        self.assertNotIn("profit", ma)
        self.assertIn("profit", mb)
        self.assertNotIn("automation", mb)

    def test_edit_items_menu_is_pro_only(self):
        self.give(A, Plan.START)
        self.give(B, Plan.PRO)
        self.assertNotIn("edit_items", self.labels(self.svc.start(A)))
        self.assertIn("edit_items", self.labels(self.svc.start(B)))
        self.assertIn("/edit_item", self.svc.section(B, "edit_items").text)
        self.assertIn("🚫", self.svc.section(A, "edit_items").text)

    def test_bulk_manage_menu_is_ultra_only(self):
        self.give(A, Plan.PRO)
        self.give(B, Plan.ULTRA)
        self.assertNotIn("bulk_manage", self.labels(self.svc.start(A)))
        self.assertIn("bulk_manage", self.labels(self.svc.start(B)))
        self.assertIn("/bulk_edit", self.svc.section(B, "bulk_manage").text)
        self.assertIn("🚫", self.svc.section(A, "bulk_manage").text)

    def test_owner_menu(self):
        self.assertIn("owner_generate", self.labels(self.svc.start(OWNER)))

    def test_kill_switch_hides_feature(self):
        cfg = Config(db_path=self.db.path, owner_telegram_id=OWNER, license_pepper="p" * 32,
                     disabled_features=frozenset({"profit"}))
        self.give(B, Plan.PRO)
        self.assertNotIn("profit", self.labels(self.make(cfg).start(B)))


class TestOwnerButtonFlows(ServiceBase):
    def test_owner_create_codes_from_button_dialog(self):
        async def scenario():
            start = await self.svc.owner_dialog_start(OWNER, "generate")
            self.assertIn("Создание кодов", start.text)
            result = await self.svc.dialog_input(OWNER, "PRO 30 2")
            self.assertTrue(result.text.startswith("🎫"))
            self.assertEqual(len(self.repo.list_licenses("new")), 2)
            self.assertFalse(self.svc.dialog_active(OWNER))

        asyncio.run(scenario())

    def test_owner_user_button_exposes_guarded_actions(self):
        self.give(A, Plan.START)
        async def scenario():
            await self.svc.owner_dialog_start(OWNER, "user")
            result = await self.svc.dialog_input(OWNER, str(A))
            self.assertIn(f"👤 {A}", result.text)
            keys = [key for _label, key in result.menu]
            self.assertTrue(any(key.startswith("m:admin:block:") for key in keys))
            self.assertTrue(any(key.startswith("m:admin:extend:") for key in keys))
            changed = await asyncio.to_thread(self.svc.set_blocked, OWNER, str(A), True)
            refreshed = self.svc.owner_user(OWNER, str(A))
            self.assertIn("заблокирован", changed.text)
            self.assertTrue(any(key.startswith("m:admin:unblock:") for _label, key in refreshed.menu))

        asyncio.run(scenario())

    def test_owner_setplan_button_flow(self):
        self.give(A, Plan.START)
        async def scenario():
            await self.svc.owner_dialog_start(OWNER, "setplan", str(A))
            result = await self.svc.dialog_input(OWNER, "PRO")
            self.assertIn("изменён на PRO", result.text)
            self.assertIn("PRO", self.svc.status(A).text)

        asyncio.run(scenario())

    def test_non_owner_cannot_start_owner_dialog(self):
        reply = asyncio.run(self.svc.owner_dialog_start(A, "generate"))
        self.assertIn("только владельцу", reply.text)
        self.assertFalse(self.svc.dialog_active(A))


class TestActivation(ServiceBase):
    def test_success_and_source_deletion(self):
        code = self.lic.generate(OWNER, Plan.PRO)[0]
        r = self.svc.activate(A, code)
        self.assertIn("✅", r.text)
        self.assertIn("PRO", r.text)
        self.assertTrue(r.delete_source)
        self.assertIn("PRO", self.svc.status(A).text)

    def test_activation_prompt_is_not_reopened_for_active_subscription(self):
        code = self.lic.generate(OWNER, Plan.PRO)[0]
        activated = self.svc.activate(A, code)
        self.assertIn("Подписка активирована", activated.text)
        prompt = self.svc.license_activation_start(A)
        self.assertIn("уже активна", prompt.text)
        self.assertIn("/status", prompt.text)
        self.assertFalse(self.svc.dialog_active(A))

    def test_no_code_enumeration(self):
        code = self.lic.generate(OWNER, Plan.PRO)[0]
        revoked = self.lic.generate(OWNER, Plan.PRO)[0]
        self.lic.revoke(OWNER, self.repo.list_licenses("new")[1].id)
        self.svc.activate(A, code)
        used = self.svc.activate(B, code)
        wrong = self.svc.activate(B, "PA-AAAA-BBBB-CCCC-DDDD")
        rev = self.svc.activate(B, revoked)
        self.assertEqual({used.text, wrong.text, rev.text}, {BAD_CODE})
        self.assertTrue(all(r.delete_source for r in (used, wrong, rev)))

    def test_key_prompt_flow_and_owner_funnel(self):
        async def scenario():
            prompt = self.svc.license_activation_start(A)
            self.assertIn("следующим сообщением", prompt.text)
            self.assertTrue(self.svc.dialog_active(A))
            wrong = await self.svc.dialog_input(A, "PA-AAAA-BBBB-CCCC-DDDD")
            self.assertEqual(wrong.text.splitlines()[0], BAD_CODE)
            self.assertTrue(self.svc.dialog_active(A))
            code = self.lic.generate(OWNER, Plan.PRO)[0]
            ok = await self.svc.dialog_input(A, code)
            self.assertIn("✅ Подписка активирована", ok.text)
            self.assertFalse(self.svc.dialog_active(A))

            self.svc.activate(B, "PA-AAAA-BBBB-CCCC-DDDD")
            report = self.svc.owner_activation_funnel(OWNER).text
            self.assertIn("Новых пользователей: 2", report)
            self.assertIn("Открывали экран ввода ключа: 1", report)
            self.assertIn("Пробовали ввести ключ: 2", report)
            self.assertIn("Успешно активировали: 1", report)
            self.assertIn(f"TG {A}", report)
            self.assertNotIn(code, report)
            self.assertIn("🚫", self.svc.owner_activation_funnel(A).text)
        asyncio.run(scenario())

    def test_lockout_message(self):
        for _ in range(self.config.activation_max_failures):
            self.svc.activate(A, "PA-AAAA-BBBB-CCCC-DDDD")
        self.assertIn("Слишком много", self.svc.activate(A, "PA-AAAA-BBBB-CCCC-DDDD").text)

    def test_internal_error_text_never_leaks(self):
        def boom(*a, **k):
            raise RuntimeError("secret path /etc/passwd SELECT * FROM x")
        self.lic.activate_with_bonus = boom  # type: ignore[method-assign]
        r = self.svc.activate(A, "PA-AAAA-BBBB-CCCC-DDDD")
        self.assertEqual(r.text, GENERIC_ERROR)
        self.assertNotIn("passwd", r.text)

    def test_blocked_cannot_activate(self):
        code = self.lic.generate(OWNER, Plan.START)[0]
        self.users.set_blocked(OWNER, self.repo.find_user_by_telegram_id(A).id, True)
        self.assertIn("заблокирован", self.svc.activate(A, code).text)


class TestSectionsAndOwner(ServiceBase):
    def test_section_checked_on_server(self):
        self.give(A, Plan.START)
        self.give(B, Plan.PRO)
        self.assertIn("Статистика", self.svc.section(A, "stats").text)
        self.assertIn("🚫", self.svc.section(A, "profit").text)          # кнопку можно «нажать» вручную — доступа нет
        self.assertIn("Финансовый отчёт", self.svc.section(B, "profit").text)
        self.assertIn("🚫", self.svc.section(5555, "stats").text)        # без подписки
        self.assertEqual(self.svc.section(A, "nonexistent").text, GENERIC_ERROR)

    def test_expired_subscription_loses_sections(self):
        from datetime import timedelta
        self.give(A, Plan.PRO, 30)
        self.assertIn("Финансовый отчёт", self.svc.section(A, "profit").text)
        self.now += timedelta(days=31)
        self.assertIn("🚫", self.svc.section(A, "profit").text)

    def test_generate_owner_only(self):
        before = len(self.repo.list_licenses())
        self.assertIn("только владельцу", self.svc.generate(A, "PRO", "30", "3").text)
        self.assertEqual(len(self.repo.list_licenses()), before)
        r = self.svc.generate(OWNER, "pro", "30", "2")
        codes = [l for l in r.text.splitlines() if l.startswith("PA-")]
        self.assertEqual(len(codes), 2)
        self.assertIn("✅", self.svc.activate(A, codes[0]).text)

    def test_generate_bad_arguments(self):
        for args in (("GOLD", "30", "1"), ("PRO", "x", "1"), ("PRO", "30", "y")):
            self.assertIn("Формат", self.svc.generate(OWNER, *args).text)
        for args in (("PRO", "0", "1"), ("PRO", "30", "0"), ("PRO", "30", "101"), ("PRO", "99999", "1")):
            self.assertIn("Недопустимый", self.svc.generate(OWNER, *args).text)

    def test_block_unblock(self):
        self.give(A, Plan.PRO)
        self.assertIn("только владельцу", self.svc.set_blocked(B, str(A), True).text)
        self.assertIn("🚫 Пользователь заблокирован", self.svc.set_blocked(OWNER, str(A), True).text)
        self.assertIn("🚫", self.svc.section(A, "stats").text)
        self.assertIn("✅", self.svc.set_blocked(OWNER, str(A), False).text)
        self.assertIn("Статистика", self.svc.section(A, "stats").text)
        self.assertIn("не найден", self.svc.set_blocked(OWNER, "999999", True).text)
        self.assertIn("Формат", self.svc.set_blocked(OWNER, "abc", True).text)
        self.assertIn("🚫", self.svc.set_blocked(OWNER, str(OWNER), True).text)   # владельца заблокировать нельзя
        self.assertNotIn("заблокирован.", self.svc.start(OWNER).text)

    def test_profile_shows_only_own_data(self):
        self.give(A, Plan.PRO)
        text = self.svc.profile(A).text
        self.assertIn(str(A), text)
        self.assertNotIn(str(B), text)


class TestCallbackDispatch(ServiceBase):
    def test_static_buttons(self):
        self.assertIn("/activate", self.svc.callback(A, "activate").text)
        self.assertIn("/status", self.svc.callback(A, "help").text)

    def test_owner_buttons_owner_only(self):
        self.assertIn("/generate", self.svc.callback(OWNER, "owner_generate").text)
        self.assertIn("только владельцу", self.svc.callback(A, "owner_generate").text)
        self.assertIn("только владельцу", self.svc.callback(A, "owner_users").text)

    def test_connections_requires_subscription_and_shows_own_status(self):
        self.assertIn("🚫", self.svc.callback(A, "connections").text)
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.assertIn("не подключён", self.svc.callback(A, "connections").text)
        self.mgr.add_connection(self.perms.authorize_basic(B), "tokB")
        self.assertIn("не подключён", self.svc.callback(A, "connections").text)    # чужое подключение A не видно
        self.assertIn("ожидает", self.svc.callback(B, "connections").text)

    def test_account_menu_callback_data_has_required_empty_arg(self):
        self.give(A, Plan.PRO)
        connection_id = self.mgr.add_connection(self.perms.authorize_basic(A), "opaque-secret-ref")

        accounts = self.svc.accounts(A)
        self.assertIn(("➕ Добавить аккаунт", "m:conn:connect:"), accounts.menu)

        confirm = self.svc.account_off_ask(A, str(connection_id))
        self.assertIn(("↩️ Нет", "m:acc:list:"), confirm.menu)

    def test_sections_go_through_server_check(self):
        self.give(A, Plan.START)
        self.assertIn("🚫", self.svc.callback(A, "profit").text)
        self.assertIn("Статистика", self.svc.callback(A, "stats").text)
        self.assertEqual(self.svc.callback(A, "../../etc").text, GENERIC_ERROR)


class TestDisconnectViaService(ServiceBase, unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_flow(self):
        self.give(A, Plan.PRO)
        self.give(B, Plan.PRO)
        self.assertIn("нет подключённого", (await self.svc.disconnect(A)).text)
        ctx_a, ctx_b = self.perms.authorize_basic(A), self.perms.authorize_basic(B)
        await self.mgr.add_connection_async(ctx_a, "tokA")
        cid_b = await self.mgr.add_connection_async(ctx_b, "tokB")
        self.assertIn("✅", (await self.svc.disconnect(A)).text)
        self.assertEqual(ctx_a.scope.list_connections(), [])
        self.assertEqual(ctx_b.scope.get_connection(cid_b).status, "pending")   # подключение B не тронуто
        self.assertIn("нет подключённого", (await self.svc.disconnect(A)).text)


if __name__ == "__main__":
    unittest.main()


class TestNewMenuDialogFlows(ServiceBase):
    def test_bulk_edit_wizard_is_button_driven(self):
        import asyncio
        self.give(B, Plan.ULTRA)

        async def scenario():
            started = await self.svc.dialog_start(B, "bulk")
            self.assertIn("до 50", started.text)
            ids = await self.svc.dialog_input(B, "item-one item-two")
            self.assertIn("Что изменить", ids.text)
            self.assertEqual(len(ids.menu), 4)  # три поля + отмена
            value = await self.svc.dialog_input(B, "price")
            self.assertIn("новое значение", value.text.lower())
            self.assertTrue(self.svc.dialog_active(B))
            self.svc.dialog_cancel(B)
            self.assertFalse(self.svc.dialog_active(B))

        asyncio.run(scenario())

    def test_automation_creation_wizard_is_button_driven(self):
        import asyncio
        self.give(B, Plan.ULTRA)

        async def scenario():
            started = await self.svc.dialog_start(B, "autotask")
            self.assertIn("интервал", started.text.lower())
            limit = await self.svc.dialog_input(B, "60")
            self.assertIn("за один запуск", limit.text)
            self.assertTrue(self.svc.dialog_active(B))
            self.svc.dialog_cancel(B)

        asyncio.run(scenario())

    def test_delivery_name_and_limit_wizards_are_button_driven(self):
        import asyncio
        self.give(B, Plan.ULTRA)

        async def scenario():
            started = await self.svc.dialog_start(B, "cdname")
            self.assertIn("часть названия", started.text)
            payload = await self.svc.dialog_input(B, "Premium")
            self.assertIn("текст или ссылку", payload.text)
            self.svc.dialog_cancel(B)

            started = await self.svc.dialog_start(B, "cdlimit")
            self.assertIn("ID товара", started.text)
            value = await self.svc.dialog_input(B, "*")
            self.assertIn("лимит", value.text.lower())
            self.svc.dialog_cancel(B)

        asyncio.run(scenario())

    def test_stats_can_be_reenabled_from_the_screen(self):
        self.give(A, Plan.START)
        self.svc.set_stats_visible(A, False)
        disabled = self.svc._stats(A, "day")
        self.assertIn("отключены", disabled.text.lower())
        self.assertEqual(disabled.menu[0][1], "m:stats:toggle:")
        enabled = self.svc.stats_toggle(A)
        self.assertNotIn("отключены", enabled.text.lower())
        self.assertTrue(any(value == "m:stats:toggle:" for _label, value in enabled.menu))

    def test_long_delivery_name_rules_keep_short_action_callbacks(self):
        self.give(B, Plan.ULTRA)

        class FakeDelivery:
            def __init__(self):
                self.rows = [{"item_id": "name:" + "Premium " * 10, "enabled": True, "stock_left": None}]
                self.toggled = []
                self.removed = []

            async def list_items(self, _ctx):
                return self.rows

            async def toggle_item(self, _ctx, item_id, enabled):
                self.toggled.append((item_id, enabled))
                self.rows[0]["enabled"] = enabled
                return True

            async def remove_item(self, _ctx, item_id):
                self.removed.append(item_id)
                self.rows.clear()
                return True

        async def scenario():
            fake = FakeDelivery()
            self.svc.customer_delivery = fake
            screen = await self.svc.customer_delivery_list(B)
            toggle = next(value for _label, value in screen.menu if "cd_tg" in value)
            delete = next(value for _label, value in screen.menu if "cd_del" in value)
            self.assertLess(len(toggle.encode()), 64)
            self.assertLess(len(delete.encode()), 64)
            self.assertEqual(toggle.rsplit(":", 1)[-1], "_row_1")
            await self.svc.customer_delivery_flip(B, "_row_1")
            await self.svc.customer_delivery_remove(B, "_row_1")
            self.assertEqual(fake.toggled, [(fake.toggled[0][0], False)])
            self.assertTrue(fake.toggled[0][0].startswith("name:"))
            self.assertEqual(fake.removed, [fake.toggled[0][0]])

        import asyncio
        asyncio.run(scenario())


class TestApiErrorMessages(ServiceBase):
    def test_forbidden_and_rate_limited_are_not_generic(self):
        import asyncio
        from core.connections import ClientForbidden, ClientRateLimited
        forbidden = asyncio.run(self.svc._api_error(A, ClientForbidden("403")))
        limited = asyncio.run(self.svc._api_error(A, ClientRateLimited("429")))
        self.assertIn("403", forbidden.text)
        self.assertIn("429", limited.text)
        self.assertNotEqual(forbidden.text, GENERIC_ERROR)
        self.assertNotEqual(limited.text, GENERIC_ERROR)
