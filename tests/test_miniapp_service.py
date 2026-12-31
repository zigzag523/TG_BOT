from __future__ import annotations

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from bot.service import BotService
from core.permissions import AccessDenied, Feature
from database.models import Plan


class _Scope:
    def current_subscription(self):
        return None

    def list_connections(self):
        return []

    def get_settings(self):
        return {"stats_visible": True, "stats_timezone": "Asia/Bishkek"}

    def trial_eligible(self):
        return False


class _Permissions:
    def __init__(self, ctx):
        self.ctx = ctx
        self.authorize_calls = []

    def authorize_basic(self, telegram_id):
        return self.ctx

    def authorize(self, telegram_id, feature):
        self.authorize_calls.append((telegram_id, feature))
        if feature == Feature.SALES_STATS:
            raise AccessDenied("feature_not_enabled", "Нет доступа")
        return self.ctx

    def allows(self, ctx, feature):
        # UI may show an entry, but this must never grant API data access.
        return True


class _Users:
    def register(self, telegram_id):
        return None


class _Repository:
    @staticmethod
    def clock():
        return datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


class TestMiniAppServiceAuthorization(unittest.TestCase):
    def test_dashboard_uses_authorize_for_sales_not_ui_allows(self):
        scope = _Scope()
        ctx = SimpleNamespace(
            scope=scope,
            plan=Plan.PRO,
            is_owner=False,
            enabled_features=frozenset({Feature.ITEMS_LIST}),
        )
        service = object.__new__(BotService)
        service.users = _Users()
        service.perms = _Permissions(ctx)
        service.repo = _Repository()
        service.config = SimpleNamespace(trial_days=0)

        result = service.miniapp_dashboard(telegram_id=456)

        self.assertIsNone(result["sales"])
        self.assertIn((456, Feature.SALES_STATS), service.perms.authorize_calls)
        self.assertEqual(result["connections"], [])
        self.assertFalse(result["wallet_history_available"])

    def test_wallet_navigation_requires_sales_authorization_and_operator_or_owner_role(self):
        scope = _Scope()
        scope.get_settings = lambda: {"stats_visible": False, "stats_timezone": "Asia/Bishkek"}
        ctx = SimpleNamespace(
            scope=scope, plan=Plan.PRO, is_owner=False, enabled_features=frozenset({Feature.SALES_STATS}),
            team_role="operator",
        )

        class AllowedPermissions(_Permissions):
            def authorize(self, telegram_id, feature):
                self.authorize_calls.append((telegram_id, feature))
                return self.ctx

        service = object.__new__(BotService)
        service.users = _Users()
        service.perms = AllowedPermissions(ctx)
        service.repo = _Repository()
        service.config = SimpleNamespace(trial_days=0)
        result = service.miniapp_dashboard(456)
        self.assertTrue(result["wallet_history_available"])

        ctx.team_role = "analyst"
        result = service.miniapp_dashboard(456)
        self.assertFalse(result["wallet_history_available"])

    def test_dashboard_uses_all_time_deal_totals(self):
        scope = _Scope()
        scope.all_time_sales_summary = lambda: (84, 12500.0, 2, 3)
        scope.active_summary = lambda: (4, 900.0, 1)
        ctx = SimpleNamespace(
            scope=scope, plan=Plan.PRO, is_owner=False,
            enabled_features=frozenset({Feature.ITEMS_LIST, Feature.SALES_STATS}),
        )

        class AllowedPermissions(_Permissions):
            def authorize(self, telegram_id, feature):
                self.authorize_calls.append((telegram_id, feature))
                return self.ctx

        service = object.__new__(BotService)
        service.users = _Users()
        service.perms = AllowedPermissions(ctx)
        service.repo = _Repository()
        service.config = SimpleNamespace(trial_days=0)

        result = service.miniapp_dashboard(456)

        self.assertEqual(result["sales"]["period"], "all_time")
        self.assertIsNone(result["sales"]["period_days"])
        self.assertEqual(result["sales"]["confirmed_count"], 84)
        self.assertEqual(result["sales"]["revenue"], 12500.0)
        self.assertEqual(result["sales"]["unknown_date_count"], 3)

    def test_optional_feature_context_returns_none_on_authorization_denial(self):
        ctx = object()
        service = object.__new__(BotService)
        service.perms = _Permissions(ctx)

        result = service._optional_feature_context(telegram_id=123, feature=Feature.PROFIT)

        # This fake rejects only SALES_STATS, so PROFIT is authorized.
        self.assertIs(result, ctx)

        service.perms.authorize = lambda telegram_id, feature: (_ for _ in ()).throw(
            AccessDenied("feature_not_enabled", "Нет доступа")
        )
        self.assertIsNone(service._optional_feature_context(123, Feature.PROFIT))


if __name__ == "__main__":
    unittest.main()


