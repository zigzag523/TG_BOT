from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from cryptography.fernet import Fernet

from core.connections import ClientAuthError, ClientNotSent
from core.permissions import Feature, PermissionService
from core.secret_store import EncryptedFileSecretStore
from database.repository import Repository, iso
from modules.auto_confirm import AutoConfirm
from modules.auto_replies import AutoReplies
from modules.automation import AutomationRunner
from modules.customer_delivery import CustomerDelivery
from modules.excel import build_import_template_workbook
from modules.excel import parse_creation_workbook, parse_recreation_workbook
from playerok.mock import MockPlayerokService
from tests.base import A, B, Base


class WriteClient:
    def __init__(self):
        self.items = {"item-1": {"id": "item-1", "name": "Demo", "status": "ACTIVE"}}
        self.deals = {
            "deal-1": {"id": "deal-1", "direction": "OUT", "status": "PAID",
                       "item_id": "item-1", "chat_id": "chat-1"}
        }
        self.messages: list[tuple[str, str]] = []
        self.confirmed: list[str] = []
        self.chat_messages: list[dict] = []

    async def list_chats(self, cursor=None, first=20):
        return {"items": [{"id": "chat-1", "deal_ids": ["deal-1"], "user_ids": ["buyer-1"]}],
                "has_next": False, "end_cursor": None}

    async def get_chat(self, chat_id):
        return {"id": chat_id, "messages": list(self.chat_messages)}

    async def get_item(self, item_id):
        return dict(self.items[item_id])

    async def get_deal(self, deal_id):
        return dict(self.deals[deal_id])

    async def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))
        return {"status": "SENT"}

    async def confirm_deal(self, deal_id):
        self.confirmed.append(deal_id)
        self.deals[deal_id]["status"] = "CONFIRMED"
        return dict(self.deals[deal_id])

    async def mark_deal_sent(self, deal_id):
        if self.deals[deal_id].get("direction") != "OUT" or self.deals[deal_id].get("status") != "PAID":
            raise ValueError("deal_not_paid")
        self.deals[deal_id]["status"] = "SENT"
        return dict(self.deals[deal_id])


class FakeRelist:
    def __init__(self, repo):
        self.repo = repo
        self.calls = []

    async def run(self, ctx, client, limit):
        self.calls.append((ctx.user_id, limit))
        return {"verified": ["item-x"], "failed": [], "stopped": ""}


