"""Local manual accounting dialog scope regressions (no Playerok calls)."""
import asyncio
from unittest.mock import patch

from database.models import Plan
from tests.base import A, B
from tests.test_bot_service import ServiceBase


class DealCostDialogScopeTests(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        self.first = self.connect_test_account(A, "cost-store-A")
        self.second = self.connect_test_account(A, "cost-store-B")
        self.other = self.connect_test_account(B, "other-owner")
        self.shop = self.repo.scope(self.scope(A).user_id, self.first)
        self.shop2 = self.shop.bind(self.second)
        self.foreign = self.repo.scope(self.scope(B).user_id, self.other)
        self.shop.set_active_connection(self.first)
        self.one = self.sale(self.shop, 100, "item-one")
        self.two = self.sale(self.shop2, 200, "item-two")
        self.three = self.sale(self.foreign, 300, "item-three")

    def sale(self, shop, price, item):
        shop.record_deal("same-deal-id", "CONFIRMED", item_name=item, item_id=item,
                         price=price, success_at="2026-11-30T12:00:00Z", historical=True,
                         amount_basis="net")
        return shop.get_deal_by_playerok_id("same-deal-id").id

    def submit(self, value):
        return asyncio.run(self.svc.dialog_input(A, value))

    def assert_no_costs(self):
        for shop, pk in ((self.shop, self.one), (self.shop2, self.two), (self.foreign, self.three)):
            self.assertIsNone(shop.get_profit(pk))

    def test_stale_dialog_after_switch_does_not_write_either_store(self):
        self.assertIn("Сколько", self.svc.cost_deal_start(A, str(self.one)).text)
        self.shop.set_active_connection(self.second)
        reply = self.submit("35")
        self.assertNotIn("✅", reply.text)
        self.assertEqual(reply.menu, ())
        self.assertFalse(self.svc.dialog_active(A))
        self.assert_no_costs()

    def test_button_from_wrong_store_or_owner_rejected(self):
        for pk in (self.two, self.three):
            self.assertNotIn("Сколько", self.svc.cost_deal_start(A, str(pk)).text)
            self.assertFalse(self.svc.dialog_active(A))
        self.assert_no_costs()

    def test_same_store_cost_and_next_action(self):
        self.assertIn("Цена продажи: 100 ₽", self.svc.cost_deal_start(A, str(self.one)).text)
        self.assertIn("должна быть числом", self.submit("NaN").text)
        self.assertTrue(self.svc.dialog_active(A))
        reply = self.submit("35")
        self.assertIn("Валовая прибыль: 65 ₽", reply.text)
        self.assertEqual(self.shop.get_profit(self.one)["cost_price"], 35)
        self.assertIsNone(self.shop2.get_profit(self.two))
        self.assertIsNone(self.foreign.get_profit(self.three))
        self.assertFalse(self.svc.dialog_active(A))
        self.assertEqual(reply.menu[0][1], f"m:profit:cost_item:{self.one}_35")

    def test_text_dialog_cannot_retarget_after_shop_switch(self):
        self.assertIn("Пришлите ID сделки", asyncio.run(self.svc.dialog_start(A, "cost")).text)
        self.shop.set_active_connection(self.second)
        reply = self.submit("same-deal-id")
        self.assertFalse(self.svc.dialog_active(A))
        self.assertNotIn("✅", reply.text)
        self.assertEqual(reply.menu, ())
        self.assert_no_costs()

    def test_text_dialog_reauth_and_pin_at_id_step(self):
        asyncio.run(self.svc.dialog_start(A, "cost"))
        self.assertIn("100", self.submit("same-deal-id").text)
        self.shop.set_active_connection(self.second)
        self.assertNotIn("✅", self.submit("35").text)
        self.assertFalse(self.svc.dialog_active(A))
        self.assert_no_costs()

    def test_disabled_connection_or_account_replaced_dialog_fail_closed(self):
        self.svc.cost_deal_start(A, str(self.one))
        self.shop.set_connection_status(self.first, "active", "replacement-account")
        self.assertNotIn("✅", self.submit("35").text)
        self.assertFalse(self.svc.dialog_active(A))
        self.shop.set_connection_status(self.first, "active", "cost-store-A")
        self.svc.cost_deal_start(A, str(self.one))
        self.shop.disable_connection_and_take_credentials_ref(self.first)
        self.assertNotIn("✅", self.submit("35").text)
        self.assertFalse(self.svc.dialog_active(A))
        self.assert_no_costs()

    def test_direct_command_uses_selected_shop_and_denies_stale_fallback(self):
        self.assertIn("Валовая прибыль: 65 ₽", self.svc.set_deal_cost(A, "same-deal-id", "35").text)
        self.assertIsNone(self.shop2.get_profit(self.two))
        self.shop.disable_connection_and_take_credentials_ref(self.first)
        reply = self.svc.set_deal_cost(A, "same-deal-id", "60")
        self.assertNotIn("✅", reply.text)
        self.assertIsNone(self.shop2.get_profit(self.two))
        self.shop.set_active_connection(self.second)
        self.assertIn("Валовая прибыль: 140 ₽", self.svc.set_deal_cost(A, "same-deal-id", "60").text)
        self.assertEqual(self.shop2.get_profit(self.two)["cost_price"], 60)
        self.assertIsNone(self.foreign.get_profit(self.three))

    def test_dialog_reauthorizes_after_subscription_downgrade(self):
        self.svc.cost_deal_start(A, str(self.one))
        self.repo.set_current_plan(self.shop.user_id, Plan.START)
        reply = self.submit("35")
        self.assertIn("🚫", reply.text)
        self.assertEqual(reply.menu, ())
        self.assertFalse(self.svc.dialog_active(A))
        self.assert_no_costs()

    def test_two_active_shops_without_selection_rejected_for_direct_and_dialog(self):
        self.shop.update_settings({"active_connection_id": None})
        self.assertNotIn("✅", self.svc.set_deal_cost(A, "same-deal-id", "35").text)
        self.assertNotIn("Сколько", self.svc.cost_deal_start(A, str(self.one)).text)
        self.assertFalse(self.svc.dialog_active(A))
        self.assert_no_costs()

    def test_switch_between_ref_lookup_and_write_transaction(self):
        from database.repository import UserScope

        self.svc.cost_deal_start(A, str(self.one))
        original = UserScope.set_manual_deal_profit

        def switch_then_commit(scope, *args):
            self.shop.set_active_connection(self.second)
            return original(scope, *args)

        with patch.object(UserScope, "set_manual_deal_profit", switch_then_commit):
            reply = self.submit("35")
        self.assertNotIn("✅", reply.text)
        self.assertEqual(reply.menu, ())
        self.assertFalse(self.svc.dialog_active(A))
        self.assert_no_costs()

    def test_grant_revoked_between_authorization_and_transaction(self):
        from database.repository import UserScope

        self.svc.cost_deal_start(A, str(self.one))
        original = UserScope.set_manual_deal_profit

        def revoke_then_commit(scope, *args):
            self.repo.set_current_plan(self.shop.user_id, Plan.START)
            return original(scope, *args)

        with patch.object(UserScope, "set_manual_deal_profit", revoke_then_commit):
            reply = self.submit("35")
        self.assertNotIn("✅", reply.text)
        self.assertFalse(self.svc.dialog_active(A))
        self.assert_no_costs()

    def test_operator_can_cost_but_revocation_in_write_gap_is_rejected(self):
        from database.repository import UserScope

        actor = 771315
        invite = self.shop.team_member_add(actor, "operator")
        self.accept_team_invite(actor, self.shop.user_id)
        self.assertIn("Сколько", self.svc.cost_deal_start(actor, str(self.one)).text)
        original = UserScope.set_manual_deal_profit

        def revoke_then_commit(scope, *args):
            self.shop.team_member_remove(invite["id"])
            return original(scope, *args)

        with patch.object(UserScope, "set_manual_deal_profit", revoke_then_commit):
            reply = asyncio.run(self.svc.dialog_input(actor, "35"))
        self.assertNotIn("✅", reply.text)
        self.assertFalse(self.svc.dialog_active(actor))
        self.assert_no_costs()
        self.shop.team_member_add(actor, "operator")
        self.accept_team_invite(actor, self.shop.user_id)
        self.assertIn("Сколько", self.svc.cost_deal_start(actor, str(self.one)).text)
        self.assertIn("✅", asyncio.run(self.svc.dialog_input(actor, "35")).text)
        self.assertEqual(self.shop.get_profit(self.one)["cost_price"], 35)

    def test_sale_identity_changes_between_prompt_and_submit(self):
        self.svc.cost_deal_start(A, str(self.one))
        with self.db.tx() as c:
            c.execute("UPDATE deals SET item_id='replaced-item' WHERE user_id=? AND id=?", (self.shop.user_id,self.one))
        self.assertNotIn("✅", self.submit("35").text)
        self.assertFalse(self.svc.dialog_active(A))
        self.assert_no_costs()


class DealCostLegacyLocalTests(ServiceBase):
    def test_exact_null_local_import_keeps_manual_cost_and_no_shop_bulk_action(self):
        self.give(A, Plan.PRO)
        legacy = self.scope(A)
        self.assertIsNone(legacy.connection_id)
        legacy.record_deal("legacy", "CONFIRMED", item_name="Local sale", item_id="legacy-item",
                           price=90, success_at="2026-11-30T12:00:00Z", historical=True,
                           amount_basis="net")
        pk = legacy.get_deal_by_playerok_id("legacy").id
        self.assertIn("Валовая прибыль: 60 ₽", self.svc.set_deal_cost(A, "legacy", "30").text)
        self.assertIn("Сколько", self.svc.cost_deal_start(A, str(pk)).text)
        reply = asyncio.run(self.svc.dialog_input(A, "40"))
        self.assertIn("Валовая прибыль: 50 ₽", reply.text)
        self.assertEqual(reply.menu, ())
        active = self.connect_test_account(A, "legacy-now-bound")
        scoped = legacy.bind(active)
        scoped.record_deal("legacy", "CONFIRMED", price=200, item_id="other",
                           success_at="2026-11-30T12:00:00Z", historical=True, amount_basis="net")
        other_pk = scoped.get_deal_by_playerok_id("legacy").id
        self.assertNotIn("Сколько", self.svc.cost_deal_start(A, str(pk)).text)
        self.assertIn("Валовая прибыль: 150 ₽", self.svc.set_deal_cost(A, "legacy", "50").text)
        scoped.disable_connection_and_take_credentials_ref(active)
        self.assertNotIn("✅", self.svc.set_deal_cost(A, "legacy", "60").text)
        self.assertEqual(legacy.get_profit(pk)["cost_price"], 40)
        self.assertEqual(scoped.get_profit(other_pk)["cost_price"], 50)
