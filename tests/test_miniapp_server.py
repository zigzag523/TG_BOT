from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import unittest
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from openpyxl import load_workbook

from bot.miniapp.server import MiniAppJobManager, create_app
from config import Config
from core.listing_safety import ListingPolicyError
from modules.excel import build_import_template_workbook


TOKEN = "123456789:unit-test-token-not-real"


def signed_init_data(user_id: int = 777, auth_date: int | None = None) -> str:
    fields = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "user": json.dumps({"id": user_id, "first_name": "Mini App"}, separators=(",", ":")),
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class FakeService:
    def __init__(self):
        self.calls = []

    def miniapp_dashboard(self, telegram_id: int):
        self.calls.append(("dashboard", telegram_id))
        return {"plan": "PRO", "features": ["items_list"], "connections": []}

    async def miniapp_operations(self, telegram_id: int):
        self.calls.append(("operations", telegram_id))
        return {"snapshot": {"price_pending": 2}, "incidents": [], "history": [], "generated_at": "2026-12-11T00:00:00Z"}

    async def miniapp_items(self, telegram_id: int, *, status: str = "ALL", page: int = 1):
        self.calls.append(("items", telegram_id, status, page))
        return {"items": [], "page": page, "status": status}

    async def miniapp_cached_items(self, telegram_id, *, query, connection_id):
        self.calls.append(("cached_items", telegram_id, query, connection_id))
        return {"items": [], "coverage": "unknown", "connection_id": connection_id}

    async def miniapp_listing_catalog_obtaining(self, telegram_id: int, category_id: str, mode: str = "create"):
        self.calls.append(("listing_obtaining", telegram_id, category_id, mode))
        return []

    async def miniapp_listing_catalog_options(self, telegram_id: int, category_id: str, mode: str = "create"):
        self.calls.append(("listing_options", telegram_id, category_id, mode))
        return {"items": [{"id": "place-1", "group": "Плейс", "label": "Brookhaven",
                            "type": "SELECTOR", "field": "place", "value": "brookhaven",
                            "multiple": False}]}

    async def miniapp_listing_catalog_data_fields(
        self, telegram_id: int, category_id: str, obtaining_id: str, mode: str = "create",
    ):
        self.calls.append(("listing_data_fields", telegram_id, category_id, obtaining_id, mode))
        return {"items": [{"id": "region-1", "label": "Регион аккаунта", "required": True}]}

    async def miniapp_analytics(self, telegram_id: int):
        self.calls.append(("analytics", telegram_id))
        return {"items_count": 0, "top_items": []}

    async def miniapp_financials(self, telegram_id: int, period_days: int):
        self.calls.append(("finance", telegram_id, period_days))
        return {"period_days": period_days, "sales": None, "profit": None}

    async def miniapp_buyers(self, telegram_id: int, *, limit: int = 50, offset: int = 0, sort: str = "spent"):
        self.calls.append(("buyers", telegram_id, limit, offset, sort))
        return {"items": [], "count": 0, "total": 0, "limit": limit,
                "offset": offset, "has_more": False, "backfilled": 0}

    async def miniapp_accounts_analytics(self, telegram_id: int, days: int):
        self.calls.append(("accounts_analytics", telegram_id, days))
        return {"accounts": [], "aggregate": {"revenue": 0}}

    async def miniapp_card_review(self, telegram_id: int, item_id: str):
        self.calls.append(("card_review", telegram_id, item_id))
        return {"item_id": item_id, "score": 80, "issues": []}

    async def miniapp_card_draft_preview(self, telegram_id: int, item_id: str, seller_facts: str):
        self.calls.append(("card_draft_preview", telegram_id, item_id, seller_facts))
        return {"confirmation_token": "a" * 24, "draft": seller_facts}

    async def miniapp_card_draft_confirm(self, telegram_id: int, token: str):
        self.calls.append(("card_draft_confirm", telegram_id, token))
        return {"status": "updated", "message": "ok"}

    async def miniapp_auto_reply_config(self, telegram_id: int):
        self.calls.append(("auto_reply_config", telegram_id))
        return {"rules": []}

    async def miniapp_auto_reply_add(self, telegram_id: int, contains: str, reply: str, match_type: str):
        self.calls.append(("auto_reply_add", telegram_id, contains, reply, match_type))
        return {"success": True}

    async def miniapp_auto_reply_toggle(self, telegram_id: int, enabled: bool):
        self.calls.append(("auto_reply_toggle", telegram_id, enabled))
        return {"enabled": enabled}

    async def miniapp_auto_reply_rule_toggle(self, telegram_id: int, index: int, enabled: bool):
        self.calls.append(("auto_reply_rule_toggle", telegram_id, index, enabled))
        return {"success": True}

    async def miniapp_auto_reply_remove(self, telegram_id: int, index: int):
        self.calls.append(("auto_reply_remove", telegram_id, index))
        return {"success": True}

    async def miniapp_auto_reply_settings(self, telegram_id: int, payload: dict):
        self.calls.append(("auto_reply_settings", telegram_id, payload))
        return {"success": True}

    async def miniapp_competitor_own_items(self, telegram_id: int, query: str):
        self.calls.append(("competitor_own_items", telegram_id, query))
        return {"items": [{"id": "own-1", "name": "My item"}], "count": 1, "source": "cache"}

    async def miniapp_competitor_apply_batch(self, telegram_id: int, watch_ids: list[int]):
        self.calls.append(("competitor_apply_batch", telegram_id, watch_ids))
        return {"success": True, "message": "queued"}

    async def miniapp_listing_template(self, telegram_id: int, mode: str, game_id: str = "",
                                       category_id: str = "", obtaining_id: str = "", option_ids=None,
                                       data_fields=None):
        self.calls.append(("listing_template", telegram_id, mode, game_id, category_id, obtaining_id,
                           option_ids or [], data_fields or {}))
        return b"xlsx"

    async def miniapp_listing_prepare(self, telegram_id: int, mode: str, payload: bytes):
        self.calls.append(("listing_prepare", telegram_id, mode, len(payload)))
        return {"ready": True, "count": 1, "confirmation_token": "0123456789abcdef"}

    async def miniapp_listing_confirm(self, telegram_id: int, token: str):
        self.calls.append(("listing_confirm", telegram_id, token))
        return {"success": True, "message": "confirmed"}

    async def miniapp_listing_cancel(self, telegram_id: int, token: str):
        self.calls.append(("listing_cancel", telegram_id, token))
        return {"success": True, "message": "cancelled"}

    async def miniapp_excel_listing_confirm(self, telegram_id: int, token: str):
        self.calls.append(("excel_listing_confirm", telegram_id, token))
        return {"success": True, "message": "excel_confirmed"}

    async def miniapp_excel_listing_cancel(self, telegram_id: int, token: str):
        self.calls.append(("excel_listing_cancel", telegram_id, token))
        return {"success": True, "message": "excel_cancelled"}

    async def miniapp_buyer_profile_update(self, telegram_id: int, buyer_id: str, payload: dict):
        self.calls.append(("buyer_update", telegram_id, buyer_id, payload))
        return {"buyer_id": buyer_id, **payload}

    async def miniapp_seller_account(self, telegram_id: int):
        self.calls.append(("seller_account", telegram_id))
        return {"account": {"username": "seller"}, "balance": {"available": "100"}}

    async def miniapp_seller_reviews(self, telegram_id: int, cursor=None):
        self.calls.append(("seller_reviews", telegram_id, cursor))
        return {"items": [], "has_next": False, "end_cursor": None, "total": 0}

    async def miniapp_seller_transactions(self, telegram_id: int, cursor=None):
        self.calls.append(("seller_transactions", telegram_id, cursor))
        return {"items": [], "has_next": False, "end_cursor": None, "total": 0}

    async def miniapp_promotion_options(self, telegram_id: int, item_id: str):
        self.calls.append(("promotion_options", telegram_id, item_id))
        return {"item_id": item_id, "options": [], "purchase_available": False}

    async def miniapp_deal_problem_templates(self, telegram_id: int, deal_id: str):
        self.calls.append(("deal_problem_templates", telegram_id, deal_id))
        return {"deal_id": deal_id, "items": [{"id": "problem-1"}], "template_group": "active"}

    async def miniapp_report_deal_problem(self, telegram_id: int, deal_id: str, description: str,
                                          problem_type_id: str, request_id: str):
        self.calls.append(("deal_problem_report", telegram_id, deal_id, description, problem_type_id, request_id))
        return {"status": "submitted", "message": "submitted"}

    async def miniapp_promotion_preview(self, telegram_id: int, item_id: str, status_id: str):
        self.calls.append(("promotion_preview", telegram_id, item_id, status_id))
        return {"ready": True, "item_id": item_id, "price": "25", "confirmation_token": "f" * 32}

    async def miniapp_promotion_purchase(self, telegram_id: int, item_id: str, token: str, request_id: str):
        self.calls.append(("promotion_purchase", telegram_id, item_id, token, request_id))
        return {"status": "confirmed", "message": "Promotion confirmed."}

    async def miniapp_chat_send_image(self, telegram_id: int, chat_id: str, image_bytes: bytes,
                                      mime_type: str, text: str, request_id: str):
        self.calls.append(("chat_send_image", telegram_id, chat_id, image_bytes, mime_type, text, request_id))
        return {"status": "sent", "message": "image sent"}

    async def miniapp_chats(self, telegram_id: int, cursor=None):
        self.calls.append(("chats", telegram_id, cursor))
        return {"items": [{"id": "chat-a"}], "unread_chats": 1, "has_next": False}

    async def miniapp_chat_detail(self, telegram_id: int, chat_id: str):
        self.calls.append(("chat_detail", telegram_id, chat_id))
        return {"id": chat_id, "messages": [], "messages_available": False}

    async def miniapp_chat_send(self, telegram_id: int, chat_id: str, text: str, request_id: str):
        self.calls.append(("chat_send", telegram_id, chat_id, text, request_id))
        return {"status": "sent", "message": "sent"}

    async def miniapp_chat_mark_read(self, telegram_id: int, chat_id: str):
        self.calls.append(("chat_mark_read", telegram_id, chat_id))
        return {"confirmed": True}

    async def miniapp_chat_mark_all_read(self, telegram_id: int, *, confirm: bool, limit: int = 100):
        self.calls.append(("chat_mark_all_read", telegram_id, confirm, limit))
        return {"marked": 3, "failed": 0, "unread_left": 0}

    async def miniapp_compliance_review(self, telegram_id: int, *, kind: str, text: str):
        self.calls.append(("compliance_review", telegram_id, kind, text))
        return {"kind": kind, "score": 100, "blocking": False, "findings": []}

    async def miniapp_premium_estimate(self, telegram_id: int, payload: dict):
        self.calls.append(("premium_estimate", telegram_id, payload))
        return {"available": True, "estimated_cost": 50, "break_even_sales": 1}

    async def miniapp_deal_deadlines(self, telegram_id: int):
        self.calls.append(("deal_deadlines", telegram_id))
        return {"items": [], "verified": 0}

    async def miniapp_sales_heatmap(self, telegram_id: int, days: int):
        self.calls.append(("sales_heatmap", telegram_id, days))
        return {"days": days, "sales_count": 0, "hours": [], "weekdays": []}

    async def miniapp_seller_intelligence(self, telegram_id: int, connection_id: int):
        self.calls.append(("seller_intelligence", telegram_id, connection_id))
        return {"forecast": {"available": False}, "insights": [], "engine": "rules_v1"}

    async def miniapp_bulk_preview(self, telegram_id: int, item_ids: list[str], field: str, value: str):
        self.calls.append(("bulk_preview", telegram_id, item_ids, field, value))
        return {"ready": True, "preview": "Preview", "confirmation_token": "0123456789abcdef"}

    async def miniapp_bulk_confirm(self, telegram_id: int, token: str):
        self.calls.append(("bulk_confirm", telegram_id, token))
        return {"success": True, "message": "done"}

    async def miniapp_bulk_promotion_preview(self, telegram_id: int, item_ids: list[str]):
        self.calls.append(("bulk_promotion_preview", telegram_id, item_ids))
        return {"ready": True, "confirmation_token": "a" * 32, "count": len(item_ids),
                "available_balance": "100", "options": [{"id": "premium", "name": "Premium",
                "total_price": "30", "items": []}]}

    async def miniapp_bulk_promotion_confirm(self, telegram_id: int, token: str, status_id: str, request_id: str):
        self.calls.append(("bulk_promotion_confirm", telegram_id, token, status_id, request_id))
        return {"status": "confirmed", "succeeded": 2}

    def miniapp_switch_connection(self, telegram_id: int, connection_id: int):
        self.calls.append(("switch_connection", telegram_id, connection_id))
        return {"active_connection_id": connection_id}

    async def miniapp_delivery_state(self, telegram_id: int):
        self.calls.append(("delivery_state", telegram_id))
        return {"templates": [], "attention": []}

    async def miniapp_delivery_save_template(self, telegram_id: int, item_id: str, payload: str):
        self.calls.append(("delivery_save", telegram_id, item_id, payload))
        return {"saved": True}

    async def miniapp_delivery_toggle_template(self, telegram_id: int, item_id: str, enabled: bool):
        self.calls.append(("delivery_toggle", telegram_id, item_id, enabled))
        return {"changed": True}

    async def miniapp_delivery_set_limit(self, telegram_id: int, item_id: str, left):
        self.calls.append(("delivery_stock", telegram_id, item_id, left))
        return {"changed": True}

    async def miniapp_delivery_remove_template(self, telegram_id: int, item_id: str):
        self.calls.append(("delivery_remove", telegram_id, item_id))
        return {"removed": True}

    async def miniapp_delivery_stock_import(self, telegram_id: int, item_id: str, entries: str, connection_id: int):
        self.calls.append(("delivery_stock_import", telegram_id, item_id, len(entries), connection_id))
        return {"saved": True, "added": len([x for x in entries.splitlines() if x.strip()])}

    async def miniapp_delivery_stock_remove(self, telegram_id: int, stock_id: int):
        self.calls.append(("delivery_stock_remove", telegram_id, stock_id))
        return {"removed": True}

    async def miniapp_delivery_stock_clear(self, telegram_id: int, item_id: str):
        self.calls.append(("delivery_stock_clear", telegram_id, item_id))
        return {"removed": 3}

    async def miniapp_set_price(self, telegram_id: int, item_id: str, price):
        self.calls.append(("price", telegram_id, item_id, price))
        return {"change_id": 17, "status": "queued"}

    def miniapp_price_queue(self, telegram_id: int):
        self.calls.append(("price_queue", telegram_id))
        return {"items": []}

    async def miniapp_relist_preview(self, telegram_id: int):
        self.calls.append(("relist_preview", telegram_id))
        return {"confirmation_token": "token-for-tests-that-is-long-enough", "found": 1}

    async def miniapp_relist_run(self, telegram_id: int, confirmation_token: str):
        self.calls.append(("relist_run", telegram_id, confirmation_token))
        return {"success": True, "verified": ["Test item"], "failed": []}

    async def miniapp_recreate_preview(self, telegram_id: int):
        self.calls.append(("recreate_preview", telegram_id))
        return {"can_confirm": False, "confirmation_token": "", "message": "Preview"}

    async def miniapp_recreate_confirm(self, telegram_id: int, confirmation_token: str):
        self.calls.append(("recreate_confirm", telegram_id, confirmation_token))
        return {"success": True, "message": "Completed"}

    def miniapp_recreate_cancel(self, telegram_id: int):
        self.calls.append(("recreate_cancel", telegram_id))
        return {"message": "Cancelled"}

    async def miniapp_automations(self, telegram_id: int):
        self.calls.append(("automations", telegram_id))
        return {"items": [], "available": True}

    async def miniapp_create_automation(self, telegram_id: int, task_type: str, settings: dict):
        self.calls.append(("automation_create", telegram_id, task_type, settings))
        return {"id": 10, "type": task_type, "enabled": True}

    async def miniapp_change_automation(self, telegram_id: int, task_id: int, *, enabled=None, delete=False):
        self.calls.append(("automation_change", telegram_id, task_id, enabled, delete))
        return {"changed": True}

    def miniapp_plugins(self, telegram_id: int):
        self.calls.append(("plugins", telegram_id))
        return {"plugins": [{"key": "kosell_rentals", "connected": False}]}

    async def miniapp_plugin_kosell_operation_retry(self, telegram_id: int, operation_key: str):
        self.calls.append(("plugin_operation_retry", telegram_id, operation_key))
        return {"rental_uid": "r-1", "status": "succeeded"}

    async def miniapp_plugin_kosell_mappings(self, telegram_id: int):
        self.calls.append(("plugin_mappings", telegram_id))
        return {"mappings": [], "fulfillments": []}

    async def miniapp_plugin_kosell_mapping_add(self, telegram_id: int, payload: dict):
        self.calls.append(("plugin_mapping_add", telegram_id, payload))
        return {"id": 1, **payload, "enabled": 1}

    def miniapp_plugin_kosell_mapping_remove(self, telegram_id: int, item_id: str):
        self.calls.append(("plugin_mapping_remove", telegram_id, item_id))
        return {"removed": True}

    async def miniapp_plugin_kosell_offline_buyers(self, telegram_id: int, search: str = "", before=None):
        self.calls.append(("kosell_offline_buyers", telegram_id, search, before))
        return {"buyers": [{"buyer_ref": "po_opaque", "issues_count": 1}], "next_cursor": None}

    async def miniapp_plugin_kosell_offline_account(self, telegram_id: int, product_id: int, buyer_ref: str):
        self.calls.append(("kosell_offline_account", telegram_id, product_id, buyer_ref))
        return {"account": {"login": "private-login", "password": "private-password"}}

    async def miniapp_plugin_kosell_offline_library(self, telegram_id: int, buyer_ref=None):
        self.calls.append(("kosell_offline_library", telegram_id, buyer_ref))
        return {"items": []}

    async def miniapp_plugin_kosell_connect(self, telegram_id: int, api_key: str):
        self.calls.append(("plugin_connect", telegram_id, "<redacted>"))
        return {"connected": True}

    async def miniapp_notification_settings(self, telegram_id: int):
        self.calls.append(("notification_settings", telegram_id))
        return {"modes": {"sales": "sound", "refunds": "sound"}, "radar_available": True, "radar_enabled": True,
                "digest_available": True, "digest_enabled": False, "digest_hour": 9,
                "digest_minute": 0, "timezone": "Asia/Bishkek"}

    async def miniapp_update_notification_settings(self, telegram_id: int, payload: dict):
        self.calls.append(("notification_update", telegram_id, payload))
        return {"saved": True}

    async def miniapp_send_test_notification(self, telegram_id: int):
        self.calls.append(("notification_test", telegram_id))
        return {"sent": True}

    async def miniapp_diagnostics(self, telegram_id: int):
        self.calls.append(("diagnostics", telegram_id))
        return {"checks": [{"key": "connection", "status": "ok"}]}

    async def miniapp_check_playerok_connection(self, telegram_id: int):
        self.calls.append(("connection_check", telegram_id))
        return {"ok": True, "latency_ms": 25, "message": "ok"}

    async def miniapp_listing_rules(self, telegram_id: int):
        self.calls.append(("listing_rules", telegram_id))
        return {"items": []}

    async def miniapp_listing_preview(self, telegram_id: int, payload: dict):
        self.calls.append(("listing_preview", telegram_id, payload))
        return {"can_confirm": False, "sample_names": ["Example"]}

    async def miniapp_listing_confirm(self, telegram_id: int, confirmation_token: str):
        self.calls.append(("listing_confirm", telegram_id, confirmation_token))
        raise ListingPolicyError()

    async def miniapp_change_listing_rule(self, telegram_id: int, task_id: int, action: str):
        self.calls.append(("listing_change", telegram_id, task_id, action))
        return {"changed": True}


