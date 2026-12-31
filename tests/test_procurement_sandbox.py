"""Real listener callback, PermissionService, SQLite and Playerok mock. No network."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch

from core.permissions import AccessDenied, PermissionService
from database.engine import Database
from database.models import Plan
from database.repositories.procurement_sandbox import Balance
from database.repository import Repository
from modules.procurement_sandbox.contracts import MockSupplier, Offer, Product, Result, Rule
from playerok.listener import ListenerManager
from playerok.mock import MockPlayerokClient, MockPlayerokStore
from playerok.mock_procurement import MockProcurement
from tests.base import A, B, Base


class ProcurementTests(Base, unittest.IsolatedAsyncioTestCase):
    config_overrides = {"mock_mode": True}

    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.uid = self.scope(A).user_id
        self.cid = self.connect_test_account(A, f"mock-account-{self.uid}")
        self.product = Product("pubg", "voucher", 60, "UC", "global", "mobile", "code", "fast", "retail")
        self.rule = Rule(self.product, (("a", "1"), ("b", "2")), 8000, 13000, 2)
        now = int(self.now.timestamp())
        self.offer = Offer("a", "1", self.product, 5000, 1000, 500, "RUB", True, True, True,
                           now, now + 30, "v1")
        self.a = MockSupplier({"1": self.offer})
        self.b = MockSupplier({"2": replace(self.offer, provider="b", sku="2", base=6000, fee=0, markup=0)})
        self.suppliers = {"a": self.a, "b": self.b}
        self.bind()
        self.client.store.seed(self.uid, self.repo.now_iso())

    def bind(self):
        self.ctx = self.perms.authorize_basic(A)
        self.manager = self.delivery_manager(self.repo)
        self.client = self.mock(self.ctx)
        self.api = MockProcurement(self.perms, self.manager, self.suppliers)

    def mock(self, ctx):
        client = MockPlayerokClient(MockPlayerokStore(self.repo.db), ctx.user_id)
        shop = ctx.scope.get_connection(ctx.scope.connection_id)
        self.manager._install_verified_client(ctx, shop.id, shop.credentials_ref, shop.playerok_account_id, client)
        return client

    def restart(self):
        self.db = Database(self.db.path)
        self.assertEqual(self.db.migrate(), [])
        self.repo = Repository(self.db, clock=lambda: self.now)
        self.perms = PermissionService(self.repo, self.config)
        self.bind()

    async def enable(self, amount=20000, rule=None):
        await self.api.open_demo(self.ctx, self.client, amount)
        await self.api.configure(self.ctx, self.client, "item-001", rule or self.rule, consent=True)

    async def paid(self, deal="test", *, fee=2000, price=100, item="item-001", currency="RUB", client=None):
        client = client or self.client
        with self.db.tx() as c:
            c.execute("INSERT INTO mock_playerok_deals(user_id,mock_deal_id,item_name,status,price,created_at,"
                      "exact_item_id,paid_at,fee_minor,currency) VALUES(?,?,?,'PAID',?,?,?,?,?,?)",
                      (client.user_id, deal, "Title intentionally unrelated", price, self.repo.now_iso(),
                       item, self.repo.now_iso(), fee, currency))
        return await client.get_deal(deal)

    async def listener(self, *events):
        other = AsyncMock()
        listener = ListenerManager(self.repo, self.manager, self.perms, procurement_sandbox=self.api,
                                   customer_delivery=other, plugin_manager=other)

        async def play(ctx, client, on_deal, cid):
            for event in events:
                await on_deal(event)
            raise asyncio.CancelledError

        listener._run_events_with_history = play
        with patch.object(self.manager, "get_client", AsyncMock(return_value=self.client)):
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(listener._run(self.ctx, self.cid), 5)
        self.assertEqual(other.mock_calls, [])

    def messages(self):
        return [m for m in self.client.store.list_messages(self.uid) if m["text"].startswith("Демо •")]

    async def run_event(self, event):
        return await self.api.handle_deal(self.ctx, self.client, event)

    async def balance(self):
        return await self.api.balance(self.ctx, self.client)

    async def history(self):
        return await self.api.history(self.ctx, self.client)

    async def test_listener_paid_delivery_duplicate_and_buyer_rollback(self):
        await self.enable()
        event = await self.paid()
        await self.listener(event, event)
        self.assertEqual(await self.balance(), Balance(14000, 0, 6000, 0))
        self.assertEqual(len(self.b.orders), 1)  # lower base at a, but more expensive with fees
        self.assertFalse(self.a.orders)
        self.assertEqual(self.messages()[0]["sender_name"], "Чат mock-chat-test")
        self.assertIsNone(self.ctx.scope.get_deal_by_playerok_id("test"))
        self.restart()
        rolled = await self.client.rollback_deal("test")
        await self.listener(rolled, rolled, event)
        self.assertEqual(await self.balance(), Balance(14000, 0, 6000, 6000))
        order, = await self.history()
        self.assertEqual((order["result"], order["review"]), ("SUCCESS", "buyer_reversed"))
        self.assertTrue(order["delivered_at"])
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(len(self.b.orders), 1)
        self.assertFalse(self.db.integrity_problems())

    async def test_unknown_restart_status_only_concurrent_success(self):
        await self.enable()
        event = await self.paid()
        self.b.outcome = "UNKNOWN"
        with patch.object(self.b, "submit", wraps=self.b.submit) as submit:
            results = await asyncio.gather(*(self.run_event(event) for _ in range(8)))
            self.assertEqual(results.count("UNKNOWN"), 1)
            submit.assert_awaited_once()
        self.assertEqual(await self.balance(), Balance(14000, 6000, 0, 0))
        self.assertFalse(self.messages())
        self.restart()
        self.a.offers["1"] = replace(self.offer, base=1)
        self.assertEqual(await self.run_event(event), "duplicate")
        self.assertEqual(await self.api.reconcile(self.ctx, self.client, "test"), "UNKNOWN")
        attempt, = self.b.orders
        self.b.orders[attempt] = Result("SUCCESS")
        await asyncio.gather(*(self.api.reconcile(self.ctx, self.client, "test") for _ in range(4)))
        self.assertFalse(self.a.orders)
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(await self.balance(), Balance(14000, 0, 6000, 0))
        self.assertEqual(await self.api.history(self.ctx, self.client, pending=True), [])

    async def test_timeout_missing_supplier_and_rollback_while_unknown(self):
        await self.enable()
        event = await self.paid()
        with patch.object(self.b, "submit", side_effect=TimeoutError("sensitive")) as submit:
            self.assertEqual(await self.run_event(event), "UNKNOWN")
            attempt = submit.await_args.args[0]
        self.suppliers.pop("b")
        self.restart()
        self.assertEqual(await self.api.reconcile(self.ctx, self.client, "test"), "UNKNOWN")
        self.assertFalse(self.a.orders)
        self.assertEqual(await self.run_event(await self.client.rollback_deal("test")), "buyer_reversed")
        self.b.orders[attempt] = Result("SUCCESS")
        self.suppliers["b"] = self.b
        self.restart()
        self.assertEqual(await self.api.reconcile(self.ctx, self.client, "test"), "buyer_reversed")
        self.assertFalse(self.messages())
        self.assertEqual(await self.balance(), Balance(14000, 0, 6000, 6000))
        self.assertNotIn("sensitive", str(await self.history()))

    async def test_decline_refund_release_once(self):
        await self.enable()
        for state in ("DECLINED", "REFUNDED"):
            self.b.outcome = state
            event = await self.paid(state)
            self.assertEqual(await self.run_event(event), state)
            self.assertEqual(await self.run_event(event), "duplicate")
            self.assertEqual(await self.balance(), Balance(20000, 0, 0, 0))
        self.assertFalse(self.messages())
        self.assertFalse(self.a.orders)

    async def test_balance_and_budget_are_atomic_across_sales(self):
        await self.enable(amount=13000, rule=replace(self.rule, daily_minor=10000))
        self.b.outcome = "UNKNOWN"
        events = [await self.paid(str(i)) for i in range(3)]
        result = await asyncio.gather(*(self.run_event(e) for e in events))
        self.assertCountEqual(result, ["UNKNOWN", "daily_limit", "daily_limit"])
        self.assertEqual(await self.balance(), Balance(7000, 6000, 0, 0))
        self.now += timedelta(days=1)
        now = int(self.now.timestamp())
        self.b.offers["2"] = replace(self.b.offers["2"], observed_at=now, expires_at=now+5)
        result = await asyncio.gather(*(self.run_event(e) for e in [await self.paid("4"), await self.paid("5")]))
        self.assertCountEqual(result, ["UNKNOWN", "daily_limit"])
        self.assertEqual(await self.balance(), Balance(1000, 12000, 0, 0))

    async def test_net_cost_includes_every_component_and_cents(self):
        await self.enable()
        self.b.offers.clear()
        self.assertEqual(await self.run_event(await self.paid()), "price_limit")  # 65 > 80% of net 80
        await self.enable(rule=replace(self.rule, net_bps=8125))
        self.assertEqual(await self.run_event(await self.paid("less", price=99.99)), "price_limit")
        self.assertEqual(await self.run_event(await self.paid("equal")), "delivered")
        self.assertEqual(await self.balance(), Balance(13500, 0, 6500, 0))

    async def test_invalid_quotes_never_order(self):
        await self.enable()
        self.b.offers.clear()
        now = int(self.now.timestamp())
        changes = [dict(available=False), dict(confirmed=False), dict(orderable=False), dict(currency="USD"),
                   dict(provider="b"), dict(sku="2"), dict(base=True), dict(markup=-1), dict(fee=None),
                   dict(observed_at=now-61), dict(observed_at=now+1), dict(expires_at=now), dict(version="")]
        changes += [dict(product=replace(self.product, **{field: "other"})) for field in vars(self.product)]
        for i, change in enumerate(changes):
            with self.subTest(change=change):
                self.a.offers["1"] = replace(self.offer, **change)
                self.assertEqual(await self.run_event(await self.paid(str(i))), "no_verified_offer")
        self.assertFalse(self.a.orders)
        self.assertFalse(self.messages())
        self.assertEqual(await self.balance(), Balance(20000, 0, 0, 0))

    async def test_disabled_consent_policy_revision_and_untrusted_paid(self):
        event = await self.paid()
        self.assertEqual(await self.run_event(event), "disabled")
        with self.assertRaises(PermissionError):
            await self.api.configure(self.ctx, self.client, "item-001", self.rule)
        with self.assertRaises(ValueError):
            await self.enable(rule=replace(self.rule, daily_minor=None))
        self.now += timedelta(seconds=1)
        await self.enable()
        self.assertEqual(await self.run_event(event), "payment_review")
        event = await self.paid("new")
        for change in (dict(direction="IN"), dict(status="SENT"), dict(item_id="item-002"),
                       dict(chat_id="other"), dict(quantity={}), dict(id="not-here")):
            await self.run_event({**event, **change})
        for i, change in enumerate([dict(fee=None), dict(fee=10000), dict(currency="USD"), dict(price=1.123)]):
            self.assertEqual(await self.run_event(await self.paid(str(i), **change)), "payment_review")
        async def disable(sku):
            await self.api.configure(self.ctx, self.client, "item-001", None)
            return self.b.offers[sku]
        with patch.object(self.b, "quote", side_effect=disable):
            self.assertEqual(await self.run_event(event), "binding_changed")
        self.assertFalse(self.a.orders or self.b.orders or self.messages())

    async def test_no_cross_seller_replay_or_secret_access(self):
        await self.enable(amount=6000)
        self.give(B, Plan.ULTRA)
        uid = self.scope(B).user_id
        self.connect_test_account(B, f"mock-account-{uid}")
        other = self.perms.authorize_basic(B)
        client = self.mock(other)
        client.store.seed(uid, self.repo.now_iso())
        with self.assertRaises(PermissionError):
            await self.api.balance(other, self.client)
        with self.assertRaises(PermissionError):
            await self.api.balance(replace(self.ctx, team_role="operator"), self.client)
        with self.assertRaises(PermissionError):
            await self.api.balance(replace(self.ctx, scope=other.scope), self.client)
        await self.api.configure(other, client, "item-001", self.rule, consent=True)
        self.assertEqual(await self.api.handle_deal(other, client, await self.paid(client=client)),
                         "insufficient_demo_balance")
        self.assertEqual(await self.run_event(await self.paid()), "delivered")
        self.assertEqual(await self.balance(), Balance(0, 0, 6000, 0))
        self.assertEqual(await self.api.balance(other, client), Balance(0, 0, 0, 0))
        self.assertEqual((await self.history())[0]["result"], "SUCCESS")
        self.assertEqual((await self.api.history(other, client))[0]["result"], "BLOCKED")
        self.assertEqual((await self.api.open_demo(self.ctx, self.client, 999999)).available, 0)

    async def test_revoked_while_quoting(self):
        await self.enable()
        async def revoke(sku):
            self.now += timedelta(days=31)
            return self.b.offers[sku]
        with patch.object(self.b, "quote", side_effect=revoke), self.assertRaises(AccessDenied):
            await self.run_event(await self.paid())
        self.assertFalse(self.b.orders or self.a.orders)

    async def test_delivery_failure_reconciles_without_second_order(self):
        await self.enable()
        event = await self.paid()
        with patch.object(self.client.store, "insert_message", side_effect=sqlite3.OperationalError), \
                self.assertRaises(sqlite3.OperationalError):
            await self.run_event(event)
        # Replace both process-local supplier objects. Only the SQLite receipt survives.
        self.suppliers = {"a": MockSupplier({}), "b": MockSupplier({})}
        self.restart()
        self.assertFalse(self.messages())
        self.assertEqual(await self.balance(), Balance(14000, 6000, 0, 0))
        self.assertEqual(await self.api.reconcile(self.ctx, self.client, "test"), "delivered")
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(len(self.b.orders), 1)

    async def test_exact_rule_ownership_source_and_disable_survive_restart(self):
        with self.assertRaises(ValueError):
            await self.api.configure(self.ctx, self.client, "item-foreign", self.rule, consent=True)
        for key in ("*", "name:starter", " item-001"):
            with self.assertRaises(ValueError):
                await self.api.configure(self.ctx, self.client, key, self.rule, consent=True)
        for invalid in (replace(self.rule, source="PERSONAL"), replace(self.rule, fallback="ANY"),
                        replace(self.rule, product=replace(self.product, terms="unknown")),
                        replace(self.rule, routes=()), replace(self.rule, net_bps=True)):
            with self.assertRaises(ValueError):
                await self.enable(rule=invalid)
        rule = replace(self.rule, routes=(("a", "1"),), net_bps=8500)
        await self.enable(rule=rule)
        self.restart()
        self.assertEqual(await self.api.rule(self.ctx, self.client, "item-001"), rule)
        self.assertIsNone(await self.api.rule(self.ctx, self.client, "item-002"))
        self.assertEqual(await self.run_event(await self.paid()), "delivered")
        self.assertFalse(self.b.orders)
        await self.api.configure(self.ctx, self.client, "item-001", None)
        self.restart()
        self.assertEqual(await self.run_event(await self.paid("disabled")), "disabled")

    async def test_next_only_on_proven_final_rejection_or_refund(self):
        await self.enable(rule=replace(self.rule, fallback="NEXT", net_bps=8500))
        for state in ("DECLINED", "REFUNDED"):
            self.b.outcome = state
            event = await self.paid(state)
            self.assertEqual(await self.run_event(event), "delivered")
            self.assertEqual(await self.run_event(event), "duplicate")
        self.assertEqual(len(self.b.orders), 2)
        self.assertEqual(len(self.a.orders), 2)
        self.assertEqual(len(self.messages()), 2)
        self.assertEqual(await self.balance(), Balance(7000, 0, 13000, 0))

    async def test_next_rechecks_total_and_never_retries_unknown(self):
        self.b.outcome = "DECLINED"
        await self.enable(rule=replace(self.rule, fallback="NEXT"))
        self.assertEqual(await self.run_event(await self.paid()), "price_limit")
        self.b.outcome = "PENDING"
        await self.enable(rule=replace(self.rule, fallback="NEXT", net_bps=9000))
        self.assertEqual(await self.run_event(await self.paid("pending-deal")), "UNKNOWN")
        self.restart()
        self.assertEqual(await self.api.reconcile(self.ctx, self.client, "pending-deal"), "UNKNOWN")
        self.assertFalse(self.a.orders or self.messages())

    async def test_fail_closed_for_live_clients_and_unverified_adapters(self):
        with self.assertRaises(PermissionError):
            MockProcurement(self.perms, self.manager, {"private": AsyncMock()})
        perms = PermissionService(self.repo, replace(self.config, mock_mode=False))
        with self.assertRaises(PermissionError):
            MockProcurement(perms, self.manager, self.suppliers)
        wrong_client = AsyncMock()
        with self.assertRaises(PermissionError):
            await self.api.handle_deal(self.ctx, wrong_client, await self.paid())
        self.assertFalse(wrong_client.mock_calls)

    async def test_cancelled_submit_recovers_from_supplier_receipt_after_full_restart(self):
        await self.enable()
        event = await self.paid()
        submit = self.b.submit

        async def lost_response(attempt, offer):
            await submit(attempt, offer)
            raise asyncio.CancelledError

        with patch.object(self.b, "submit", side_effect=lost_response), self.assertRaises(asyncio.CancelledError):
            await self.run_event(event)
        self.assertEqual(await self.balance(), Balance(14000, 6000, 0, 0))
        self.suppliers = {"b": MockSupplier({})}
        self.restart()
        self.assertEqual(await self.run_event(event), "duplicate")
        self.assertEqual(await self.api.reconcile(self.ctx, self.client, "test"), "delivered")
        self.assertFalse(self.suppliers["b"].orders)
        self.assertEqual(len(self.messages()), 1)

    async def test_atomic_hold_and_immutable_journal(self):
        await self.enable()
        event = await self.paid()
        with self.db.tx() as c:
            c.execute("CREATE TRIGGER fail_hold BEFORE INSERT ON mock_procurement_journal "
                      "WHEN NEW.kind='HOLD' BEGIN SELECT RAISE(ABORT,'hold failed'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.run_event(event)
        self.assertFalse(await self.history())
        self.assertFalse(self.a.orders or self.b.orders)
        self.assertEqual(await self.balance(), Balance(20000, 0, 0, 0))
        for sql in ("UPDATE mock_procurement_journal SET amount=1", "DELETE FROM mock_procurement_journal",
                    "INSERT OR REPLACE INTO mock_procurement_journal SELECT * FROM mock_procurement_journal"):
            with self.assertRaises(sqlite3.IntegrityError), self.db.tx() as c:
                c.execute(sql)

    async def test_expiry_and_reversal_during_quote_and_disable_before_delivery(self):
        await self.enable()
        async def reverse(sku):
            await self.client.rollback_deal("reversed")
            return self.b.offers[sku]
        with patch.object(self.b, "quote", side_effect=reverse):
            self.assertEqual(await self.run_event(await self.paid("reversed")), "binding_changed")
        self.assertFalse(self.b.orders or self.a.orders)
        self.b.outcome = "UNKNOWN"
        self.assertEqual(await self.run_event(await self.paid()), "UNKNOWN")
        attempt, = self.b.orders
        self.b.orders[attempt] = Result("SUCCESS")
        await self.api.configure(self.ctx, self.client, "item-001", None)
        self.assertEqual(await self.api.reconcile(self.ctx, self.client, "test"), "delivery_review")
        self.assertFalse(self.messages())
        self.assertEqual(await self.balance(), Balance(14000, 0, 6000, 0))
        await self.enable()
        async def delay(sku):
            self.now += timedelta(seconds=31)
            return self.b.offers[sku]
        with patch.object(self.b, "quote", side_effect=delay):
            self.assertEqual(await self.run_event(await self.paid("stale")), "no_verified_offer")

    async def test_connection_switch_and_rekey_block_stale_session(self):
        from core.connections import ConnectionNotFound
        await self.enable()
        event = await self.paid()
        cid2 = self.connect_test_account(A, "second-shop")
        self.assertTrue(self.ctx.scope.set_active_connection(cid2))
        with self.assertRaises(PermissionError):
            await self.run_event(event)
        self.assertTrue(self.ctx.scope.set_active_connection(self.cid))
        shop = self.ctx.scope.get_connection(self.cid)
        self.assertTrue(self.ctx.scope.replace_connection_credentials_ref(
            self.cid, shop.credentials_ref, "rotated-test-ref"))
        with self.assertRaises(ConnectionNotFound):
            await self.run_event(event)
        self.assertFalse(self.a.orders or self.b.orders)

    async def test_daily_count_and_explicit_maximum(self):
        await self.enable(rule=replace(self.rule, max_minor=5999))
        self.assertEqual(await self.run_event(await self.paid()), "price_limit")
        await self.enable(rule=replace(self.rule, daily_count=1))
        self.assertEqual(await self.run_event(await self.paid("once")), "delivered")
        self.assertEqual(await self.run_event(await self.paid("twice")), "daily_limit")
