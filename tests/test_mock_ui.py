"""Isolated UI boot contract; all clients and credentials here are synthetic."""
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
from playerok.mock_ui import IsolatedMockFactory, IsolatedMockManager, validate_smoke_launch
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
