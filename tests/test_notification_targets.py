from dataclasses import replace
import json
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.notification_buttons import notification_deal_button
from core.notification_targets import NotificationTarget, NotificationTargets, notification_url, valid_ref
from database.models import Plan
from modules.notifications import EventNotifier
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class NotificationRefTests(unittest.TestCase):
    def test_cap_expiry_and_non_bearer_url(self):
        time = [0]
        targets = NotificationTargets(lambda: time[0], ttl=10, capacity=3, per_user=2)
        first = NotificationTarget(1, A, 17, "seller", "hash", "private-deal")
        token = targets.issue(first)
        self.assertTrue(valid_ref(token))
        self.assertEqual(targets.get(token, A), first)
        self.assertIsNone(targets.get(token, B))
        url = notification_url("https://test.example", token)
        self.assertEqual(parse_qs(urlsplit(url).query), {"tg_ref":[token]})
        self.assertNotIn("private-deal", url)
        self.assertNotIn("seller", url)
        for bad in ("http://test.example", "https://user:pwd@test.example",
                    "https://test.example/path", "https://test.example?foreign=x",
                    "https://test.example:invalid", "https://test.example\n"):
            self.assertIsNone(notification_url(bad, token))
        button = notification_deal_button("Открыть", "https://test.example", token, True)
        self.assertEqual(button.web_app.url, url)
        self.assertIsNone(button.callback_data)
        self.assertIsNone(notification_deal_button("Открыть", "https://test.example", token, False))
        targets.issue(first)
        newest = targets.issue(first)
        self.assertIsNone(targets.get(token, A))
        self.assertEqual(targets.get(newest, A), first)
        time[0] = 10
        self.assertIsNone(targets.get(newest, A))
        self.assertIsNone(NotificationTargets().get(newest, A))


class NotificationTargetServiceTests(ServiceBase, unittest.IsolatedAsyncioTestCase):
    config_overrides = {"mini_app_url":"https://test.example","mini_app_notification_links":True}

    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        self.cid = self.connect_test_account(A, "seller-A")
        self.other = self.connect_test_account(A, "seller-other")
        self.foreign = self.connect_test_account(B, "seller-B")
        self.ctx = self.perms.authorize_basic(A).for_connection(self.cid)
        self.ctx.scope.update_settings({"active_connection_id": self.other})
        self.ctx.scope.record_deal("deal-test", "PAID", "MATCHED", buyer_id="private-buyer")
        other_scope = self.repo.scope(self.ctx.user_id, self.other)
        other_scope.record_deal("deal-test", "CONFIRMED", "WRONG STORE", buyer_id="other-buyer")
        self.svc._api = AsyncMock(side_effect=AssertionError("unexpected network"))

    async def issue(self):
        token = await self.svc.issue_notification_deal_ref(self.ctx, "deal-test")
        self.assertTrue(valid_ref(token))
        return token

    async def test_exact_store_without_selection_or_external_calls(self):
        token = await self.issue()
        result = await self.svc.miniapp_notification_target(A, token)
        self.assertEqual(result["connection_id"], self.cid)
        self.assertEqual(result["item_name"], "MATCHED")
        self.assertEqual(result["status"], "PAID")
        self.assertNotIn("private-buyer", json.dumps(result))
        self.assertEqual(self.repo.active_connection_id(self.ctx.user_id), self.other)
        self.assertEqual(await self.svc.miniapp_notification_target(B, token), {"available": False})
        self.assertEqual(await self.svc.miniapp_notification_target(A, "arbitrary"), {"available": False})
        self.assertIsNone(await self.svc.issue_notification_deal_ref(self.ctx, "unknown"))
        self.svc._api.assert_not_awaited()

    async def test_revocation_account_replacement_and_rotation(self):
        token = await self.issue()
        self.ctx.scope.set_connection_status(self.cid, "active", "replacement")
        self.assertEqual(await self.svc.miniapp_notification_target(A, token), {"available":False})
        self.ctx.scope.set_connection_status(self.cid, "active", "seller-A")
        token = await self.issue()
        old_ref = self.ctx.scope.get_connection(self.cid).credentials_ref
        self.assertTrue(self.ctx.scope.replace_connection_credentials_ref(self.cid, old_ref, "replacement-ref",
                                                                          verified_id="seller-A"))
        self.assertEqual(await self.svc.miniapp_notification_target(A, token), {"available":False})
        token = await self.issue()
        self.repo.set_subscription_features(self.ctx.user_id, [])
        self.assertEqual(await self.svc.miniapp_notification_target(A, token), {"available":False})

    async def test_recheck_after_read_and_disabled_default(self):
        token = await self.issue()
        typ = type(self.ctx.scope)
        original = typ.get_deal_by_playerok_id
        def changed(scope, deal_id):
            result = original(scope, deal_id)
            scope.set_connection_status(self.cid, "disabled")
            return result
        with patch.object(typ, "get_deal_by_playerok_id", changed):
            self.assertEqual(await self.svc.miniapp_notification_target(A, token), {"available":False})
        disabled = self.make(replace(self.config, mini_app_notification_links=False))
        self.assertIsNone(await disabled.issue_notification_deal_ref(self.ctx, "deal-test"))
        self.assertEqual(await disabled.miniapp_notification_target(A, token), {"available":False})

    async def test_only_existing_notification_gets_opaque_open_action(self):
        send, actions = AsyncMock(), AsyncMock()
        notifier = EventNotifier(send, actions, self.svc.issue_notification_deal_ref)
        event = {"id":"deal-test", "status":"PAID", "direction":"OUT","item_name":"MATCHED"}
        self.assertEqual(await notifier.on_deal(self.ctx, event), "sent")
        labels = actions.await_args.args[2]
        open_refs = [ref for _, action, ref in labels if action == "open_deal"]
        self.assertEqual(len(open_refs), 1)
        self.assertTrue(valid_ref(open_refs[0]))
        self.assertNotEqual(open_refs[0], "deal-test")
        self.assertEqual(await notifier.on_deal(self.ctx, event), "duplicate")
        actions.assert_awaited_once()
        send.assert_not_awaited()

    async def test_signed_forwarded_link_and_no_cache(self):
        token = await self.issue()
        cfg = replace(self.config, telegram_bot_token=TOKEN)
        client = TestClient(TestServer(create_app(cfg, self.svc)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        url = f"/api/notification-target?ref={token}"
        response = await client.get(url, headers={"X-Telegram-Init-Data": signed_init_data(A)})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store, private")
        self.assertEqual((await response.json())["item_name"], "MATCHED")
        response = await client.get(url, headers={"X-Telegram-Init-Data": signed_init_data(B)})
        self.assertEqual(await response.json(), {"available":False})
        response = await client.get(url + "&ref=duplicate", headers={"X-Telegram-Init-Data": signed_init_data(A)})
        self.assertEqual(await response.json(), {"available":False})
        response = await client.get(url)
        self.assertEqual(response.status, 401)
