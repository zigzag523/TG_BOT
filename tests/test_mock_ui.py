"""Isolated UI boot contract; all clients and credentials here are synthetic."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit, parse_qs

from bot.handlers.commands import smoke_notice
from bot.service import BotService

from core.connections import ClientValidationError
from core.permissions import AccessDenied
from database.models import Plan
from playerok.mock import MockPlayerokService
from playerok.mock_ui import IsolatedMockFactory, IsolatedMockManager, reusable_test_settings, validate_smoke_launch
from tests.base import A, B, OWNER
from tests.test_bot_service import ServiceBase
from tools.run_mock_ui import prepare_env


class MockUiLaunchTests(unittest.TestCase):
    def test_fresh_isolation_and_inherited_secret_removal(self):
        with TemporaryDirectory() as home:
            root = Path(home) / "tg-bot-ui-smoke-test"
            root.mkdir(mode=0o700)
            env = prepare_env(root, {"TG_BOT_TOKEN":"real","OWNER_TELEGRAM_ID":"100",
                                     "PA_DB_PATH":"prod","PLAYEROK_API_KEY":"real","LICENSE_PEPPER":"real",
                                     "PA_SECRET_ENCRYPTION_KEY":"real","PATH":"/bin"}, 8091)
            self.assertEqual(env["PATH"], "/bin")
            self.assertFalse(set(env) & {"TG_BOT_TOKEN","OWNER_TELEGRAM_ID","PLAYEROK_API_KEY","LICENSE_PEPPER",
                                         "PA_SECRET_ENCRYPTION_KEY"})
            self.assertEqual(validate_smoke_launch(env, root/"smoke.env", home=Path(home)), root)
            for modified in ({**env,"PA_DB_PATH":"/tmp/production.db"},
                             {**env,"PA_MOCK_MODE":"false"},
                             {**env,"TG_BOT_TOKEN":"inherited"},
                             {**env,"PA_MINI_APP_URL":"https://production.example"}):
                with self.assertRaises(ValueError):
                    validate_smoke_launch(modified, root/"smoke.env", home=Path(home))
            (root/"smoke.sqlite3").touch()
            with self.assertRaises(ValueError):
                validate_smoke_launch(env, root/"smoke.env", home=Path(home))


    @staticmethod
    def prior_settings(home):
        old = home / "tg-bot-ui-smoke-old"
        old.mkdir(mode=0o700)
        prepare_env(old, {}, 8091)
        token = "1234:" + "T" * 24  # synthetic, not a Telegram credential
        old_env = old / "smoke.env"
        old_env.write_text(
            f"TG_BOT_TOKEN={token}\nOWNER_TELEGRAM_ID=1234\n"
            "LICENSE_PEPPER=old-fixture\nPA_SECRET_ENCRYPTION_KEY=old-fixture\n"
            "PA_DB_PATH=/tmp/old.db\nPA_MINI_APP_URL=https://old.invalid\n", encoding="utf-8")
        old_env.chmod(0o600)
        (old / "smoke.sqlite3").write_bytes(b"old-state")
        return old, token

    def test_reuse_only_old_test_identity_into_new_database(self):
        with TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            old, token = self.prior_settings(home)
            original = (old / "smoke.env").read_bytes()
            root = home / "tg-bot-ui-smoke-new"
            root.mkdir(mode=0o700)
            env = prepare_env(root, {"TG_BOT_TOKEN": "inherited", "PA_DB_PATH": "production"},
                              8092, reuse=old, home=home)
            seed = root / "smoke.env"
            from bootstrap_env import ensure_env, parse_env
            self.assertEqual(parse_env(seed.read_text()), {"TG_BOT_TOKEN": token, "OWNER_TELEGRAM_ID": "1234"})
            self.assertFalse(set(env) & {"TG_BOT_TOKEN", "LICENSE_PEPPER", "OWNER_TELEGRAM_ID"})
            self.assertEqual(validate_smoke_launch(env, seed, home=home), root)
            self.assertFalse((root / "smoke.sqlite3").exists())
            self.assertEqual((old / "smoke.env").read_bytes(), original)
            self.assertEqual((old / "smoke.sqlite3").read_bytes(), b"old-state")
            added = ensure_env(seed, environ=env, interactive=False)
            self.assertEqual(set(added), {"LICENSE_PEPPER", "PA_SECRET_ENCRYPTION_KEY"})
            self.assertNotIn("old-fixture", seed.read_text())
            with self.assertRaises(ValueError):
                validate_smoke_launch(env, seed, home=home)

    def test_reuse_rejects_extra_seed_fields_and_old_paths(self):
        with TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            old, _ = self.prior_settings(home)
            root = home / "tg-bot-ui-smoke-new"
            root.mkdir(mode=0o700)
            env = prepare_env(root, {}, 8091, reuse=old, home=home)
            seed = root / "smoke.env"
            with self.assertRaises(ValueError):
                validate_smoke_launch({**env, "PA_DB_PATH": str(old/"smoke.sqlite3")}, seed, home=home)
            with self.assertRaises(ValueError):
                validate_smoke_launch({**env, "PA_ISOLATED_MOCK_UI_REUSE_SETTINGS": "false"}, seed, home=home)
            with seed.open("a") as stream:
                stream.write("PA_SECRET_STORE_PATH=/tmp/prod\n")
            with self.assertRaises(ValueError):
                validate_smoke_launch(env, seed, home=home)

    def test_reuse_rejects_untrusted_paths_and_permissions(self):
        with TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            old, _ = self.prior_settings(home)
            alias = home / "tg-bot-ui-smoke-alias"
            alias.symlink_to(old, target_is_directory=True)
            with self.assertRaises(ValueError):
                reusable_test_settings(alias, home=home)
            old_env = old / "smoke.env"
            old_env.chmod(0o644)
            with self.assertRaises(ValueError):
                reusable_test_settings(old, home=home)
            old_env.chmod(0o600)
            other = home / "not-a-test.env"
            os.link(old_env, other)
            with self.assertRaises(ValueError):
                reusable_test_settings(old, home=home)
            old_env.unlink()
            old_env.symlink_to(other)
            with self.assertRaises(ValueError):
                reusable_test_settings(old, home=home)


class MockUiManagerTests(ServiceBase, unittest.IsolatedAsyncioTestCase):
    async def test_seed_only_owner_and_reject_real_credentials(self):
        mock = MockPlayerokService(self.db, True, self.repo.now_iso)
        ctx = self.perms.authorize_basic(OWNER)
        manager = IsolatedMockManager(self.repo, self.secrets, mock, self.config, ctx.user_id)
        cid = await manager.seed(ctx)
        self.assertEqual(self.repo.active_connection_id(ctx.user_id), cid)
        client = await manager.connect(ctx.for_connection(cid), cid)
        self.assertEqual(await client.whoami(), f"mock-account-{ctx.user_id}")
        self.assertTrue(await client.list_items())
        scoped = ctx.for_connection(cid)
        result = scoped.scope.buyer_cohort_snapshot(f"mock-account-{ctx.user_id}", self.now)
        self.assertEqual(result["sample_buyers"], 6)
        self.assertEqual(result["monetary"]["known_credit_rows"], 12)
        with self.assertRaises(ClientValidationError):
            await manager.verify_and_save(ctx, "plk_synthetic_not_a_real_key", None)
        with self.assertRaises(ClientValidationError):
            await manager.add_connection_async(ctx, "plk_synthetic_not_a_real_key")
        with self.assertRaises(ClientValidationError):
            await manager.test_factory.create("plk_synthetic_not_a_real_key")
        self.give(B, Plan.ULTRA)
        other = self.perms.authorize_basic(B)
        with self.assertRaises(AccessDenied):
            await manager.seed(other)
        with self.assertRaises(AccessDenied):
            await manager.connect(other, cid)
        self.assertEqual(other.scope.list_connections(), [])
        with self.assertRaises(ValueError):
            await manager.seed(ctx)
        await manager.shutdown()

    async def test_explicit_notice_only_test_owner_and_read_only_link(self):
        config = replace(self.config, mock_mode=True, mini_app_url="https://test.example",
                         mini_app_notification_links=True)
        mock = MockPlayerokService(self.db, True, self.repo.now_iso)
        ctx = self.perms.authorize_basic(OWNER)
        manager = IsolatedMockManager(self.repo, self.secrets, mock, config, ctx.user_id)
        await manager.seed(ctx)
        service = BotService(self.repo, self.perms, self.users, self.lic, manager, config, mock=mock)
        message = SimpleNamespace(from_user=SimpleNamespace(id=OWNER), answer=AsyncMock())
        await smoke_notice(message, service)
        button = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertIsNone(button.callback_data)
        ref = parse_qs(urlsplit(button.web_app.url).query)["tg_ref"][0]
        data = await service.miniapp_notification_target(OWNER, ref)
        self.assertEqual(data["deal_id"], "smoke-local-0-1")
        denied = SimpleNamespace(from_user=SimpleNamespace(id=B), answer=AsyncMock())
        await smoke_notice(denied, service)
        self.assertNotIn("reply_markup", denied.answer.await_args.kwargs)
        message.answer.reset_mock()
        await smoke_notice(message, self.svc)
        self.assertNotIn("reply_markup", message.answer.await_args.kwargs)
        await manager.shutdown()