class TestStage26Features(Base):
    def setUp(self):
        Base.setUp(self)
        from database.models import Plan
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.PRO)
        self.connect_test_account(A, "stage26-account")
        self.ctx = self.perms.authorize_basic(A)
        self.client = WriteClient()
        self.secrets = EncryptedFileSecretStore(
            Path(self.tmp.name) / "customer-secrets", Fernet.generate_key().decode()
        )

    def test_auto_replies_are_scoped_and_deduplicated(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTOREPLY)
            service = AutoReplies()
            await service.add_rule(ctx, "цена", "Цена указана в карточке")
            await service.set_enabled(ctx, True)
            message = {"id": "msg-1", "chat_id": "chat-1", "text": "Где указана цена?"}
            self.assertTrue(await service.handle_incoming(ctx, self.client, message))
            self.assertFalse(await service.handle_incoming(ctx, self.client, message))
            self.assertEqual(self.client.messages, [("chat-1", "Цена указана в карточке")])
            other = self.perms.authorize(B, Feature.AUTOREPLY)
            self.assertEqual(await service.list_rules(other), [])
        asyncio.run(scenario())

    def test_deal_event_reply_after_confirmation_uses_buyer_name_once(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTOREPLY)
            service = AutoReplies()
            deal = {"id": "deal-1", "direction": "OUT", "status": "CONFIRMED",
                    "chat_id": "chat-1", "buyer_name": "Алексей", "buyer_username": "alex"}
            self.client.deals["deal-1"] = dict(deal)
            await service.set_event_reply(ctx, "confirmed", "Спасибо, {buyer_name}!", True)
            self.assertEqual(await service.handle_deal_event(ctx, self.client, deal), "sent")
            self.assertEqual(await service.handle_deal_event(ctx, self.client, deal), "duplicate")
            self.assertEqual(self.client.messages[-1], ("chat-1", "Спасибо, Алексей!"))
        asyncio.run(scenario())

    def test_review_reply_uses_star_specific_template_and_deduplicates(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTOREPLY)
            service = AutoReplies()
            deal = {"id": "deal-1", "direction": "OUT", "status": "CONFIRMED",
                    "chat_id": "chat-1", "buyer_name": "Алексей",
                    "review": {"id": "review-1", "rating": 1, "text": "Не понравилось"}}
            self.client.deals["deal-1"] = dict(deal)
            await service.set_event_reply(ctx, "review_1", "Жаль, {buyer_name}. Напишите, пожалуйста, что исправить.", True)
            self.assertEqual(await service.handle_review(ctx, self.client, deal), "sent")
            self.assertEqual(await service.handle_review(ctx, self.client, deal), "duplicate")
            self.assertEqual(self.client.messages[-1],
                ("chat-1", "Жаль, Алексей. Напишите, пожалуйста, что исправить."))
        asyncio.run(scenario())

    def test_buyer_silence_reminder_is_idempotent_and_uses_item_name(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTOREPLY)
            service = AutoReplies()
            self.client.deals["deal-1"] = {"id": "deal-1", "direction": "OUT", "status": "SENT",
                                            "buyer_id": "buyer-1", "item_name": "PUBG аккаунт"}
            ctx.scope.update_settings({"buyer_reminder_enabled": True,
                                       "buyer_reminder_text": "Всё ли получилось с {item_name}?"})
            deal = {"playerok_deal_id": "deal-1", "buyer_id": "buyer-1", "item_name": "PUBG аккаунт"}
            self.client.chat_messages = [{"sender_id": "seller-1", "created_at": "2026-12-12T10:00:00Z"}]
            self.assertEqual(await service.send_buyer_reminder(ctx, self.client, deal), "sent")
            self.assertEqual(self.client.messages[-1], ("chat-1", "Всё ли получилось с PUBG аккаунт?"))
            self.assertEqual(await service.send_buyer_reminder(ctx, self.client, deal), "duplicate")
        asyncio.run(scenario())

    def test_buyer_silence_reminder_skips_when_buyer_has_replied(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTOREPLY)
            service = AutoReplies()
            self.client.deals["deal-1"] = {"id": "deal-1", "direction": "OUT", "status": "SENT",
                                            "buyer_id": "buyer-1", "item_name": "PUBG"}
            ctx.scope.update_settings({"buyer_reminder_enabled": True})
            self.client.chat_messages = [{"sender_id": "buyer-1", "created_at": "2026-12-12T10:05:00Z"}]
            deal = {"playerok_deal_id": "deal-1", "buyer_id": "buyer-1", "item_name": "PUBG"}
            self.assertEqual(await service.send_buyer_reminder(ctx, self.client, deal), "buyer_replied")
            self.assertEqual(self.client.messages, [])
        asyncio.run(scenario())

    def _reminder_fixture(self, deal_id):
        ctx = self.perms.authorize(A, Feature.AUTOREPLY)
        self.client.deals[deal_id] = {"id": deal_id, "direction": "OUT", "status": "SENT",
                                      "chat_id": "chat-1", "buyer_id": "buyer-1"}
        ctx.scope.update_settings({"buyer_reminder_enabled": True})
        self.client.chat_messages = [{"sender_id": "seller-1", "created_at": "2026-12-12T10:00:00Z"}]
        return ctx, {"playerok_deal_id": deal_id, "buyer_id": "buyer-1"}

    def test_buyer_reminder_ack_loss_retains_unknown_across_restart_and_cleanup(self):
        async def scenario():
            original_send = self.client.send_message
            for index, error in enumerate((TimeoutError("lost ACK"), asyncio.CancelledError(), ClientAuthError("auth"))):
                with self.subTest(error=type(error).__name__):
                    deal_id = f"reminder-{index}"
                    ctx, deal = self._reminder_fixture(deal_id)
                    async def accepted_then_failed(chat_id, text):
                        await original_send(chat_id, text)
                        raise error
                    count = len(self.client.messages)
                    with patch.object(self.client, "send_message", accepted_then_failed):
                        if isinstance(error, (asyncio.CancelledError, ClientAuthError)):
                            with self.assertRaises(type(error)):
                                await AutoReplies().send_buyer_reminder(ctx, self.client, deal)
                        else:
                            self.assertEqual(await AutoReplies().send_buyer_reminder(ctx, self.client, deal), "unknown")
                    self.assertEqual(len(self.client.messages), count + 1)
                    self.assertTrue(ctx.scope.has_event("buyer_silence_reminder", deal_id))
                    logs = [log for log in ctx.scope.list_logs() if log["operation"] == "buyer_silence_reminder"]
                    # The legacy CHECK-limited audit table stores unknown as fail + marker.
                    self.assertEqual(logs[0]["result"], "fail")
                    self.assertTrue(logs[0]["details"].startswith("unknown;"))
                    self.assertNotIn("buyer-1", logs[0]["details"])

                    # Normal retention cleanup may run after a process restart.
                    self.repo.prune_processed_events_batch(iso(self.now + timedelta(days=120)))
                    restarted = Repository(self.db, clock=lambda: self.now)
                    fresh = PermissionService(restarted, self.config).authorize(A, Feature.AUTOREPLY)
                    self.assertEqual(await AutoReplies().send_buyer_reminder(fresh, self.client, deal), "duplicate")
                    self.assertEqual(len(self.client.messages), count + 1)
        asyncio.run(scenario())

    def test_buyer_reminder_only_retries_proven_pre_send_failure(self):
        async def scenario():
            ctx, deal = self._reminder_fixture("deal-1")
            service = AutoReplies()
            with patch.object(self.client, "get_deal", side_effect=TimeoutError("read failed")):
                with self.assertRaises(TimeoutError):
                    await service.send_buyer_reminder(ctx, self.client, deal)
            self.assertFalse(ctx.scope.has_event("buyer_silence_reminder", "deal-1"))
            with patch.object(self.client, "send_message", side_effect=ClientNotSent("before sending")):
                with self.assertRaises(ClientNotSent):
                    await service.send_buyer_reminder(ctx, self.client, deal)
            self.assertFalse(ctx.scope.has_event("buyer_silence_reminder", "deal-1"))
            self.assertEqual(self.client.messages, [])
            self.assertEqual(await service.send_buyer_reminder(ctx, self.client, deal), "sent")
            self.assertEqual(await service.send_buyer_reminder(ctx, self.client, deal), "duplicate")
            self.assertEqual(len(self.client.messages), 1)
        asyncio.run(scenario())

    def test_buyer_reminder_repository_is_scoped_to_sent_deals(self):
        ctx = self.perms.authorize(A, Feature.AUTOREPLY)
        ctx.scope.record_deal("deal-1", "SENT", "PUBG", paid_at=iso(self.repo.clock()), buyer_id="buyer-1")
        ctx.scope.record_deal("deal-2", "PAID", "PUBG", paid_at=iso(self.repo.clock()), buyer_id="buyer-2")
        candidates = ctx.scope.buyer_reminder_candidates(iso(self.repo.clock() + timedelta(seconds=1)))
        self.assertEqual([row["playerok_deal_id"] for row in candidates], ["deal-1"])

    def test_auto_reply_exact_and_prefix_modes_and_safe_placeholders(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTOREPLY)
            service = AutoReplies()
            await service.add_rule(ctx, "Здравствуйте", "Добрый день, {buyer_id}!", "starts_with")
            await service.add_rule(ctx, "условия", "Условия указаны в карточке.", "equals")
            await service.set_enabled(ctx, True)
            self.assertTrue(await service.handle_incoming(ctx, self.client, {
                "id": "msg-prefix", "chat_id": "chat-7", "author_id": "buyer-7",
                "text": "Здравствуйте, подскажите пожалуйста",
            }))
            self.assertTrue(await service.handle_incoming(ctx, self.client, {
                "id": "msg-exact", "chat_id": "chat-8", "text": "УСЛОВИЯ",
            }))
            self.assertFalse(await service.handle_incoming(ctx, self.client, {
                "id": "msg-not-exact", "chat_id": "chat-9", "text": "Расскажите про условия",
            }))
            self.assertEqual(self.client.messages[-2:], [
                ("chat-7", "Добрый день, buyer-7!"),
                ("chat-8", "Условия указаны в карточке."),
            ])
        asyncio.run(scenario())

    def test_customer_delivery_keeps_payload_out_of_database_and_is_idempotent(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY)
            service = CustomerDelivery(self.secrets, self.repo, perms=self.perms, manager=self.delivery_manager())
            self.cache_delivery_client(service.manager, ctx, self.client)
            await service.add_item(ctx, self.client, "item-1", "LOGIN:pass-secret-value")
            secret_row = ctx.scope.get_customer_delivery_item("item-1")
            self.assertNotIn("LOGIN:pass-secret-value", str(secret_row))
            encrypted = next((Path(self.tmp.name) / "customer-secrets").glob("*.secret"))
            self.assertNotIn(b"pass-secret-value", encrypted.read_bytes())
            deal = dict(self.client.deals["deal-1"])
            self.assertEqual(await service.handle(ctx, self.client, deal), "sent")
            self.assertEqual(await service.handle(ctx, self.client, deal), "sent")
            self.assertEqual(self.client.messages, [("chat-1", "LOGIN:pass-secret-value")])
            queued = self.repo.get_customer_delivery(ctx.user_id, "deal-1")
            self.assertEqual(queued["status"], "sent")
            self.assertNotIn("pass-secret-value", str(queued))
        asyncio.run(scenario())

    def test_quantity_blocks_customer_stock_retry_and_confirmation(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY)
            service = CustomerDelivery(self.secrets, self.repo, perms=self.perms, manager=self.delivery_manager())
            self.cache_delivery_client(service.manager, ctx, self.client)
            await service.add_item(ctx, self.client, "item-1", "fixture")
            await service.add_stock(ctx, "item-1", ["one", "two"])
            available = ctx.scope.customer_delivery_stock_available_ids("item-1")
            event = dict(self.client.deals["deal-1"], item_name="Demo")
            fresh = self.client.deals["deal-1"]
            fresh["quantity"] = {}
            for incoming in (fresh, event):
                self.assertEqual(await service.handle(ctx, self.client, incoming), "needs_review")
            self.assertEqual(ctx.scope.customer_delivery_stock_available_ids("item-1"), available)
            delivery, _ = self.repo.begin_customer_delivery(ctx.user_id, "deal-1", "item-1", "chat-1",
                                                            "fixture", connection_id=ctx.scope.connection_id)
            self.repo.finish_customer_delivery(delivery, ctx.user_id, "failed", "interrupted_before_send",
                                               connection_id=ctx.scope.connection_id)
            before = self.repo.get_customer_delivery(ctx.user_id, "deal-1")
            self.assertEqual(await service.retry_failed(ctx, self.client), 0)
            after = self.repo.get_customer_delivery(ctx.user_id, "deal-1")
            self.assertEqual((after["status"], after["secret_ref"]), ("unknown", before["secret_ref"]))
            self.assertEqual(self.client.messages, [])
            confirm = AutoConfirm()
            ctx = self.perms.authorize(A, Feature.AUTO_CONFIRM)
            await confirm.set_enabled(ctx, True)
            for incoming in (fresh, event):
                self.assertEqual(await confirm.handle_delivered(ctx, self.client, incoming), "needs_review")
            self.assertEqual(fresh["status"], "PAID")
            self.assertEqual(self.client.confirmed, [])
        asyncio.run(scenario())

    def test_auto_confirm_reports_manual_review_and_does_not_mutate(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTO_CONFIRM)
            service = AutoConfirm()
            await service.set_enabled(ctx, True)
            sent = {"id": "deal-2", "direction": "OUT", "status": "SENT"}
            self.client.deals["deal-2"] = dict(sent)
            pending = {"id": "deal-pending", "direction": "OUT", "status": "PAID"}
            self.client.deals["deal-pending"] = dict(pending)
            self.assertEqual(await service.handle(ctx, self.client, pending), "delivery_pending")
            self.assertEqual(self.client.deals["deal-pending"]["status"], "PAID")
            self.assertEqual(await service.handle(ctx, self.client, sent), "needs_review")
            self.assertEqual(await service.handle(ctx, self.client, sent), "needs_review")
            self.assertEqual(self.client.deals["deal-2"]["status"], "SENT")
            self.assertEqual(self.client.confirmed, [])
        asyncio.run(scenario())

    def test_auto_confirm_delivery_signal_and_persisted_marker_cannot_authorize_status_change(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTO_CONFIRM)
            await AutoConfirm().set_enabled(ctx, True)
            self.client.deals["paid-delivered"] = {
                "id": "paid-delivered", "direction": "OUT", "status": "PAID", "item_id": "item-1"
            }
            service = AutoConfirm()
            # KOSell/внешний провайдер помечается как обязательная проверка до выполнения.
            ctx.scope.claim_event("auto_confirm_external_required", "paid-delivered")
            self.assertEqual(await service.handle(ctx, self.client, self.client.deals["paid-delivered"]), "delivery_pending")
            self.assertEqual(self.client.deals["paid-delivered"]["status"], "PAID")
            result = await service.handle_delivered(ctx, self.client, self.client.deals["paid-delivered"])
            self.assertEqual(result, "delivery_pending")
            self.assertTrue(ctx.scope.claim_event("auto_confirm_delivery_verified", "paid-delivered"))
            self.assertEqual(await service.handle_delivered(ctx, self.client, self.client.deals["paid-delivered"]),
                             "delivery_pending")
            self.assertEqual(self.client.deals["paid-delivered"]["status"], "PAID")
            self.assertEqual(self.client.confirmed, [])
        asyncio.run(scenario())

    def test_auto_confirm_recovery_reports_only_observed_confirmed_and_preserves_claim_ttl(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTO_CONFIRM)
            service = AutoConfirm()
            await service.set_enabled(ctx, True)
            self.client.deals["recover-me"] = {
                "id": "recover-me", "direction": "OUT", "status": "SENT", "item_id": "item-1"
            }
            ctx.scope.record_deal("recover-me", "SENT", "Demo", 100, item_id="item-1")
            recovered = await service.recover_pending(ctx, self.client)
            self.assertEqual(recovered, [])
            self.assertEqual(self.client.deals["recover-me"]["status"], "SENT")
            self.assertEqual(self.client.confirmed, [])
            # Independently observed confirmation, not a write by this module.
            self.client.deals["recover-me"]["status"] = "CONFIRMED"
            self.assertEqual(await service.recover_pending(ctx, self.client), ["recover-me"])
            self.assertEqual(self.client.confirmed, [])

            # Completed rows leave the pending queue after ingesting the verified API state.
            from playerok.listener import ingest_deal
            await asyncio.to_thread(ingest_deal, ctx.scope, self.client.deals["recover-me"])
            self.assertEqual(await service.recover_pending(ctx, self.client), [])

            # Маркер провайдера сохраняется для истории и не подтверждает выдачу конкретным магазином.
            self.client.deals["recover-plugin"] = {
                "id": "recover-plugin", "direction": "OUT", "status": "PAID", "item_id": "item-1"
            }
            self.client.deals["paid-without-proof"] = {
                "id": "paid-without-proof", "direction": "OUT", "status": "PAID", "item_id": "item-1"
            }
            ctx.scope.record_deal("recover-plugin", "PAID", "Demo", 100, item_id="item-1")
            ctx.scope.record_deal("paid-without-proof", "PAID", "Demo", 100, item_id="item-1")
            ctx.scope.set_customer_delivery_item("item-1", "encrypted-ref-placeholder")
            ctx.scope.claim_event("auto_confirm_external_required", "paid-without-proof")
            self.assertTrue(ctx.scope.claim_event("auto_confirm_external_required", "recover-plugin"))
            self.assertTrue(ctx.scope.claim_event("auto_confirm_delivery_verified", "recover-plugin"))
            self.assertEqual(await service.recover_pending(ctx, self.client), [])
            self.assertEqual(self.client.deals["recover-plugin"]["status"], "PAID")
            self.assertTrue(ctx.scope.has_event("auto_confirm_delivery_verified", "recover-plugin"))

            # Встроенная автовыдача использует запись customer_deliveries со статусом sent.
            self.client.deals["recover-customer"] = {
                "id": "recover-customer", "direction": "OUT", "status": "PAID", "item_id": "item-2"
            }
            ctx.scope.record_deal("recover-customer", "PAID", "Demo", 100, item_id="item-2")
            ctx.scope.set_customer_delivery_item("item-2", "encrypted-ref-2")
            delivery_id, created = await asyncio.to_thread(
                self.repo.begin_customer_delivery, ctx.user_id, "recover-customer", "item-2", "chat-2",
                "encrypted-ref-2", connection_id=ctx.scope.connection_id,
            )
            self.assertTrue(created)
            await asyncio.to_thread(self.repo.claim_customer_delivery, delivery_id, ctx.user_id, 5,
                                    ctx.scope.connection_id)
            await asyncio.to_thread(self.repo.finish_customer_delivery, delivery_id, ctx.user_id, "sent",
                                    connection_id=ctx.scope.connection_id)
            self.assertEqual(await service.recover_pending(ctx, self.client), [])
            self.assertEqual(self.client.deals["recover-customer"]["status"], "PAID")
            self.assertEqual(self.client.confirmed, [])

            self.assertTrue(ctx.scope.claim_event_with_ttl("ttl-test", "deal", 300))
            self.assertFalse(ctx.scope.claim_event_with_ttl("ttl-test", "deal", 300))
            self.now += timedelta(seconds=301)
            self.assertTrue(ctx.scope.claim_event_with_ttl("ttl-test", "deal", 300))
        asyncio.run(scenario())

    def test_automation_runner_executes_due_task_and_reschedules(self):
        async def scenario():
            ctx = self.perms.authorize(A, Feature.AUTOMATION_REPEAT)
            fake_relist = FakeRelist(self.repo)
            runner = AutomationRunner(fake_relist)
            task = await runner.create_relist_task(ctx, 15, 3)
            settings = dict(task.settings)
            settings["next_run_at"] = iso(self.now - timedelta(seconds=1))
            ctx.scope.update_task_settings(task.id, settings)
            self.assertEqual(await runner.run_due(ctx, self.client), 1)
            self.assertEqual(fake_relist.calls, [(ctx.user_id, 3)])
            updated = ctx.scope.get_task(task.id)
            self.assertEqual(updated.settings["last_result"]["verified"], 1)
            self.assertGreater(updated.settings["next_run_at"], iso(self.now))
        asyncio.run(scenario())

    def test_excel_templates_parse_creation_and_recreation(self):
        from io import BytesIO
        import openpyxl

        create_book = openpyxl.load_workbook(BytesIO(build_import_template_workbook()))
        create_book["Импорт"].append(["cat-1", "obt-1", "Тестовый товар", 100, "Описание", "[]", "[]"])
        create_out = BytesIO(); create_book.save(create_out)
        created = parse_creation_workbook(create_out.getvalue())

        recreate_book = openpyxl.load_workbook(BytesIO(build_import_template_workbook(recreate=True)))
        recreate_book["Импорт"].append(["old-1", "cat-1", "obt-1", "Новая карточка", 150, "Описание", "[]", "[]"])
        recreate_out = BytesIO(); recreate_book.save(recreate_out)
        recreated = parse_recreation_workbook(recreate_out.getvalue())
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["name"], "Тестовый товар")
        self.assertEqual(len(recreated), 1)
        self.assertEqual(recreated[0]["old_item_id"], "old-1")

    def test_mock_write_operations_remain_user_isolated(self):
        async def scenario():
            mock = MockPlayerokService(self.db, True, self.repo.now_iso)
            ca, cb = self.perms.authorize_basic(A), self.perms.authorize_basic(B)
            mock.seed_demo(ca)
            mock.seed_demo(cb)
            client_a, client_b = mock.client_for(ca), mock.client_for(cb)
            item = await client_a.create_item({"name": "Created A", "price": 100})
            self.assertEqual((await client_a.get_item(item["id"]))["name"], "Created A")
            with self.assertRaises(ValueError):
                await client_b.get_item(item["id"])
            self.assertTrue(await client_a.remove_item(item["id"]))
            with self.db.tx() as conn:
                conn.execute("UPDATE mock_playerok_deals SET status='SENT' WHERE user_id=? AND mock_deal_id=?",
                             (ca.user_id, "deal-002"))
            confirmed = await client_a.confirm_deal("deal-002")
            self.assertEqual(confirmed["status"], "CONFIRMED")
            await client_a.send_message("chat-1", "demo-message")
            self.assertEqual(mock.store.dashboard(cb.user_id).messages_unread, 2)
        asyncio.run(scenario())