class TestMiniAppListingTemplateOptions(unittest.IsolatedAsyncioTestCase):
    async def test_selected_category_options_are_validated_and_embedded_in_template(self):
        import json
        from io import BytesIO
        from unittest.mock import AsyncMock
        import openpyxl

        place_a = {"id": "place-a", "group": "Плейс", "label": "Brookhaven",
                   "type": "SELECTOR", "field": "place", "value": "brookhaven", "multiple": False}
        place_b = {"id": "place-b", "group": "Плейс", "label": "Blox Fruits",
                   "type": "SELECTOR", "field": "place", "value": "blox-fruits", "multiple": False}
        single_region = {"id": "region-global", "group": "Регион", "label": "Global",
                         "type": "SELECTOR", "field": "region", "value": "global", "multiple": False}
        client = SimpleNamespace(
            get_catalog_game=AsyncMock(return_value={
                "id": "roblox", "name": "Roblox", "categories": [{"id": "cat", "name": "Game Pass"}],
            }),
            get_catalog_obtaining_types=AsyncMock(return_value=[{"id": "obt", "name": "Продажа"}]),
            get_catalog_category=AsyncMock(return_value={"options": [place_a, place_b, single_region]}),
            get_catalog_data_fields=AsyncMock(return_value=[]),
        )
        service = object.__new__(BotService)
        service._api = AsyncMock(return_value=(None, 1, client))

        payload = await service.miniapp_listing_template(
            777, "create", "roblox", "cat", "obt", ["place-b"],
        )
        workbook = openpyxl.load_workbook(BytesIO(payload), data_only=True)
        setup = {key: value for key, value in workbook["_PA_SETUP"].iter_rows(
            min_row=2, max_col=2, values_only=True) if key}
        options = json.loads(setup["options_json"])

        self.assertEqual([row["id"] for row in options], ["place-b", "region-global"])
        self.assertEqual(options[0]["value"], "blox-fruits")
        self.assertEqual(options[1]["value"], "global")

    async def test_template_includes_required_item_data_fields(self):
        import json
        from io import BytesIO
        from unittest.mock import AsyncMock
        import openpyxl

        region = {"id": "region-id", "label": "Регион аккаунта", "type": "ITEM_DATA",
                  "input_type": "INPUT", "copyable": False, "hidden": False, "required": True}
        client = SimpleNamespace(
            get_catalog_game=AsyncMock(return_value={
                "id": "game", "name": "Game", "categories": [{"id": "cat", "name": "Category"}],
            }),
            get_catalog_obtaining_types=AsyncMock(return_value=[{"id": "obt", "name": "Продажа"}]),
            get_catalog_category=AsyncMock(return_value={"options": []}),
            get_catalog_data_fields=AsyncMock(return_value=[region]),
        )
        service = object.__new__(BotService)
        service._api = AsyncMock(return_value=(None, 1, client))

        payload = await service.miniapp_listing_template(
            777, "create", "game", "cat", "obt", [], {"region-id": "secret-login:secret-password"},
        )
        workbook = openpyxl.load_workbook(BytesIO(payload), data_only=True)
        setup = {key: value for key, value in workbook["_PA_SETUP"].iter_rows(
            min_row=2, max_col=2, values_only=True) if key}
        fields = json.loads(setup["data_fields_json"])
        self.assertEqual(fields[0]["id"], "region-id")
        # The template is handed out via a capability URL fetched without initData:
        # seller-entered ITEM_DATA values must never be embedded in the file.
        self.assertEqual(fields[0]["value"], "")
        self.assertNotIn("secret-login", json.dumps(setup))
        self.assertNotIn("secret-password", json.dumps(setup))
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows(values_only=True):
                self.assertNotIn("secret-login:secret-password", row)

        blank_payload = await service.miniapp_listing_template(777, "create", "game", "cat", "obt", [], {})
        blank_workbook = openpyxl.load_workbook(BytesIO(blank_payload), data_only=True)
        blank_setup = {key: value for key, value in blank_workbook["_PA_SETUP"].iter_rows(
            min_row=2, max_col=2, values_only=True) if key}
        self.assertEqual(json.loads(blank_setup["data_fields_json"]), fields)

    async def test_template_rejects_unknown_category_option_id(self):
        from unittest.mock import AsyncMock

        client = SimpleNamespace(
            get_catalog_game=AsyncMock(return_value={
                "id": "roblox", "name": "Roblox", "categories": [{"id": "cat", "name": "Game Pass"}],
            }),
            get_catalog_obtaining_types=AsyncMock(return_value=[{"id": "obt", "name": "Продажа"}]),
            get_catalog_category=AsyncMock(return_value={"options": [
                {"id": "place-a", "group": "Плейс", "label": "Brookhaven",
                 "type": "SELECTOR", "field": "place", "value": "brookhaven", "multiple": False},
                {"id": "place-b", "group": "Плейс", "label": "Blox Fruits",
                 "type": "SELECTOR", "field": "place", "value": "blox-fruits", "multiple": False},
            ]}),
            get_catalog_data_fields=AsyncMock(return_value=[]),
        )
        service = object.__new__(BotService)
        service._api = AsyncMock(return_value=(None, 1, client))

        with self.assertRaisesRegex(ValueError, "устарели"):
            await service.miniapp_listing_template(777, "create", "roblox", "cat", "obt", ["fake-place"])
