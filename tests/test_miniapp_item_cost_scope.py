"""Local single-item cost scope and atomicity regressions; Playerok reads are mocked."""
import asyncio
import sqlite3
from unittest.mock import AsyncMock, patch

from core.permissions import AccessDenied, Feature
from database.models import Plan
from database.repository import UserScope
from tests.base import A, B
from tests.test_bot_service import ServiceBase


class MiniappItemCostScopeTests(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        self.cid = self.connect_test_account(A, "dummy-shop-A")
        self.other_cid = self.connect_test_account(A, "dummy-shop-B")
        self.other_owner_cid = self.connect_test_account(B, "dummy-shop-C")
        self.ctx = self.perms.authorize(A, Feature.PROFIT).for_connection(self.cid)
        self.scope_a = self.ctx.scope
        self.scope_b = self.scope_a.bind(self.other_cid)
        self.scope_c = self.perms.authorize(B, Feature.PROFIT).for_connection(self.other_owner_cid).scope
        self.scope_a.set_active_connection(self.cid)
        self.pk = self.sale(self.scope_a, "sale")
        self.other_pk = self.sale(self.scope_b, "sale")
        self.foreign_pk = self.sale(self.scope_c, "sale")
        self.client = AsyncMock()
        self.client.get_item.return_value = {"id": "item", "owner_id": "dummy-shop-A"}

    def sale(self, scope, key, item="item"):
        scope.record_deal(key, "CONFIRMED", price=100, item_id=item,
                          success_at="2026-11-30T12:00:00Z", historical=True, amount_basis="net")
        return scope.get_deal_by_playerok_id(key).id

    def snapshot(self):
        with self.db.tx(write=False) as c:
            return (
                [tuple(row) for row in c.execute("SELECT * FROM playerok_item_cost_defaults ORDER BY user_id,connection_id,item_id")],
                [tuple(row) for row in c.execute("SELECT * FROM item_cost_versions ORDER BY id")],
                [tuple(row) for row in c.execute("SELECT * FROM profit_records ORDER BY id")],
                [tuple(row) for row in c.execute("SELECT * FROM operation_logs WHERE operation='miniapp_item_cost' ORDER BY id")],
            )

    def call(self, value, actor=A, ctx=None):
        ctx = ctx or self.ctx
        with patch.object(self.svc, "_api", new=AsyncMock(return_value=(ctx, ctx.scope.connection_id, self.client))):
            return asyncio.run(self.svc.miniapp_item_cost_set(actor, "item", value))

    def assert_blocked_during_read(self, transition, value="35"):
        before = self.snapshot()

        async def read(_):
            transition()
            return {"id": "item", "owner_id": "dummy-shop-A"}

        self.client.get_item.side_effect = read
        with self.assertRaises((ValueError, AccessDenied)):
            self.call(value)
        self.assertEqual(self.snapshot(), before)
        self.client.get_item.assert_awaited_once_with("item")
        self.client.edit_item.assert_not_awaited()

    def test_account_replacement_during_read(self):
        self.assert_blocked_during_read(lambda: self.scope_a.set_connection_status(self.cid, "active", "replacement-account"))

    def test_disabled_during_read(self):
        self.assert_blocked_during_read(lambda: self.scope_a.disable_connection_and_take_credentials_ref(self.cid))

    def test_plan_downgrade_during_read(self):
        self.assert_blocked_during_read(lambda: self.repo.set_current_plan(self.scope_a.user_id, Plan.START))

    def test_selection_changes_during_read(self):
        self.assert_blocked_during_read(lambda: self.scope_a.set_active_connection(self.other_cid))

    def test_clear_also_rechecks_account_after_read(self):
        self.call("15")
        self.client.reset_mock()
        self.assert_blocked_during_read(
            lambda: self.scope_a.set_connection_status(self.cid, "active", "replacement-account"), None)

    def test_invalid_scope_preflight_avoids_playerok_read(self):
        before = self.snapshot()
        self.scope_a.update_settings({"active_connection_id": None})
        with patch.object(self.svc, "_api", new=AsyncMock(return_value=(self.ctx, self.cid, self.client))) as api:
            with self.assertRaises((ValueError, AccessDenied)):
                asyncio.run(self.svc.miniapp_item_cost_set(A, "item", "35"))
            api.assert_not_awaited()
        self.client.get_item.assert_not_awaited()
        self.assertEqual(self.snapshot(), before)

    def test_rollback_if_one_historical_correction_aborts(self):
        manual = self.sale(self.scope_a, "manual")
        self.scope_a.set_profit(manual, 7)
        second = self.sale(self.scope_a, "second")
        before = self.snapshot()
        with self.db.tx() as c:
            c.execute(f"CREATE TRIGGER abort_cost_history BEFORE INSERT ON profit_records WHEN NEW.deal_id={second} "
                      "BEGIN SELECT RAISE(ABORT, 'test_cost_history_abort'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.call("35")
        self.assertEqual(self.snapshot(), before)

    def test_same_scope_success_and_clear_preserve_historical_manual(self):
        manual = self.sale(self.scope_a, "manual")
        self.scope_a.set_profit(manual, 7)
        unrelated = self.sale(self.scope_a, "another-item", item="other")
        result = self.call("35")
        self.assertEqual((result["success"], result["cost_price"]), (True, 35))
        self.assertEqual(self.scope_a.get_profit(self.pk)["cost_price"], 35)
        self.assertEqual(self.scope_a.get_profit(manual)["cost_price"], 7)
        self.assertIsNone(self.scope_a.get_profit(unrelated))
        self.assertIsNone(self.scope_b.get_profit(self.other_pk))
        self.assertIsNone(self.scope_c.get_profit(self.foreign_pk))
        before = self.snapshot()
        self.assertEqual(len(before[1]), 1)
        self.call(None)
        after = self.snapshot()
        self.assertEqual(len(after[1]), 2)
        self.assertIsNone(self.scope_a.catalog_item_cost("item"))
        self.assertEqual(before[2], after[2])
        self.call("")
        self.assertEqual(len(self.snapshot()[1]), 2)
        self.client.edit_item.assert_not_awaited()

    def test_clear_rollback_if_tombstone_insert_fails(self):
        self.call("35")
        before = self.snapshot()
        with self.db.tx() as c:
            c.execute("CREATE TRIGGER abort_clear_version BEFORE INSERT ON item_cost_versions "
                      "WHEN NEW.cost_price_rub IS NULL BEGIN SELECT RAISE(ABORT, 'test_clear_abort'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.call(None)
        self.assertEqual(self.snapshot(), before)

    def test_switch_or_revocation_during_client_acquisition_avoids_item_read(self):
        before = self.snapshot()

        async def acquire(*_):
            self.scope_a.set_active_connection(self.other_cid)
            return self.ctx, self.cid, self.client

        with patch.object(self.svc, "_api", side_effect=acquire):
            with self.assertRaisesRegex(ValueError, "stale_preview"):
                asyncio.run(self.svc.miniapp_item_cost_set(A, "item", "35"))
        self.client.get_item.assert_not_awaited()
        self.assertEqual(self.snapshot(), before)

    def test_actual_writer_rejects_account_change_after_reauthorization(self):
        original = UserScope.set_verified_item_cost
        before = self.snapshot()

        def replace_then_write(scope, *args):
            self.scope_a.set_connection_status(self.cid, "active", "replacement-account")
            return original(scope, *args)

        with patch.object(UserScope, "set_verified_item_cost", replace_then_write):
            with self.assertRaisesRegex(ValueError, "stale_preview"):
                self.call("35")
        self.assertEqual(self.snapshot(), before)

    def test_actual_writer_rejects_revoked_operator_and_permits_valid_operator(self):
        actor = 771492
        invite = self.scope_a.team_member_add(actor, "operator")
        self.accept_team_invite(actor, self.scope_a.user_id)
        ctx = self.perms.authorize(actor, Feature.PROFIT)
        original = UserScope.set_verified_item_cost
        before = self.snapshot()

        def revoke_then_write(scope, *args):
            self.scope_a.team_member_remove(invite["id"])
            return original(scope, *args)

        with patch.object(UserScope, "set_verified_item_cost", revoke_then_write):
            with self.assertRaisesRegex(ValueError, "stale_preview"):
                self.call("35", actor=actor, ctx=ctx)
        self.assertEqual(self.snapshot(), before)
        self.scope_a.team_member_add(actor, "operator")
        self.accept_team_invite(actor, self.scope_a.user_id)
        ctx = self.perms.authorize(actor, Feature.PROFIT)
        self.assertTrue(self.call("35", actor=actor, ctx=ctx)["success"])
        self.assertEqual(self.scope_a.get_profit(self.pk)["cost_price"], 35)
        self.assertIsNone(self.scope_b.get_profit(self.other_pk))

    def test_subscription_changed_between_reauthorization_and_atomic_write(self):
        original = UserScope.set_verified_item_cost
        before = self.snapshot()

        def downgrade_then_write(scope, *args):
            self.repo.set_current_plan(self.scope_a.user_id, Plan.START)
            return original(scope, *args)

        with patch.object(UserScope, "set_verified_item_cost", downgrade_then_write):
            with self.assertRaisesRegex(ValueError, "stale_preview"):
                self.call("35")
        self.assertEqual(self.snapshot(), before)

    def test_legacy_unbound_and_disabled_selected_shop_cannot_write_or_clear(self):
        from tests.base import OWNER

        before = self.snapshot()
        self.scope_a.disable_connection_and_take_credentials_ref(self.cid)
        with patch.object(self.svc, "_api", new=AsyncMock()) as api:
            for actor in (A, OWNER):
                for value in ("35", None):
                    with self.assertRaisesRegex(ValueError, "stale_preview"):
                        asyncio.run(self.svc.miniapp_item_cost_set(actor, "item", value))
            api.assert_not_awaited()
        self.assertEqual(self.snapshot(), before)

    def test_explicit_correction_preserves_item_specific_versioned_sale_and_clear(self):
        from datetime import timedelta
        from playerok.client import _deal_dict
        from playerok.listener import ingest_deal

        def live_sale(deal_key):
            dto = _deal_dict({"id": deal_key, "direction": "OUT", "status": "CONFIRMED",
                              "item": {"id": "item"}, "transaction": {"value": "80"},
                              "completedAt": self.now.isoformat()})
            ingest_deal(self.scope_a, dto)
            return self.scope_a.get_deal_by_playerok_id(deal_key).id

        self.scope_a.set_shop_sale_cost(A, "dummy-shop-A", 10)
        general = live_sale("general")
        self.assertEqual(self.scope_a.get_profit(general)["cost_price"], 10)
        self.now += timedelta(seconds=1)
        self.scope_a.set_catalog_item_cost_default("item", 18, 18, "RUB")
        specific = live_sale("specific")
        self.assertEqual(self.scope_a.get_profit(specific)["cost_price"], 18)
        self.now += timedelta(seconds=1)
        self.call("35")
        self.assertEqual(self.scope_a.get_profit(general)["cost_price"], 35)
        self.assertEqual(self.scope_a.get_profit(self.pk)["cost_price"], 35)
        self.assertEqual(self.scope_a.get_profit(specific)["cost_price"], 18)
        with self.db.tx(write=False) as c:
            rows = {row["deal_id"]: tuple(row)[1:] for row in c.execute(
                "SELECT deal_id,is_default,cost_version_id,cost_event_at FROM profit_records WHERE user_id=?",
                (self.scope_a.user_id,))}
        self.assertEqual(rows[general], (0, None, None))
        self.assertEqual(rows[specific][0], 0)
        self.assertIsNotNone(rows[specific][1])
        self.assertIsNotNone(rows[specific][2])
        self.now += timedelta(seconds=1)
        self.call(None)
        self.assertIsNone(self.scope_a.get_profit(live_sale("after-clear")))
        self.assertEqual(self.scope_a.get_profit(specific)["cost_price"], 18)

    def test_signed_http_entrypoint_rejects_stale_scope_and_valid_request_succeeds(self):
        from dataclasses import replace
        from aiohttp.test_utils import TestClient, TestServer
        from bot.miniapp.server import create_app
        from tests.test_miniapp_server import TOKEN, signed_init_data

        cfg = replace(self.config, telegram_bot_token=TOKEN)
        before = self.snapshot()

        async def read(_):
            self.scope_a.set_connection_status(self.cid, "active", "replacement-account")
            return {"id": "item"}

        async def scenario():
            self.client.get_item.side_effect = read
            async with TestClient(TestServer(create_app(cfg, self.svc))) as client:
                headers = {"Authorization": "tma " + signed_init_data(A),
                           "Origin": str(client.make_url("/").origin())}
                with patch.object(self.svc, "_api", new=AsyncMock(return_value=(self.ctx, self.cid, self.client))):
                    response = await client.patch("/api/items/item/cost", json={"cost_price": "35"}, headers=headers)
                    self.assertEqual(response.status, 400)
                    self.assertEqual(await response.json(), {"error": "invalid_request",
                                     "message": "Данные изменились или время истекло. Повторите проверку."})
                    self.assertEqual(self.snapshot(), before)
                    self.scope_a.set_connection_status(self.cid, "active", "dummy-shop-A")
                    self.client.get_item.side_effect = None
                    self.client.get_item.return_value = {"id": "item"}
                    response = await client.patch("/api/items/item/cost", json={"cost_price": "35"}, headers=headers)
                    self.assertEqual(response.status, 200)
                    self.assertTrue((await response.json())["success"])

        asyncio.run(scenario())
        self.assertEqual(self.scope_a.get_profit(self.pk)["cost_price"], 35)
        self.assertIsNone(self.scope_b.get_profit(self.other_pk))
        self.client.edit_item.assert_not_awaited()