class TestMiniAppServer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = Config(
            db_path=":memory:", owner_telegram_id=1, license_pepper="p" * 32,
            telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600,
        )
        self.service = FakeService()
        self.client = TestClient(TestServer(create_app(self.config, self.service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_static_app_is_served_without_auth(self):
        response = await self.client.get("/")
        self.assertEqual(response.status, 200)
        body = await response.text()
        self.assertIn("Рабочее пространство продавца", body)
        self.assertIn('id="theme-toggle"', body)
        self.assertIn('id="studio-period-dialog"', body)
        self.assertIn('class="desktop-sidebar"', body)
        self.assertIn('aria-label="Основная навигация"', body)
        self.assertIn('data-view="delivery"', body)
        self.assertIn('data-view="plugins"', body)
        self.assertIn('id="more-backdrop"', body)
        self.assertIn("styles.css?v=316", body)
        self.assertIn('type="module" src="/static/app.js?v=326"', body)
        self.assertIn("app.js?v=326", body)
        self.assertIn('data-view="wallet"', body)
        self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")

    async def test_es_modules_are_served_as_javascript(self):
        for path in ("/static/app.js", "/static/js/core.js", "/static/js/screens/items.js",
                     "/static/js/studio.js", "/static/js/theme-init.js", "/static/js/display-prefs.js",
                     "/static/js/screens/operations.js", "/static/js/workflow-preview.js"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200, path)
            self.assertIn("javascript", response.headers.get("Content-Type", ""), path)
        body = await (await self.client.get("/static/js/core.js")).text()
        self.assertIn("export const state", body)
        entry = await (await self.client.get("/static/app.js")).text()
        operations = await (await self.client.get("/static/js/screens/operations.js")).text()
        self.assertIn("screens/operations.js?v=266", entry)
        self.assertIn("workflow-preview.js?v=266", operations)

    async def test_workspace_navigation_covers_every_rendered_section(self):
        static_dir = Path(__file__).resolve().parents[1] / "bot" / "miniapp" / "static"
        html = (static_dir / "index.html").read_text(encoding="utf-8")
        css = (static_dir / "styles.css").read_text(encoding="utf-8")
        js = "\n".join(path.read_text(encoding="utf-8")
                        for path in sorted(static_dir.rglob("*.js")))
        self.assertIn("const timestamp = (value)", js)
        self.assertIn("error.status = response.status", js)
        self.assertIn("/api/analytics/jobs", js)
        self.assertIn("waitForAnalyticsJob", js)
        self.assertIn("isTransientHttpError(error)", js)
        self.assertIn("<details id=\"kosell-panel\"", js)
        expected = {"home", "items", "operations", "delivery", "analytics", "tools", "wallet", "crm", "competitors", "plugins", "account"}
        declared = {"home", "items", "operations", "delivery", "analytics", "tools", "wallet", "crm", "competitors", "plugins", "account"}
        for name in expected:
            self.assertIn(f'data-view="{name}"', html)
        for renderer in ("renderHome", "renderItems", "renderOperations", "renderDelivery", "renderAnalytics", "renderTools", "renderWallet", "renderCrm", "renderCompetitors", "renderPlugins", "renderAccount"):
            self.assertIn(f"function {renderer}(", js)
        self.assertIn("new Set([" + ", ".join(f'"{name}"' for name in ["home", "items", "operations", "delivery", "analytics", "tools", "wallet", "crm", "competitors", "plugins", "account"]) + "])", js)
        self.assertIn('aria-controls="more-menu"', html)
        self.assertIn('id="more-backdrop"', html)
        self.assertIn(".bottom-nav {", css)
        self.assertIn("@media (max-width: 760px)", css)
        self.assertIn(".desktop-sidebar { display: none; }", css)

    async def test_competitor_own_item_search_uses_authenticated_identity(self):
        headers = {"Authorization": "tma " + signed_init_data()}
        response = await self.client.get("/api/competitors/own-items?q=My%20item&telegram_id=999", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["items"][0]["id"], "own-1")
        self.assertIn(("competitor_own_items", 777, "My item"), self.service.calls)

    async def test_api_rejects_missing_telegram_init_data(self):
        response = await self.client.get("/api/bootstrap")
        self.assertEqual(response.status, 401)
        self.assertEqual((await response.json())["error"], "telegram_auth_required")
        self.assertEqual(response.headers.get("Cache-Control"), "no-store, private")
        self.assertIn("Content-Security-Policy", response.headers)

    async def test_analyst_cannot_mutate_any_miniapp_resource(self):
        self.service.perms = type("Permissions", (), {
            "team_role_for": staticmethod(lambda _telegram_id: "analyst")
        })()
        response = await self.client.post(
            "/api/auto-replies", json={}, headers={"Authorization": "tma " + signed_init_data()}
        )
        self.assertEqual(response.status, 403)
        self.assertEqual((await response.json())["error"], "team_role_read_only")

    async def test_analyst_can_start_read_only_analytics_job(self):
        self.service.perms = type("Permissions", (), {
            "team_role_for": staticmethod(lambda _telegram_id: "analyst")
        })()
        headers = {"Authorization": "tma " + signed_init_data(),
                   "Origin": str(self.client.make_url("/").origin())}
        response = await self.client.post("/api/analytics/jobs", headers=headers, json={})
        self.assertEqual(response.status, 202)
        started = await response.json()
        for _ in range(20):
            await asyncio.sleep(0.01)
            payload = await (await self.client.get(
                f"/api/jobs/{started['job_id']}",
                headers={"Authorization": "tma " + signed_init_data()},
            )).json()
            if payload["status"] != "running":
                break
        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(self.service.calls[-1], ("analytics", 777))

    async def test_team_role_lookup_failure_fails_closed_for_mutations(self):
        def fail_lookup(_telegram_id):
            raise RuntimeError("database unavailable")
        self.service.perms = type("Permissions", (), {
            "team_role_for": staticmethod(fail_lookup)
        })()
        response = await self.client.post(
            "/api/auto-replies", json={}, headers={"Authorization": "tma " + signed_init_data()}
        )
        self.assertEqual(response.status, 503)
        self.assertEqual((await response.json())["error"], "team_access_unavailable")

    async def test_listing_catalog_options_uses_verified_identity_and_returns_place_choices(self):
        response = await self.client.get(
            "/api/listing-catalog/categories/category-1/options?mode=create&telegram_id=999999",
            headers={"Authorization": "tma " + signed_init_data()},
        )
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["items"][0]["group"], "Плейс")
        self.assertEqual(self.service.calls[-1], ("listing_options", 777, "category-1", "create"))

    async def test_listing_catalog_data_fields_uses_verified_identity(self):
        response = await self.client.get(
            "/api/listing-catalog/categories/category-1/data-fields?obtaining_id=obtaining-1&mode=create",
            headers={"Authorization": "tma " + signed_init_data()},
        )
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["items"][0]["label"], "Регион аккаунта")
        self.assertEqual(self.service.calls[-1],
                         ("listing_data_fields", 777, "category-1", "obtaining-1", "create"))

    async def test_playerok_forbidden_is_returned_as_403_not_generic_502(self):
        from core.connections import ClientForbidden

        async def forbidden(_telegram_id, _category_id, mode="create"):
            raise ClientForbidden("403")

        self.service.miniapp_listing_catalog_obtaining = forbidden
        response = await self.client.get(
            "/api/listing-catalog/categories/category-1/obtaining",
            headers={"Authorization": "tma " + signed_init_data()},
        )
        self.assertEqual(response.status, 403)
        self.assertEqual((await response.json())["error"], "playerok_obtaining_types_forbidden")

    async def test_api_uses_only_verified_telegram_id(self):
        response = await self.client.get(
            "/api/bootstrap?telegram_id=999999",
            headers={"Authorization": "tma " + signed_init_data()},
        )
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertEqual(body["user"]["first_name"], "Mini App")
        self.assertEqual(self.service.calls, [("dashboard", 777)])

    async def test_analytics_runs_as_background_job_and_is_scoped_to_signed_identity(self):
        headers = {"Authorization": "tma " + signed_init_data(),
                   "Origin": str(self.client.make_url("/").origin())}
        response = await self.client.post("/api/analytics/jobs?telegram_id=999999", headers=headers, json={})
        self.assertEqual(response.status, 202)
        started = await response.json()
        self.assertEqual(started["status"], "running")
        for _ in range(20):
            await asyncio.sleep(0.01)
            status = await self.client.get(
                f"/api/jobs/{started['job_id']}",
                headers={"Authorization": "tma " + signed_init_data()},
            )
            payload = await status.json()
            if payload["status"] != "running":
                break
        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(payload["result"]["items_count"], 0)
        self.assertEqual(self.service.calls[-1], ("analytics", 777))

    async def test_operations_endpoint_uses_signed_identity_and_returns_safe_jobs(self):
        headers = {"Authorization": "tma " + signed_init_data()}
        response = await self.client.get("/api/operations?telegram_id=999999", headers=headers)
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertEqual(body["snapshot"]["price_pending"], 2)
        self.assertEqual(body["jobs"], [])
        self.assertEqual(self.service.calls[-1], ("operations", 777))

    async def test_job_recent_list_is_scoped_and_omits_result_payload(self):
        manager = MiniAppJobManager()
        release = asyncio.Event()

        async def runner():
            await release.wait()
            return {"success": True, "secret": "must-not-leak"}

        started = manager.start(777, "relist", runner)
        manager.start(888, "analytics", runner)
        rows = manager.recent_for_user(777)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["job_id"], started["job_id"])
        self.assertNotIn("result", rows[0])
        self.assertNotIn("secret", str(rows))
        release.set()
        await manager.close()

    async def test_items_endpoint_checks_signed_identity_and_validates_page(self):
        headers = {"Authorization": "tma " + signed_init_data()}
        response = await self.client.get("/api/items?status=APPROVED&page=3", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.service.calls[-1], ("items", 777, "APPROVED", 3))
        bad = await self.client.get("/api/items?page=1000", headers=headers)
        self.assertEqual(bad.status, 400)

    async def test_cached_items_endpoint_uses_signed_identity(self):
        headers = {"Authorization": "tma " + signed_init_data()}
        response = await self.client.get("/api/items/cached-search?q=abc&connection_id=1", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.service.calls[-1], ("cached_items", 777, "abc", 1))
        for path in ("/api/items/cached-search?q=a&connection_id=1",
                     "/api/items/cached-search?q=abc&connection_id=0",
                     "/api/items/cached-search?q=abc&connection_id=1&telegram_id=999"):
            self.assertEqual((await self.client.get(path, headers=headers)).status, 400)
        self.assertEqual((await self.client.get("/api/items/cached-search?q=abc&connection_id=1")).status, 401)

    async def test_analytics_endpoint_uses_verified_identity(self):
        response = await self.client.get(
            "/api/analytics?telegram_id=999999",
            headers={"Authorization": "tma " + signed_init_data()},
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.service.calls, [("analytics", 777)])

    async def test_financial_period_is_allowlisted_and_uses_verified_identity(self):
        headers = {"Authorization": "tma " + signed_init_data()}
        good = await self.client.get("/api/finance?days=90", headers=headers)
        self.assertEqual(good.status, 200)
        self.assertEqual(self.service.calls[-1], ("finance", 777, 90))
        bad = await self.client.get("/api/finance?days=31", headers=headers)
        self.assertEqual(bad.status, 400)

    async def test_listing_template_ticket_supports_android_metadata_get_before_download(self):
        headers = {
            "Authorization": "tma " + signed_init_data(),
            "Origin": str(self.client.make_url("/").origin()),
        }
        selection = {"mode": "create", "game_id": "game-1", "category_id": "category-1",
                     "obtaining_id": "obtaining-1", "option_ids": ["region-1"]}
        unsigned = await self.client.post("/api/listings/template-ticket", json=selection)
        self.assertEqual(unsigned.status, 401)
        self.assertEqual(self.service.calls, [])

        workbook_bytes = build_import_template_workbook(recreate=False)
        with patch.object(self.service, "miniapp_listing_template", return_value=workbook_bytes) as template:
            issued = await self.client.post("/api/listings/template-ticket", headers=headers, json=selection)
            template.assert_awaited_once_with(777, "create", "game-1", "category-1", "obtaining-1", ["region-1"], {})
        self.assertEqual(issued.status, 200)
        payload = await issued.json()
        self.assertEqual(payload["filename"], "playerok_create_template.xlsx")
        self.assertRegex(payload["url"], r"^/download/listings/template/[A-Za-z0-9_-]{43}$")
        self.assertGreater(payload["expires_in"], 0)

        async with self.client.head(payload["url"]) as head:
            self.assertEqual(head.status, 200)
            self.assertEqual(int(head.headers["Content-Length"]), len(workbook_bytes))
        # BotDownloads uses GET to inspect the size and MIME type, then issues a
        # separate GET via Android DownloadManager after the seller confirms.
        async with self.client.get(payload["url"], headers={"Accept-Encoding": "identity"}) as probe:
            self.assertEqual(probe.status, 200)
            self.assertEqual(int(probe.headers["Content-Length"]), len(workbook_bytes))
            self.assertEqual(probe.content_type, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        async with self.client.get(payload["url"]) as downloaded:
            self.assertEqual(downloaded.status, 200)
            self.assertEqual(downloaded.headers["Content-Disposition"],
                             'attachment; filename="playerok_create_template.xlsx"')
            self.assertEqual(downloaded.headers["Cache-Control"], "no-store, private")
            self.assertEqual(downloaded.headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(downloaded.headers["Access-Control-Allow-Origin"], "https://web.telegram.org")
            workbook = load_workbook(BytesIO(await downloaded.read()))
        self.assertIn("Импорт", workbook.sheetnames)
        workbook.close()

        with patch("bot.miniapp.server.time", wraps=time) as clock:
            clock.monotonic.return_value = time.monotonic() + payload["expires_in"] + 1
            expired = await self.client.get(payload["url"])
        self.assertEqual(expired.status, 410)

    async def test_listing_template_ticket_rejects_cross_origin(self):
        headers = {"Authorization": "tma " + signed_init_data(), "Origin": "https://evil.example"}
        response = await self.client.post("/api/listings/template-ticket", headers=headers,
                                          json={"mode": "recreate", "game_id": "game-1",
                                                "category_id": "category-1", "obtaining_id": "obtaining-1"})
        self.assertEqual(response.status, 403)
        self.assertEqual(self.service.calls, [])

    async def test_buyer_crm_uses_signed_identity_and_patch_requires_same_origin(self):
        headers = {"Authorization": "tma " + signed_init_data()}
        listed = await self.client.get("/api/buyers?telegram_id=999", headers=headers)
        self.assertEqual(listed.status, 200)
        self.assertEqual(self.service.calls[-1], ("buyers", 777, 50, 0, "spent"))
        next_page = await self.client.get("/api/buyers?limit=50&offset=50", headers=headers)
        self.assertEqual(next_page.status, 200)
        self.assertEqual(self.service.calls[-1], ("buyers", 777, 50, 50, "spent"))
        sorted_page = await self.client.get("/api/buyers?limit=25&offset=0&sort=average", headers=headers)
        self.assertEqual(sorted_page.status, 200)
        self.assertEqual(self.service.calls[-1], ("buyers", 777, 25, 0, "average"))
        invalid_sort = await self.client.get("/api/buyers?sort=arbitrary-sql", headers=headers)
        self.assertEqual(invalid_sort.status, 400)
        origin = str(self.client.make_url("/").origin())
        denied = await self.client.patch("/api/buyers/buyer-1", headers={**headers, "Origin": "https://evil.test"},
                                         json={"segment": "vip", "telegram_id": 999})
        self.assertEqual(denied.status, 403)
        saved = await self.client.patch("/api/buyers/buyer-1", headers={**headers, "Origin": origin},
                                        json={"segment": "vip", "tags": ["repeat"], "note": "good"})
        self.assertEqual(saved.status, 200)
        self.assertEqual(self.service.calls[-1], ("buyer_update", 777, "buyer-1",
                                                  {"segment": "vip", "tags": ["repeat"], "note": "good"}))

    async def test_chat_api_is_account_scoped_by_service_and_send_requires_origin(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        page = await self.client.get("/api/chats?cursor=page-token", headers=signed)
        self.assertEqual(page.status, 200)
        self.assertEqual(self.service.calls[-1], ("chats", 777, "page-token"))
        detail = await self.client.get("/api/chats/chat-a", headers=signed)
        self.assertEqual(detail.status, 200)
        self.assertEqual(self.service.calls[-1], ("chat_detail", 777, "chat-a"))
        denied = await self.client.post("/api/chats/chat-a/messages", headers=signed,
                                        json={"text": "hello", "request_id": "a" * 20})
        self.assertEqual(denied.status, 403)
        origin = str(self.client.make_url("/").origin())
        sent = await self.client.post("/api/chats/chat-a/messages", headers={**signed, "Origin": origin},
                                      json={"text": "hello", "request_id": "a" * 20})
        self.assertEqual(sent.status, 202)
        self.assertEqual(self.service.calls[-1], ("chat_send", 777, "chat-a", "hello", "a" * 20))
        read = await self.client.post("/api/chats/chat-a/read", headers={**signed, "Origin": origin}, json={})
        self.assertEqual(read.status, 200)
        self.assertEqual(self.service.calls[-1], ("chat_mark_read", 777, "chat-a"))

    async def test_seller_workspace_reads_use_only_signed_identity(self):
        headers = {"Authorization": f"tma {signed_init_data(777)}"}
        for path in ("/api/seller/account", "/api/seller/reviews?cursor=page-2",
                     "/api/seller/transactions?cursor=wallet-page", "/api/items/owned-item/promotion-options"):
            response = await self.client.get(path, headers=headers)
            self.assertEqual(response.status, 200, path)
        self.assertIn(("seller_account", 777), self.service.calls)
        self.assertIn(("seller_reviews", 777, "page-2"), self.service.calls)
        self.assertIn(("seller_transactions", 777, "wallet-page"), self.service.calls)
        self.assertIn(("promotion_options", 777, "owned-item"), self.service.calls)

    async def test_seller_errors_are_distinct_and_sanitized(self):
        from core.connections import ClientAuthError, ClientForbidden, ClientRateLimited

        for kind, status in ((ClientAuthError, 401), (ClientForbidden, 403), (ClientRateLimited, 429)):
            async def fail(*args, **kwargs):
                raise kind("PRIVATE")

            for name in ("reviews", "transactions", "account"):
                setattr(self.service, "miniapp_seller_" + name, fail)
                response = await self.client.get("/api/seller/" + name,
                    headers={"Authorization": f"tma {signed_init_data(777)}"})
                self.assertEqual(response.status, status)
                self.assertNotIn("PRIVATE", await response.text())

    async def test_wallet_history_forbidden_is_reported_as_playerok_endpoint_limit(self):
        from core.connections import ClientForbidden

        async def forbidden(_telegram_id, cursor=None):
            raise ClientForbidden("HTTP 403")

        self.service.miniapp_seller_transactions = forbidden
        response = await self.client.get(
            "/api/seller/transactions",
            headers={"Authorization": f"tma {signed_init_data(777)}"},
        )
        self.assertEqual(response.status, 403)
        payload = await response.json()
        self.assertEqual(payload["error"], "playerok_wallet_history_forbidden")
        self.assertIn("transactions.search", payload["message"])
        self.assertIn("замороженного баланса", payload["message"])

    async def test_deal_problem_report_requires_same_origin_and_uses_signed_identity(self):
        signed = {"Authorization": f"tma {signed_init_data(777)}"}
        response = await self.client.get("/api/deals/deal-1/problem-templates", headers=signed)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["deal_id"], "deal-1")
        payload = {"description": "Покупатель не отвечает", "problem_type_id": "problem-1", "request_id": "x" * 32}
        response = await self.client.post("/api/deals/deal-1/problem", json=payload, headers=signed)
        self.assertEqual(response.status, 403)
        response = await self.client.post("/api/deals/deal-1/problem", json={**payload, "telegram_id": 123},
                                          headers={**signed, "Origin": str(self.client.make_url("/").origin())})
        self.assertEqual(response.status, 400)
        response = await self.client.post("/api/deals/deal-1/problem", json=payload,
                                          headers={**signed, "Origin": str(self.client.make_url("/").origin())})
        self.assertEqual(response.status, 202)
        self.assertTrue((await response.json()).get("job_id"))
        self.assertIn(("deal_problem_templates", 777, "deal-1"), self.service.calls)

    async def test_chat_image_requires_origin_and_forwards_verified_identity(self):
        import aiohttp
        form = aiohttp.FormData()
        form.add_field("image", b"\x89PNG\r\n\x1a\nmock-png-data", filename="proof.png", content_type="image/png")
        form.add_field("text", "Проверьте скриншот")
        form.add_field("request_id", "0123456789abcdef")
        headers = {"Authorization": f"tma {signed_init_data(777)}"}
        denied = await self.client.post("/api/chats/chat-a/images", data=form, headers=headers)
        self.assertEqual(denied.status, 403)
        form2 = aiohttp.FormData()
        form2.add_field("image", b"\x89PNG\r\n\x1a\nmock-png-data", filename="proof.png", content_type="image/png")
        form2.add_field("text", "Проверьте скриншот")
        form2.add_field("request_id", "0123456789abcdef")
        response = await self.client.post("/api/chats/chat-a/images", data=form2,
                                          headers={**headers, "Origin": str(self.client.make_url("/").origin())})
        self.assertEqual(response.status, 202)
        self.assertIn(("chat_send_image", 777, "chat-a", b"\x89PNG\r\n\x1a\nmock-png-data",
                       "image/png", "Проверьте скриншот", "0123456789abcdef"), self.service.calls)

    async def test_promotion_purchase_requires_same_origin_and_blocks_success_replay(self):
        signed = {"Authorization": "tma " + signed_init_data(777)}
        payload = {"confirmation_token": "f" * 32, "request_id": "a" * 32}
        denied = await self.client.post("/api/items/item-1/promotion/purchase", headers=signed, json=payload)
        self.assertEqual(denied.status, 403)
        self.assertFalse(any(call[0] == "promotion_purchase" for call in self.service.calls))
        origin = str(self.client.make_url("/").origin())
        with patch.object(MiniAppJobManager, "start", return_value={"status": "succeeded", "job_id": "old"}) as start:
            blocked = await self.client.post("/api/items/item-1/promotion/purchase",
                                             headers={**signed, "Origin": origin}, json=payload)
        start.assert_not_called()
        self.assertEqual(blocked.status, 409)
        body = await blocked.json()
        self.assertFalse(body["purchase_available"])
        self.assertNotIn("job_id", body)
        injected = await self.client.post("/api/items/item-1/promotion/purchase",
                                          headers={**signed, "Origin": origin},
                                          json={**payload, "telegram_id": 999})
        self.assertEqual(injected.status, 400)
        # Legacy direct-purchase payload (no server preview token) is rejected.
        legacy = await self.client.post("/api/items/item-1/promotion/purchase",
                                        headers={**signed, "Origin": origin},
                                        json={"priority_status_id": "premium-1", "request_id": "a" * 32})
        self.assertEqual(legacy.status, 400)

    async def test_promotion_preview_requires_same_origin_and_verified_identity(self):
        signed = {"Authorization": "tma " + signed_init_data(777)}
        payload = {"priority_status_id": "premium-1"}
        denied = await self.client.post("/api/items/item-1/promotion/preview", headers=signed, json=payload)
        self.assertEqual(denied.status, 403)
        origin = str(self.client.make_url("/").origin())
        accepted = await self.client.post("/api/items/item-1/promotion/preview",
                                          headers={**signed, "Origin": origin}, json=payload)
        self.assertEqual(accepted.status, 200)
        result = await accepted.json()
        self.assertEqual(result["confirmation_token"], "f" * 32)
        self.assertEqual(self.service.calls[-1], ("promotion_preview", 777, "item-1", "premium-1"))

    async def test_stage85_seller_tool_reads_use_verified_identity_and_period_allowlist(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        deadlines = await self.client.get("/api/seller-tools/deadlines?telegram_id=999", headers=signed)
        self.assertEqual(deadlines.status, 200)
        self.assertEqual(self.service.calls[-1], ("deal_deadlines", 777))
        heatmap = await self.client.get("/api/seller-tools/heatmap?days=90&telegram_id=999", headers=signed)
        self.assertEqual(heatmap.status, 200)
        self.assertEqual(self.service.calls[-1], ("sales_heatmap", 777, 90))
        all_time = await self.client.get("/api/seller-tools/heatmap?days=all", headers=signed)
        self.assertEqual(all_time.status, 200)
        self.assertEqual(self.service.calls[-1], ("sales_heatmap", 777, None))
        invalid = await self.client.get("/api/seller-tools/heatmap?days=14", headers=signed)
        self.assertEqual(invalid.status, 400)

    async def test_stage85_writes_require_same_origin_and_signed_identity(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        origin = str(self.client.make_url("/").origin())
        denied = await self.client.post("/api/chats/read-all", headers=signed, json={"confirm": True})
        self.assertEqual(denied.status, 403)
        cross = await self.client.post("/api/chats/read-all", headers={**signed, "Origin": "https://evil.test"},
                                       json={"confirm": True})
        self.assertEqual(cross.status, 403)
        read = await self.client.post("/api/chats/read-all", headers={**signed, "Origin": origin},
                                      json={"confirm": True, "telegram_id": 999})
        self.assertEqual(read.status, 400)
        read = await self.client.post("/api/chats/read-all", headers={**signed, "Origin": origin},
                                      json={"confirm": True})
        self.assertEqual(read.status, 200)
        self.assertEqual(self.service.calls[-1], ("chat_mark_all_read", 777, True, 100))

        bad_review = await self.client.post("/api/compliance/review", headers={**signed, "Origin": origin},
                                            json={"kind": "other", "text": "x"})
        self.assertEqual(bad_review.status, 400)
        reviewed = await self.client.post("/api/compliance/review", headers={**signed, "Origin": origin},
                                          json={"kind": "message", "text": "safe message"})
        self.assertEqual(reviewed.status, 200)
        self.assertEqual(self.service.calls[-1], ("compliance_review", 777, "message", "safe message"))

        estimate = await self.client.post("/api/premium/estimate", headers={**signed, "Origin": origin},
                                          json={"price": 1000, "commission_percent": 20, "cost_price": 500})
        self.assertEqual(estimate.status, 200)
        self.assertEqual(self.service.calls[-1], ("premium_estimate", 777,
                                                   {"price": 1000, "commission_percent": 20, "cost_price": 500}))

    async def test_stage84_auto_reply_routes_validate_origin_identity_and_payload(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        listed = await self.client.get("/api/auto-replies?telegram_id=999", headers=signed)
        self.assertEqual(listed.status, 200)
        self.assertEqual(self.service.calls[-1], ("auto_reply_config", 777))
        origin = str(self.client.make_url("/").origin())
        denied = await self.client.post("/api/auto-replies", headers={**signed, "Origin": "https://evil.test"},
                                        json={"contains": "hi", "reply": "hello", "match_type": "equals"})
        self.assertEqual(denied.status, 403)
        created = await self.client.post("/api/auto-replies", headers={**signed, "Origin": origin},
                                         json={"contains": "hi", "reply": "hello", "match_type": "equals"})
        self.assertEqual(created.status, 201)
        self.assertEqual(self.service.calls[-1], ("auto_reply_add", 777, "hi", "hello", "equals"))

    async def test_stage84_card_review_and_confirm_use_signed_identity(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        response = await self.client.get("/api/items/item-1/review", headers=signed)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.service.calls[-1], ("card_review", 777, "item-1"))
        origin = str(self.client.make_url("/").origin())
        denied = await self.client.post("/api/items/item-1/draft-preview", headers={**signed, "Origin": "https://evil.test"},
                                        json={"seller_facts": "fact"})
        self.assertEqual(denied.status, 403)
        preview = await self.client.post("/api/items/item-1/draft-preview", headers={**signed, "Origin": origin},
                                         json={"seller_facts": "факт"})
        self.assertEqual(preview.status, 200)
        confirmed = await self.client.post("/api/items/draft-confirm", headers={**signed, "Origin": origin},
                                           json={"confirmation_token": "a" * 24})
        self.assertEqual(confirmed.status, 202)
        self.assertEqual(self.service.calls[-1], ("card_draft_confirm", 777, "a" * 24))

    async def test_stage84_listing_upload_requires_origin_and_uses_form_data(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        from aiohttp import FormData
        denied_form = FormData()
        denied_form.add_field("mode", "create")
        denied_form.add_field("file", b"xlsx", filename="items.xlsx",
                              content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        denied = await self.client.post("/api/listings/upload", headers=signed, data=denied_form)
        self.assertEqual(denied.status, 403)
        origin = str(self.client.make_url("/").origin())
        from aiohttp import FormData
        form = FormData()
        form.add_field("mode", "create")
        form.add_field("file", b"xlsx", filename="items.xlsx", content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response = await self.client.post("/api/listings/upload", headers={**signed, "Origin": origin}, data=form)
        self.assertEqual(response.status, 201)
        self.assertEqual(self.service.calls[-1], ("listing_prepare", 777, "create", 4))

    async def test_excel_listing_cancel_uses_separate_handler_from_rule_confirmation(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        origin = str(self.client.make_url("/").origin())
        response = await self.client.post("/api/listings/cancel", headers={**signed, "Origin": origin},
                                          json={"confirmation_token": "0123456789abcdef"})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.service.calls[-1], ("excel_listing_cancel", 777, "0123456789abcdef"))

    async def test_stage84_multi_account_analytics_allowlists_period(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        response = await self.client.get("/api/analytics/accounts?days=90", headers=signed)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.service.calls[-1], ("accounts_analytics", 777, 90))
        invalid = await self.client.get("/api/analytics/accounts?days=31", headers=signed)
        self.assertEqual(invalid.status, 400)

    async def test_seller_intelligence_uses_verified_identity(self):
        headers = {"Authorization": "tma " + signed_init_data()}
        response = await self.client.get("/api/seller-intelligence?connection_id=4", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.service.calls[-1], ("seller_intelligence", 777, 4))
        for query in ("", "?telegram_id=999&connection_id=4", "?connection_id=4&connection_id=8", "?connection_id=0"):
            invalid = await self.client.get("/api/seller-intelligence" + query, headers=headers)
            self.assertEqual(invalid.status, 400)

    async def test_link_and_cost_preview_require_signed_actor_and_origin(self):
        from unittest.mock import AsyncMock

        signed = {"Authorization": "tma " + signed_init_data(777)}
        for path, name, body in (("items/costs", "cost", {"items": []}),
                                 ("competitors/link", "link", {"own_item_id": "own", "competitor": "ref"})):
            for action in ("preview", "confirm"):
                method = AsyncMock(return_value={"ok": True})
                setattr(self.service, f"miniapp_{name}_{action}", method)
                data = body if action == "preview" else {"confirmation_token": "token"}
                url = f"/api/{path}/{action}"
                denied = await self.client.post(url, headers=signed, json=data)
                self.assertEqual(denied.status, 403)
                method.assert_not_awaited()
                headers = {**signed, "Origin": str(self.client.make_url("/").origin())}
                self.assertEqual((await self.client.post(url, headers=headers, json=data)).status, 200)
                self.assertEqual(method.await_args.args[0], 777)

    async def test_bulk_edit_preview_requires_origin_and_confirmation_is_idempotent_job(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        origin = str(self.client.make_url("/").origin())
        denied = await self.client.post("/api/bulk/preview", headers={**signed, "Origin": "https://evil.test"},
                                        json={"item_ids": ["item-a"], "field": "price", "value": "100"})
        self.assertEqual(denied.status, 403)
        preview = await self.client.post("/api/bulk/preview", headers={**signed, "Origin": origin},
                                         json={"item_ids": ["item-a"], "field": "price", "value": "100"})
        self.assertEqual(preview.status, 200)
        token = (await preview.json())["confirmation_token"]
        first = await self.client.post("/api/bulk/confirm", headers={**signed, "Origin": origin},
                                       json={"confirmation_token": token})
        self.assertEqual(first.status, 202)
        first_job = (await first.json())["job_id"]
        second = await self.client.post("/api/bulk/confirm", headers={**signed, "Origin": origin},
                                        json={"confirmation_token": token})
        self.assertEqual((await second.json())["job_id"], first_job)
        for _ in range(20):
            status = await self.client.get(f"/api/jobs/{first_job}", headers=signed)
            body = await status.json()
            if body.get("status") != "running":
                break
            await asyncio.sleep(0.01)
        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(self.service.calls[-1], ("bulk_confirm", 777, token))

    async def test_bulk_promotion_requires_same_origin_and_uses_verified_identity(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        origin = str(self.client.make_url("/").origin())
        payload = {"item_ids": ["item-a", "item-b"]}
        denied = await self.client.post("/api/items/promotion/bulk/preview", headers=signed, json=payload)
        self.assertEqual(denied.status, 403)
        self.assertFalse(any(call[0] == "bulk_promotion_preview" for call in self.service.calls))

        preview = await self.client.post("/api/items/promotion/bulk/preview",
                                         headers={**signed, "Origin": origin}, json=payload)
        self.assertEqual(preview.status, 200)
        self.assertEqual(self.service.calls[-1], ("bulk_promotion_preview", 777, payload["item_ids"]))

        bad_payload = await self.client.post("/api/items/promotion/bulk/preview",
            headers={**signed, "Origin": origin}, json={**payload, "telegram_id": 999})
        self.assertEqual(bad_payload.status, 400)
        self.assertEqual(self.service.calls[-1], ("bulk_promotion_preview", 777, payload["item_ids"]))

        confirm_payload = {"confirmation_token": "a" * 32, "priority_status_id": "premium",
                           "request_id": "r" * 32}
        with patch.object(MiniAppJobManager, "start", return_value={"status": "succeeded", "job_id": "old"}) as start:
            blocked = await self.client.post("/api/items/promotion/bulk/confirm",
                                             headers={**signed, "Origin": origin}, json=confirm_payload)
        start.assert_not_called()
        self.assertEqual(blocked.status, 409)
        body = await blocked.json()
        self.assertFalse(body["purchase_available"])
        self.assertNotIn("job_id", body)

    async def test_delivery_template_endpoints_require_origin_and_exact_payload(self):
        origin = str(self.client.make_url("/").origin())
        headers = {"Authorization": "tma " + signed_init_data(), "Origin": origin}
        listed = await self.client.get("/api/delivery", headers=headers)
        self.assertEqual(listed.status, 200)
        self.assertEqual(self.service.calls[-1], ("delivery_state", 777))

        rejected = await self.client.post("/api/delivery/templates", headers=headers,
            json={"item_id": "*", "payload": "secret", "telegram_id": 999})
        self.assertEqual(rejected.status, 400)
        self.assertFalse(any(call[0] == "delivery_save" for call in self.service.calls))

        cross_origin = dict(headers, Origin="https://attacker.example")
        blocked = await self.client.post("/api/delivery/templates", headers=cross_origin,
            json={"item_id": "*", "payload": "should not save"})
        self.assertEqual(blocked.status, 403)
        self.assertFalse(any(call[0] == "delivery_save" for call in self.service.calls))

        saved = await self.client.post("/api/delivery/templates", headers=headers,
            json={"item_id": "*", "payload": "buyer secret"})
        self.assertEqual(saved.status, 201)
        self.assertEqual(self.service.calls[-1], ("delivery_save", 777, "*", "buyer secret"))

        stock = await self.client.patch("/api/delivery/templates/stock", headers=headers,
            json={"item_id": "*", "left": True})
        self.assertEqual(stock.status, 400)
        unlimited = await self.client.patch("/api/delivery/templates/stock", headers=headers,
            json={"item_id": "*", "left": None})
        self.assertEqual(unlimited.status, 200)
        self.assertEqual(self.service.calls[-1], ("delivery_stock", 777, "*", None))

    async def test_stock_pool_import_accepts_large_payload_with_strict_limits_and_origin(self):
        origin = str(self.client.make_url("/").origin())
        headers = {"Authorization": "tma " + signed_init_data(), "Origin": origin}
        entries = "\n".join(f"UNIQUE-KEY-{index:05d}" for index in range(6000))
        uploaded = await self.client.post("/api/delivery/stock/import", headers=headers,
            json={"item_id": "*", "connection_id": 42, "entries": entries})
        self.assertEqual(uploaded.status, 201)
        self.assertEqual(self.service.calls[-1], ("delivery_stock_import", 777, "*", len(entries), 42))

        calls_before_oversized = len(self.service.calls)
        oversized = await self.client.post("/api/delivery/stock/import", headers=headers,
            json={"item_id": "*", "connection_id": 42, "entries": "X" * 2_000_001})
        self.assertEqual(oversized.status, 400)
        self.assertEqual(len(self.service.calls), calls_before_oversized)

        cross_origin = await self.client.post("/api/delivery/stock/clear",
            headers={**headers, "Origin": "https://attacker.example"}, json={"item_id": "*"})
        self.assertEqual(cross_origin.status, 403)
        cleared = await self.client.post("/api/delivery/stock/clear", headers=headers, json={"item_id": "*"})
        self.assertEqual(cleared.status, 200)
        self.assertEqual(self.service.calls[-1], ("delivery_stock_clear", 777, "*"))

        removed = await self.client.post("/api/delivery/stock/remove", headers=headers, json={"stock_id": 9})
        self.assertEqual(removed.status, 200)
        self.assertEqual(self.service.calls[-1], ("delivery_stock_remove", 777, 9))

    async def test_switch_connection_rejects_cross_origin_and_identity_injection(self):
        origin = str(self.client.make_url("/").origin())
        headers = {"Authorization": "tma " + signed_init_data(), "Origin": origin}
        rejected = await self.client.post("/api/accounts/active", headers=headers,
            json={"connection_id": 4, "telegram_id": 999})
        self.assertEqual(rejected.status, 400)
        switched = await self.client.post("/api/accounts/active", headers=headers,
            json={"connection_id": 4})
        self.assertEqual(switched.status, 200)
        self.assertEqual(self.service.calls[-1], ("switch_connection", 777, 4))

    async def test_tampered_init_data_does_not_reach_service(self):
        raw = signed_init_data().replace("Mini+App", "Fake+User")
        response = await self.client.get("/api/bootstrap", headers={"Authorization": "tma " + raw})
        self.assertEqual(response.status, 401)
        self.assertEqual(self.service.calls, [])

    async def test_price_write_requires_same_origin_and_verified_identity(self):
        headers = {"Authorization": "tma " + signed_init_data(), "Origin": "https://evil.example"}
        response = await self.client.post("/api/actions/price", headers=headers,
                                          json={"item_id": "owned-item", "price": 250})
        self.assertEqual(response.status, 403)
        self.assertEqual(self.service.calls, [])

        origin = str(self.client.make_url("/").origin())
        headers["Origin"] = origin
        response = await self.client.post("/api/actions/price", headers=headers,
                                          json={"item_id": "owned-item", "price": 250})
        self.assertEqual(response.status, 202)
        self.assertEqual(self.service.calls, [("price", 777, "owned-item", 250)])

    async def test_price_write_rejects_user_identity_in_payload(self):
        origin = str(self.client.make_url("/").origin())
        headers = {"Authorization": "tma " + signed_init_data(), "Origin": origin}
        response = await self.client.post("/api/actions/price", headers=headers,
            json={"item_id": "owned-item", "price": 250, "telegram_id": 999})
        self.assertEqual(response.status, 400)
        self.assertEqual(self.service.calls, [])

    async def test_long_running_relist_job_is_started_once_and_scoped_to_user(self):
        origin = str(self.client.make_url("/").origin())
        headers = {"Authorization": "tma " + signed_init_data(), "Origin": origin}
        preview = await self.client.post("/api/actions/relist/preview", headers=headers, json={})
        self.assertEqual(preview.status, 200)
        token = (await preview.json())["confirmation_token"]
        started = await self.client.post("/api/actions/relist/run", headers=headers,
                                         json={"confirmation_token": token})
        self.assertEqual(started.status, 202)
        job_id = (await started.json())["job_id"]
        repeated = await self.client.post("/api/actions/relist/run", headers=headers,
                                          json={"confirmation_token": token})
        self.assertEqual(repeated.status, 202)
        self.assertEqual((await repeated.json())["job_id"], job_id)

        other = await self.client.get(f"/api/jobs/{job_id}",
                                      headers={"Authorization": "tma " + signed_init_data(888)})
        self.assertEqual(other.status, 404)
        for _ in range(20):
            result = await self.client.get(f"/api/jobs/{job_id}", headers={"Authorization": "tma " + signed_init_data()})
            body = await result.json()
            if body.get("status") != "running":
                break
            await asyncio.sleep(0.01)
        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(self.service.calls[-1], ("relist_run", 777, token))


    async def test_recreate_confirm_denies_stale_token_without_job(self):
        origin = str(self.client.make_url("/").origin())
        headers = {"Authorization": "tma " + signed_init_data(), "Origin": origin}
        preview = await self.client.post("/api/actions/recreate/preview", headers=headers, json={})
        self.assertEqual(preview.status, 200)
        self.assertFalse((await preview.json())["confirmation_token"])
        token = "recreate-token-for-tests-long-enough"

        invalid = await self.client.post("/api/actions/recreate/confirm", headers=headers, json={"confirm": True})
        self.assertEqual(invalid.status, 400)
        self.assertEqual(self.service.calls, [("recreate_preview", 777)])

        for _ in range(2):
            response = await self.client.post("/api/actions/recreate/confirm", headers=headers,
                                              json={"confirmation_token": token})
            self.assertEqual(response.status, 403)
            self.assertIn("вручную", (await response.json())["message"])
        self.assertEqual(self.service.calls, [("recreate_preview", 777)])

    async def test_legacy_listing_jobs_cannot_start_or_replay(self):
        from unittest.mock import AsyncMock
        from core.permissions import Feature
        for action, feature in (("excel_listing", Feature.EXCEL_IMPORT_LISTING.value),
                                ("excel_listing", Feature.RECREATE_ITEMS.value),
                                ("excel_listing", None), ("recreate", Feature.RECREATE_ITEMS.value)):
            jobs = MiniAppJobManager()
            runner = AsyncMock()
            with self.assertRaises(ListingPolicyError):
                jobs.start(777, action, runner, required_features=feature)
            self.assertFalse(jobs._jobs)
            job = {"action": action, "required_features": feature, "status": "running",
                   "result": {"message": "unknown"}}
            jobs._jobs["old"] = job
            for _ in range(2):
                await jobs._execute("old", runner)
            self.assertEqual(job["status"], "interrupted")
            self.assertEqual(job["result"], {"message": "unknown"})
            runner.assert_not_called()

    async def test_listing_rule_api_uses_signed_identity_and_requires_same_origin_for_writes(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        listed = await self.client.get("/api/listing-rules?telegram_id=999999", headers=signed)
        self.assertEqual(listed.status, 200)
        self.assertEqual(self.service.calls[-1], ("listing_rules", 777))

        denied = await self.client.post("/api/listing-rules/preview", headers={**signed, "Content-Type": "application/json"},
                                        json={"key": "x"})
        self.assertEqual(denied.status, 403)
        origin = str(self.client.make_url("/").origin())
        write_headers = {**signed, "Origin": origin}
        payload = {"key": "rule-1", "name": "Key {n}", "category_id": "cat", "obtaining_id": "method",
                   "price": 100, "quantity": 1, "publish": False, "interval_minutes": None, "max_runs": None}
        preview = await self.client.post("/api/listing-rules/preview", headers=write_headers, json=payload)
        self.assertEqual(preview.status, 200)
        self.assertEqual(self.service.calls[-1], ("listing_preview", 777, payload))
        confirm = await self.client.post("/api/listing-rules/confirm", headers=write_headers,
                                         json={"confirmation_token": "a-long-enough-listing-preview-token"})
        self.assertEqual(confirm.status, 403)
        self.assertIn("вручную", (await confirm.json())["message"])
        self.assertEqual(self.service.calls[-1], ("listing_confirm", 777, "a-long-enough-listing-preview-token"))

    async def test_listing_rule_change_rejects_invalid_action_and_requires_origin(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        origin = str(self.client.make_url("/").origin())
        headers = {**signed, "Origin": origin}
        bad = await self.client.patch("/api/listing-rules/12", headers=headers, json={"action": "publish_now"})
        self.assertEqual(bad.status, 400)
        good = await self.client.patch("/api/listing-rules/12", headers=headers, json={"action": "pause"})
        self.assertEqual(good.status, 200)
        self.assertEqual(self.service.calls[-1], ("listing_change", 777, 12, "pause"))
        deleted = await self.client.delete("/api/listing-rules/12", headers=headers)
        self.assertEqual(deleted.status, 200)
        self.assertEqual(self.service.calls[-1], ("listing_change", 777, 12, "delete"))

    async def test_automation_management_uses_signed_user_and_strict_payload(self):
        origin = str(self.client.make_url("/").origin())
        headers = {"Authorization": "tma " + signed_init_data(), "Origin": origin}
        listed = await self.client.get("/api/automations?telegram_id=999", headers=headers)
        self.assertEqual(listed.status, 200)
        self.assertEqual(self.service.calls[-1], ("automations", 777))

        bad = await self.client.post("/api/automations", headers=headers,
            json={"type": "relist_expired", "settings": {"interval_minutes": 60}, "telegram_id": 999})
        self.assertEqual(bad.status, 400)

        created = await self.client.post("/api/automations", headers=headers,
            json={"type": "relist_expired", "settings": {"interval_minutes": 60, "limit": 2}})
        self.assertEqual(created.status, 201)
        self.assertEqual(self.service.calls[-1], ("automation_create", 777, "relist_expired", {"interval_minutes": 60, "limit": 2}))

        invalid_discount = await self.client.post("/api/automations", headers=headers,
            json={"type": "auto_discount", "settings": {"item_id": "item-1", "percent": True,
                  "interval_hours": 24, "min_price": 100}})
        self.assertEqual(invalid_discount.status, 400)
        discount_settings = {"item_id": "item-1", "percent": 5, "interval_hours": 24, "min_price": 100,
                             "min_profit": None}
        discount = await self.client.post("/api/automations", headers=headers,
            json={"type": "auto_discount", "settings": discount_settings})
        self.assertEqual(discount.status, 201)
        self.assertEqual(self.service.calls[-1], ("automation_create", 777, "auto_discount", discount_settings))

        changed = await self.client.patch("/api/automations/10", headers=headers, json={"enabled": False})
        self.assertEqual(changed.status, 200)
        self.assertEqual(self.service.calls[-1], ("automation_change", 777, 10, False, False))

        deleted = await self.client.delete("/api/automations/10", headers=headers)
        self.assertEqual(deleted.status, 200)
        self.assertEqual(self.service.calls[-1], ("automation_change", 777, 10, None, True))

    async def test_notification_settings_are_verified_and_updates_require_same_origin(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        listed = await self.client.get("/api/notifications?telegram_id=999", headers=signed)
        self.assertEqual(listed.status, 200)
        self.assertEqual(self.service.calls[-1], ("notification_settings", 777))

        origin = str(self.client.make_url("/").origin())
        blocked = await self.client.post("/api/notifications", headers=signed, json={"sales": "off"})
        self.assertEqual(blocked.status, 403)
        self.assertFalse(any(call[0] == "notification_update" for call in self.service.calls))

        headers = {**signed, "Origin": origin}
        injected = await self.client.post("/api/notifications", headers=headers,
                                          json={"sales": "off", "telegram_id": 999})
        self.assertEqual(injected.status, 400)
        self.assertFalse(any(call[0] == "notification_update" for call in self.service.calls))

        saved = await self.client.post("/api/notifications", headers=headers,
                                       json={"sales": "silent", "radar": False, "digest_enabled": True})
        self.assertEqual(saved.status, 200)
        self.assertEqual(self.service.calls[-1],
                         ("notification_update", 777, {"sales": "silent", "radar": False, "digest_enabled": True}))

    async def test_notification_test_and_connection_diagnostic_require_origin(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        denied = await self.client.post("/api/notifications/test", headers=signed, json={})
        self.assertEqual(denied.status, 403)
        origin = str(self.client.make_url("/").origin())
        headers = {**signed, "Origin": origin}
        tested = await self.client.post("/api/notifications/test", headers=headers, json={})
        self.assertEqual(tested.status, 200)
        self.assertEqual(self.service.calls[-1], ("notification_test", 777))
        checked = await self.client.post("/api/diagnostics/connection", headers=headers, json={})
        self.assertEqual(checked.status, 200)
        self.assertEqual(self.service.calls[-1], ("connection_check", 777))

    async def test_diagnostics_and_csv_export_use_signed_identity_and_safe_summary(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        diag = await self.client.get("/api/diagnostics?telegram_id=999", headers=signed)
        self.assertEqual(diag.status, 200)
        self.assertEqual(self.service.calls[-1], ("diagnostics", 777))
        exported = await self.client.get("/api/export/finance.csv?days=90", headers=signed)
        self.assertEqual(exported.status, 200)
        self.assertIn("text/csv", exported.headers.get("Content-Type", ""))
        self.assertIn("attachment;", exported.headers.get("Content-Disposition", ""))
        body = await exported.text()
        self.assertIn("Сделки с возвратом, сохранённая сумма", body)
        self.assertIn("Фактическая сумма возвратов;недоступно", body)
        self.assertEqual(self.service.calls[-1], ("finance", 777, 90))
        bad = await self.client.get("/api/export/finance.csv?days=31", headers=signed)
        self.assertEqual(bad.status, 400)

    async def test_plugin_operation_retry_requires_confirmation_and_uses_verified_identity(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        origin = str(self.client.make_url("/").origin())
        key = "55555555-5555-4555-8555-555555555555"
        denied = await self.client.post(f"/api/plugins/operations/{key}/retry", headers={**signed, "Origin": origin}, json={})
        self.assertEqual(denied.status, 400)
        accepted = await self.client.post(f"/api/plugins/operations/{key}/retry", headers={**signed, "Origin": origin}, json={"confirm": True})
        self.assertEqual(accepted.status, 202)
        self.assertEqual(self.service.calls[-1], ("plugin_operation_retry", 777, key))

    async def test_kosell_mapping_api_is_signed_user_scoped_and_same_origin_for_writes(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        listed = await self.client.get("/api/plugins/kosell/mappings?telegram_id=999", headers=signed)
        self.assertEqual(listed.status, 200)
        self.assertEqual(self.service.calls[-1], ("plugin_mappings", 777))
        body = {"playerok_item_id": "my-item", "kosell_product_id": 123, "duration_hours": 24, "currency": "RUB"}
        denied = await self.client.post("/api/plugins/kosell/mappings", headers=signed, json=body)
        self.assertEqual(denied.status, 403)
        origin = str(self.client.make_url("/").origin())
        invalid = await self.client.post("/api/plugins/kosell/mappings", headers={**signed, "Origin": origin},
                                         json={**body, "telegram_id": 999})
        self.assertEqual(invalid.status, 400)
        saved = await self.client.post("/api/plugins/kosell/mappings", headers={**signed, "Origin": origin}, json=body)
        self.assertEqual(saved.status, 201)
        self.assertEqual(self.service.calls[-1], ("plugin_mapping_add", 777, body))
        removed = await self.client.delete("/api/plugins/kosell/mappings/my-item", headers={**signed, "Origin": origin})
        self.assertEqual(removed.status, 200)
        self.assertEqual(self.service.calls[-1], ("plugin_mapping_remove", 777, "my-item"))

    async def test_kosell_offline_customer_routes_use_signed_identity_and_disable_caching(self):
        headers = {"Authorization": "tma " + signed_init_data()}
        buyers = await self.client.get(
            "/api/plugins/kosell/offline/buyers?search=po_&before=123&telegram_id=999", headers=headers)
        self.assertEqual(buyers.status, 200)
        self.assertEqual(buyers.headers.get("Cache-Control"), "no-store, private")
        self.assertEqual((await buyers.json())["buyers"][0]["buyer_ref"], "po_opaque")
        self.assertEqual(self.service.calls[-1], ("kosell_offline_buyers", 777, "po_", 123))

        account = await self.client.get(
            "/api/plugins/kosell/offline/account?product_id=77&buyer_ref=po_opaque", headers=headers)
        self.assertEqual(account.status, 200)
        self.assertEqual(account.headers.get("Cache-Control"), "no-store, private")
        self.assertEqual((await account.json())["account"]["login"], "private-login")
        self.assertEqual(self.service.calls[-1], ("kosell_offline_account", 777, 77, "po_opaque"))

        library = await self.client.get(
            "/api/plugins/kosell/offline/library?buyer_ref=po_opaque", headers=headers)
        self.assertEqual(library.headers.get("Cache-Control"), "no-store, private")
        self.assertEqual(self.service.calls[-1], ("kosell_offline_library", 777, "po_opaque"))

    async def test_retired_stars_api_endpoint_is_not_registered(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        response = await self.client.get("/api/stars", headers=signed)
        self.assertEqual(response.status, 404)

    async def test_plugin_manager_uses_signed_identity_and_secret_connect_requires_origin(self):
        signed = {"Authorization": "tma " + signed_init_data()}
        listed = await self.client.get("/api/plugins?telegram_id=999", headers=signed)
        self.assertEqual(listed.status, 200)
        self.assertEqual(self.service.calls[-1], ("plugins", 777))
        denied = await self.client.post("/api/plugins/kosell/connect", headers=signed,
                                        json={"api_key": "secret-api-key-123"})
        self.assertEqual(denied.status, 403)
        self.assertFalse(any(call[0] == "plugin_connect" for call in self.service.calls))
        origin = str(self.client.make_url("/").origin())
        invalid = await self.client.post("/api/plugins/kosell/connect", headers={**signed, "Origin": origin},
                                         json={"api_key": "secret-api-key-123", "telegram_id": 999})
        self.assertEqual(invalid.status, 400)
        connected = await self.client.post("/api/plugins/kosell/connect", headers={**signed, "Origin": origin},
                                           json={"api_key": "secret-api-key-123"})
        self.assertEqual(connected.status, 201)
        self.assertEqual(self.service.calls[-1], ("plugin_connect", 777, "<redacted>"))

    async def test_dynamic_quick_tunnel_origin_is_accepted_for_writes(self):
        self.service.mini_app_url = "https://fresh-river.trycloudflare.com"
        response = await self.client.post(
            "/api/auto-replies/toggle",
            json={"enabled": True},
            headers={
                "Authorization": "tma " + signed_init_data(),
                "Origin": "https://fresh-river.trycloudflare.com",
            },
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.service.calls[-1], ("auto_reply_toggle", 777, True))

        rejected = await self.client.post(
            "/api/auto-replies/toggle",
            json={"enabled": False},
            headers={
                "Authorization": "tma " + signed_init_data(),
                "Origin": "https://attacker.example",
            },
        )
        self.assertEqual(rejected.status, 403)

    async def test_write_api_requires_telegram_auth(self):
        origin = str(self.client.make_url("/").origin())
        response = await self.client.post("/api/actions/price", headers={"Origin": origin},
                                          json={"item_id": "x", "price": 100})
        self.assertEqual(response.status, 401)

    async def test_job_manager_deduplicates_active_action(self):
        manager = MiniAppJobManager()
        release = asyncio.Event()

        async def runner():
            await release.wait()
            return {"success": True}

        first = manager.start(777, "relist", runner, idempotency_key="once", request_hash=hashlib.sha256(b"once").hexdigest())
        second = manager.start(777, "relist", runner, idempotency_key="once", request_hash=hashlib.sha256(b"once").hexdigest())
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertTrue(second["reused"])
        self.assertIsNone(manager.get(888, first["job_id"]))
        release.set()
        await asyncio.sleep(0.02)
        self.assertEqual(manager.get(777, first["job_id"])["status"], "succeeded")
        third = manager.start(777, "relist", runner, idempotency_key="once", request_hash=hashlib.sha256(b"once").hexdigest())
        self.assertEqual(third["job_id"], first["job_id"])
        await manager.close()

    async def test_job_manager_marks_timed_out_job_as_failed(self):
        manager = MiniAppJobManager()
        never_finishes = asyncio.Event()

        async def runner():
            await never_finishes.wait()
            return {"success": True}

        started = manager.start(777, "analytics", runner, timeout_seconds=0.01)
        await asyncio.sleep(0.03)
        job = manager.get(777, started["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["result"]["error"], "job_timeout")
        await manager.close()

    async def test_job_manager_enforces_per_user_and_global_limits(self):
        from bot.miniapp.server import MiniAppJobLimitError

        manager = MiniAppJobManager(max_active_per_user=2, max_active_global=3, max_retained_jobs=5)
        release = asyncio.Event()

        async def runner():
            await release.wait()
            return {"success": True}

        first = manager.start(777, "relist", runner)
        second = manager.start(777, "bulk", runner)
        with self.assertRaises(MiniAppJobLimitError):
            manager.start(777, "analytics", runner)
        third = manager.start(888, "relist", runner)
        with self.assertRaises(MiniAppJobLimitError):
            manager.start(999, "relist", runner)
        self.assertEqual(len([j for j in manager._jobs.values() if j["status"] == "running"]), 3)
        release.set()
        await asyncio.sleep(0.02)
        self.assertEqual(manager.get(777, first["job_id"])["status"], "succeeded")
        self.assertEqual(manager.get(777, second["job_id"])["status"], "succeeded")
        self.assertEqual(manager.get(888, third["job_id"])["status"], "succeeded")
        await manager.close()

    async def test_job_manager_rejects_remote_listing_before_capacity_or_runner(self):
        from core.listing_safety import ListingPolicyError
        from core.permissions import Feature
        manager = MiniAppJobManager(max_active_per_user=1, max_active_global=1)
        calls = []
        async def runner():
            calls.append("runner")
            return {"success": True}
        for action, features in (("recreate", Feature.RECREATE_ITEMS.value),
                                 ("excel_listing", None),
                                 ("excel_listing", Feature.EXCEL_IMPORT_LISTING.value),
                                 ("excel_listing", Feature.EDIT_ITEMS.value + "," + Feature.RECREATE_ITEMS.value)):
            with self.assertRaises(ListingPolicyError):
                manager.start(777, action, runner, required_features=features)
        self.assertEqual(manager.recent_for_user(777), [])
        self.assertEqual(calls, [])
        # Explicit edit scope is independent; the synthetic job runs once.
        job = manager.start(777, "excel_listing", runner, required_features=Feature.EDIT_ITEMS.value)
        await asyncio.sleep(0.02)
        self.assertEqual(manager.get(777, job["job_id"])["status"], "succeeded")
        self.assertEqual(calls, ["runner"])
        await manager.close()

    async def test_job_manager_prunes_old_history_and_idempotency_together(self):
        now = [0.0]
        manager = MiniAppJobManager(max_active_per_user=2, max_active_global=2,
                                    max_retained_jobs=2, clock=lambda: now[0])

        async def runner():
            return {"success": True}

        first = manager.start(777, "first", runner, idempotency_key="one", request_hash=hashlib.sha256(b"one").hexdigest())
        await asyncio.sleep(0.01)
        self.assertEqual(manager.get(777, first["job_id"])["status"], "succeeded")
        second = manager.start(777, "second", runner, idempotency_key="two", request_hash=hashlib.sha256(b"two").hexdigest())
        await asyncio.sleep(0.01)
        self.assertEqual(manager.get(777, second["job_id"])["status"], "succeeded")
        # At capacity, the oldest completed result is discarded before a new job.
        third = manager.start(777, "third", runner, idempotency_key="three", request_hash=hashlib.sha256(b"three").hexdigest())
        self.assertIsNone(manager.get(777, first["job_id"]))
        await asyncio.sleep(0.01)
        self.assertEqual(manager.get(777, third["job_id"])["status"], "succeeded")
        self.assertEqual(len(manager._jobs), 2)
        await manager.close()


class TestMiniAppRateLimit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = Config(
            db_path=":memory:", owner_telegram_id=1, license_pepper="p" * 32,
            telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600,
            rate_limit_requests=10, rate_limit_window_seconds=10,
        )
        self.service = FakeService()
        self.client = TestClient(TestServer(create_app(self.config, self.service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_api_rate_limit_returns_429_after_limit(self):
        headers = {"Authorization": "tma " + signed_init_data(777)}
        statuses = []
        for _ in range(12):
            response = await self.client.get("/api/bootstrap", headers=headers)
            statuses.append(response.status)
        # The server floor is 10 requests per window; the 11th and 12th are limited.
        self.assertEqual(statuses[:10], [200] * 10)
        self.assertEqual(statuses[10:], [429, 429])
        body = await response.json()
        self.assertEqual(body["error"], "rate_limited")
        self.assertEqual(response.headers.get("Cache-Control"), "no-store, private")


if __name__ == "__main__":
    unittest.main()
