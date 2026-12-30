"""Synthetic backend + real Mini App frontend for H1 UI acceptance.

Usage (from repository root, project venv):
    python -m tests.ui.h1_mock_server --port 8765

The script serves the real ``bot/miniapp/server.py`` app and the real static
frontend from this checkout.  The service is an in-memory fake: no Telegram,
Playerok, live keys, buyer contacts or production SQLite are touched.

Scenario switching for pagination/partial/error checks:
    POST /__h1/control  {"scenario": "normal|wallet_partial|wallet_incomplete|
                                     wallet_rate_limit|wallet_forbidden|
                                     reviews_partial|reviews_error"}
    GET  /__h1/calls    -> recorded fake service calls (synthetic ids only)
    POST /__h1/reset    -> active store back to 1, scenario normal
"""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timedelta, timezone

from aiohttp import web

from bot.miniapp.server import create_app
from config import Config
from core.connections import ClientForbidden, ClientRateLimited
from tests.test_miniapp_server import FakeService, TOKEN, signed_init_data

H1_PORT = 8765
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def iso(delta_minutes: int = 0) -> str:
    return (NOW + timedelta(minutes=delta_minutes)).isoformat().replace("+00:00", "Z")


class H1SyntheticService(FakeService):
    """Deterministic synthetic data for the UI scenarios listed in issue #43 H1."""

    def __init__(self):
        super().__init__()
        self.active_connection = 1
        self.scenario = "normal"

    # ---- dashboard / stores -------------------------------------------------
    def miniapp_dashboard(self, telegram_id: int):
        self.calls.append(("dashboard", telegram_id, self.active_connection))
        connections = [
            {"id": 1, "label": "Основной магазин", "active": self.active_connection == 1,
             "status": "active", "updated_at": iso(-5)},
            {"id": 2, "label": "Второй магазин", "active": self.active_connection == 2,
             "status": "active", "updated_at": iso(-30)},
        ]
        revenue = 125400 if self.active_connection == 1 else 48900
        return {
            "plan": "ULTRA",
            "subscription_expires_at": iso(60 * 24 * 20),
            "features": [
                "items_list", "sales_stats", "new_sales", "new_messages", "autoreply",
                "excel_export", "excel_import_listing", "edit_items", "reconcile", "profit",
                "bulk_manage", "automation_repeat", "auto_delivery", "recreate_items",
                "competitor_prices", "operations_health", "plugins",
            ],
            "connections": connections,
            "active_connection_status": "active",
            "stats_visible": True,
            "stats_timezone": "Asia/Bishkek",
            "wallet_history_available": True,
            "sales": {
                "revenue": revenue,
                "confirmed_count": 42 if self.active_connection == 1 else 17,
                "waiting_count": 2,
                "waiting_total": 3000,
                "frozen_balance": 1500,
                "balance_at": iso(-10),
                "missing_price_count": 0,
            },
            "sales_sync_state": "done",
            "analytics_snapshot": {
                "collected_at": iso(-15), "items": 5, "views": 1840, "deals": 42,
            },
            "trial_available": False,
        }

    def miniapp_switch_connection(self, telegram_id: int, connection_id: int):
        self.calls.append(("switch_connection", telegram_id, connection_id))
        if connection_id not in {1, 2}:
            raise ValueError("invalid connection")
        self.active_connection = connection_id
        label = "Основной магазин" if connection_id == 1 else "Второй магазин"
        return {"active_connection_id": connection_id, "message": f"Аккаунт переключён: {label}."}

    # ---- charts / analytics -------------------------------------------------
    async def miniapp_sales_heatmap(self, telegram_id: int, days: int):
        self.calls.append(("sales_heatmap", telegram_id, days))
        weekdays = [
            {"day": "Пн", "sales": 12}, {"day": "Вт", "sales": 8},
            {"day": "Ср", "sales": 15}, {"day": "Чт", "sales": 6},
            {"day": "Пт", "sales": 10}, {"day": "Сб", "sales": 20},
            {"day": "Вс", "sales": 4},
        ]
        hours = [{"hour": h, "sales": (h * 3 + 2) % 9} for h in range(24)]
        return {
            "available": True, "days": days, "sales_count": 75, "hours": hours,
            "weekdays": weekdays, "timezone": "Asia/Bishkek",
            "note": "Синтетические данные H1: распределение по локальному времени.",
        }

    async def miniapp_analytics(self, telegram_id: int):
        self.calls.append(("analytics", telegram_id))
        items = [
            {"name": "PUBG Mobile · 120 UC", "status": "APPROVED", "views": 640,
             "conversion_percent": 3.4, "deals": 22, "deals_source": "playerok",
             "published_at": iso(-60 * 24 * 5), "views_delta": 40},
            {"name": "Brawl Stars · Brawl Pass", "status": "APPROVED", "views": 520,
             "conversion_percent": 2.5, "deals": 13, "deals_source": "local_history",
             "created_at": iso(-60 * 24 * 12), "views_delta": -10},
            {"name": "Standoff 2 · 500 Gold", "status": "APPROVED", "views": 310,
             "conversion_percent": 1.9, "deals": 6, "deals_source": "playerok",
             "published_at": iso(-60 * 24 * 20), "views_delta": 5},
            {"name": "Genshin Impact · Welkin", "status": "EXPIRED", "views": 220,
             "conversion_percent": 0.9, "deals": 2, "deals_source": "playerok",
             "published_at": iso(-60 * 24 * 40), "views_delta": 0},
            {"name": "Roblox · 800 Robux", "status": "APPROVED", "views": 150,
             "conversion_percent": 0.7, "deals": 1, "deals_source": "local_history",
             "created_at": iso(-60 * 24 * 2), "views_delta": 15},
            {"name": "Minecraft · Java лицензия", "status": "APPROVED", "views": 40,
             "conversion_percent": 0.0, "deals": 0, "deals_source": "playerok",
             "published_at": iso(-60 * 24 * 8), "views_delta": 2},
        ]
        return {
            "items_count": 6, "top_items": items, "views_total": 1880, "deals_total": 44,
            "local_deals_total": 14, "local_deals_items_count": 2, "expired_count": 1,
            "views_known_count": 6, "deals_known_count": 6, "conversion_percent": 2.34,
            "high_views_no_deals_count": 0, "catalog_source": "snapshot_cache",
            "catalog_cache_age_seconds": 900,
            "all_time": {
                "revenue": 125400, "sales_count": 42, "refund_count": 1,
                "refund_amount": 2500, "cancellation_count": 2,
                "cancellation_amount": 4100,
                "settlement": {"known_count": 42, "fee": 15400, "net": 110000,
                               "unknown_count": 0},
                "active_count": 2, "active_amount": 3000,
                "net_count": 30, "net_profit": 61250,
                "profit_sales_count": 42, "missing_cost": 10, "no_commission": 2,
                "actual_fee_count": 31, "estimated_fee_count": 9,
                "revenue_for_net": 98400, "commission": 12300,
                "revenue_net": 86100, "cost_for_net": 24850,
                "estimated_withdraw_fee": 2213,
                "withdraw_fee_percent": 2.6,
                "profit_after_withdrawal_estimate": 59037,
                "history_status": "done",
            },
        }

    async def miniapp_financials(self, telegram_id: int, period_days: int):
        self.calls.append(("finance", telegram_id, period_days))
        return {
            "period_days": period_days, "start_at": iso(-60 * 24 * period_days),
            "end_at": iso(), "timezone": "Asia/Bishkek",
            "sales": {"confirmed_count": 12, "revenue": 34500, "waiting_count": 2,
                      "waiting_total": 3000, "missing_price_count": 0},
            "profit": {"net_count": 9, "sales_count": 12, "missing_cost": 3,
                       "no_commission": 1, "actual_fee_count": 8, "estimated_fee_count": 1,
                       "revenue_for_net": 29000, "commission": 3600,
                       "revenue_net": 25400, "cost_for_net": 9100,
                       "net_profit": 16300, "estimated_withdraw_fee": 660,
                       "withdraw_fee_percent": 2.6,
                       "profit_after_withdrawal_estimate": 15640},
            "refunds": {"count": 1, "amount": 2500, "unknown_date_count": 0},
            "cancellations": {"count": 1, "amount": 2100, "unknown_date_count": 0},
        }

    async def miniapp_seller_intelligence(self, telegram_id: int):
        self.calls.append(("seller_intelligence", telegram_id))
        return {
            "forecast": {"available": True, "sales_next_7_days": 14,
                         "revenue_next_7_days": 35000, "last_7_sales": 12,
                         "previous_7_sales": 10, "change_percent": 20,
                         "confidence": "medium",
                         "disclaimer": "Синтетическая оценка для H1."},
            "insights": [{
                "title": "Высокий интерес без сделок",
                "message": "У одной карточки много просмотров и нет сделок.",
                "evidence": "просмотры 640, сделки 22", "severity": "warning",
            }],
            "analytics": {"metrics_age_seconds": 600, "metrics_collected_at": iso(-10),
                          "metrics_stale": False},
            "engine": "rules_v1",
        }

    async def miniapp_accounts_analytics(self, telegram_id: int, days: int):
        self.calls.append(("accounts_analytics", telegram_id, days))
        return {
            "accounts": [
                {"label": "Основной магазин", "visible": True, "sales_count": 12,
                 "refund_count": 1, "revenue": 34500, "profit": 16300},
                {"label": "Второй магазин", "visible": False},
            ],
            "aggregate": {"sales_count": 12, "revenue": 34500, "refund_amount": 2500,
                          "profit": 16300},
            "note": "Синтетическая сводка H1.",
        }

    # ---- items & dynamic listing form --------------------------------------
    async def miniapp_items(self, telegram_id: int, *, status: str = "ALL", page: int = 1):
        self.calls.append(("items", telegram_id, status, page))
        items = [
            {"id": "own-1", "name": "PUBG Mobile · 120 UC", "price": 1500,
             "status": "APPROVED", "views": 640, "deals": 22, "favorite": True,
             "folder": "Аккаунты", "tags": ["PUBG", "готов к выдаче"],
             "note": "Синтетическая карточка", "created_at": iso(-60 * 24 * 10),
             "published_at": iso(-60 * 24 * 9), "cost_price": 900,
             "photo_url": "https://cdn.playerok.com/products/good.png"},
            {"id": "own-2", "name": "Brawl Stars · Brawl Pass", "price": 790,
             "status": "APPROVED", "views": 520, "deals": 13,
             "folder": "Аккаунты", "tags": [], "note": "",
             "created_at": iso(-60 * 24 * 11),
             "photo_url": "https://cdn.playerok.com/products/broken.png"},
            {"id": "own-3", "name": "Standoff 2 · 500 Gold", "price": 450,
             "status": "APPROVED", "views": 310, "deals": 6,
             "folder": "Валюта", "tags": [], "note": "",
             "created_at": iso(-60 * 24 * 12),
             "photo_url": "http://cdn.playerok.com/products/unsafe.png"},
            {"id": "own-4", "name": "Genshin Impact · Welkin", "price": 590,
             "status": "EXPIRED", "views": 220, "deals": 2,
             "folder": "Валюта", "tags": [], "note": "",
             "created_at": iso(-60 * 24 * 13),
             "photo_url": "https://evil.example.test/products/not-playerok.png"},
        ]
        return {"items": items if page == 1 and status in {"ALL", "APPROVED"} else [],
                "page": page, "status": status, "total": 4,
                "has_previous": page > 1, "has_next": page == 1}

    async def miniapp_item_organization(self, telegram_id: int):
        return {"folders": [{"folder": "Аккаунты"}, {"folder": "Валюта"}]}

    async def miniapp_listing_catalog_games(self, telegram_id: int, query: str, mode: str = "create"):
        self.calls.append(("listing_games", telegram_id, query, mode))
        rows = [{"id": "game-1", "name": "PUBG Mobile"}, {"id": "game-2", "name": "Brawl Stars"}]
        query_norm = (query or "").lower()
        return {"items": [row for row in rows if query_norm in row["name"].lower()]}

    async def miniapp_listing_catalog_categories(self, telegram_id: int, game_id: str, mode: str = "create"):
        self.calls.append(("listing_categories", telegram_id, game_id, mode))
        return {"items": [{"id": "cat-1", "label": "Аккаунты"},
                          {"id": "cat-2", "label": "Пополнение UC"}]}

    async def miniapp_listing_catalog_obtaining(self, telegram_id: int, category_id: str, mode: str = "create"):
        self.calls.append(("listing_obtaining", telegram_id, category_id, mode))
        return {"items": [{"id": "ob-1", "name": "Передача вручную", "label": "Передача вручную"},
                          {"id": "ob-2", "name": "Выдача кода", "label": "Выдача кода"}]}

    async def miniapp_listing_catalog_options(self, telegram_id: int, category_id: str, mode: str = "create"):
        self.calls.append(("listing_options", telegram_id, category_id, mode))
        return {"items": [
            {"id": "reg-ru", "group": "Регион", "label": "Россия",
             "type": "SELECTOR", "field": "region", "value": "ru", "multiple": False},
            {"id": "reg-kz", "group": "Регион", "label": "Казахстан",
             "type": "SELECTOR", "field": "region", "value": "kz", "multiple": False},
            {"id": "plat-ios", "group": "Платформа", "label": "iOS",
             "type": "SWITCH", "field": "platform", "value": "ios", "multiple": True},
        ]}

    async def miniapp_listing_catalog_data_fields(
        self, telegram_id: int, category_id: str, obtaining_id: str, mode: str = "create",
    ):
        self.calls.append(("listing_data_fields", telegram_id, category_id, obtaining_id, mode))
        return {"items": [
            {"id": "region-1", "label": "Регион аккаунта", "required": True, "input_type": "INPUT"},
            {"id": "note-1", "label": "Комментарий", "required": False, "input_type": "TEXTAREA"},
        ]}

    # ---- competitors --------------------------------------------------------
    async def miniapp_competitors(self, telegram_id: int):
        self.calls.append(("competitors", telegram_id))
        return {"items": [
            {"id": 7, "label": "Конкурент · PUBG 120 UC", "item_id": "comp-1",
             "enabled": True, "last_price": 1450, "baseline_price": 1550,
             "threshold_percent": 5, "last_checked_at": iso(-20),
             "history": [{"price": 1450, "recorded_at": iso(-20)},
                         {"price": 1550, "recorded_at": iso(-60 * 18)}],
             "rule": {"own_item_id": "own-1", "own_item_name": "PUBG Mobile · 120 UC",
                      "strategy": "undercut", "adjustment": 50, "min_price": 1200,
                      "target_profit": 200, "auto_apply": True, "max_drop_percent": 10,
                      "max_daily_drop_percent": 10, "cooldown_minutes": 60}},
            {"id": 8, "label": "Конкурент · Brawl Pass", "item_id": "comp-2",
             "enabled": False, "last_price": 760, "baseline_price": 799,
             "threshold_percent": 7, "last_checked_at": iso(-120),
             "history": [], "rule": None},
        ]}

    async def miniapp_competitor_recommendations(self, telegram_id: int):
        self.calls.append(("competitor_recommendations", telegram_id))
        return {"items": [
            {"status": "ready", "watch_id": 7, "own_item_name": "PUBG Mobile · 120 UC",
             "suggested_price": 1400, "competitor_price": 1450,
             "current_price": 1500, "change": -100, "floor_price": 1200,
             "floor_limited": False, "message": ""},
            {"status": "unavailable", "watch_id": 8, "message": "Нет связи с товаром."},
        ]}

    async def miniapp_competitor_own_items(self, telegram_id: int, query: str):
        self.calls.append(("competitor_own_items", telegram_id, query))
        return {"items": [
            {"id": "own-1", "name": "PUBG Mobile · 120 UC"},
            {"id": "own-2", "name": "Brawl Stars · Brawl Pass"},
        ], "count": 2, "source": "cache", "truncated": False}

    # ---- wallet transactions ------------------------------------------------
    def _tx(self, row_id: str, idx: int, operation: str, direction: str, value: str,
            fee: str | None, status: str = "CONFIRMED") -> dict:
        return {"id": row_id, "operation": operation, "direction": direction,
                "value": value, "fee": fee, "status": status,
                "created_at": iso(-60 * 6 * idx), "provider": "Playerok",
                "status_description": "Синтетическая операция H1"}

    def _wallet_pages(self):
        base = [
            self._tx("tx-1", 1, "SELL", "in", 1500, 225),
            self._tx("tx-2", 2, "WITHDRAW", "out", 1000, 26),
            self._tx("tx-3", 3, "DEPOSIT", "in", 500, None),
            self._tx("tx-4", 4, "ITEM_PREMIUM_PRIORITY", "out", 50, None),
            self._tx("tx-5", 5, "SELL", "in", 790, 118.5),
            self._tx("tx-6", 6, "SELL", "out", 450, "invalid-fee"),
            self._tx("tx-7", 7, "REFERRAL_BONUS", "in", 100, None),
        ]
        if self.scenario == "wallet_partial":
            return {
                None: {"items": base[:2], "has_next": True, "end_cursor": "same",
                       "total": 7, "incomplete": False},
                "same": {"items": base[2:4], "has_next": True, "end_cursor": "same",
                         "total": 7, "incomplete": False},
            }
        if self.scenario == "wallet_incomplete":
            return {
                None: {"items": base[:2] + [{"operation": "SELL", "value": "100"}],
                       "has_next": False, "end_cursor": None, "total": 3,
                       "incomplete": True},
            }
        if self.scenario == "wallet_rate_limit":
            return {None: {"items": base[:4], "has_next": True, "end_cursor": "boom",
                           "total": 7, "incomplete": False}}
        if self.scenario == "wallet_forbidden":
            return {}
        return {
            None: {"items": base[:4], "has_next": True, "end_cursor": "w1",
                   "total": 7, "incomplete": False},
            "w1": {"items": base[2:6], "has_next": True, "end_cursor": "w2",
                   "total": 7, "incomplete": False},
            "w2": {"items": base[6:], "has_next": False, "end_cursor": None,
                   "total": 7, "incomplete": False},
        }

    async def miniapp_seller_transactions(self, telegram_id: int, cursor=None):
        self.calls.append(("seller_transactions", telegram_id, cursor))
        if self.scenario == "wallet_forbidden":
            raise ClientForbidden("synthetic 403", source="h1_synthetic")
        if self.scenario == "wallet_rate_limit" and cursor == "boom":
            raise ClientRateLimited("synthetic 429", retry_after=10)
        pages = self._wallet_pages()
        return pages.get(cursor, {"items": [], "has_next": False, "end_cursor": None,
                                  "total": 7, "incomplete": False})

    # ---- reviews ------------------------------------------------------------
    def _review(self, idx: int, rating: int, status: str = "APPROVED") -> dict:
        return {"id": f"rev-{idx}", "rating": rating, "status": status,
                "text": f"Синтетический отзыв №{idx}: всё прошло по описанию.",
                "item_name": "PUBG Mobile · 120 UC",
                "buyer_username": f"buyer_{idx}", "created_at": iso(-60 * 24 * idx)}

    async def miniapp_seller_reviews(self, telegram_id: int, cursor=None):
        self.calls.append(("seller_reviews", telegram_id, cursor))
        if self.scenario == "reviews_error":
            raise ClientRateLimited("synthetic reviews 429", retry_after=10)
        page1 = [self._review(1, 5), self._review(2, 4)]
        page2 = [self._review(2, 4), self._review(3, 5), self._review(4, 1, "DECLINED")]
        page3 = [self._review(5, 5), self._review(6, 4)]
        if self.scenario == "reviews_partial":
            return ({None: {"items": page1, "has_next": True, "end_cursor": "r2", "total": 6},
                     "r2": {"items": page2, "has_next": True, "end_cursor": "r2", "total": 6}}
                    .get(cursor, {"items": [], "has_next": False, "end_cursor": None, "total": 6}))
        pages = {
            None: {"items": page1, "has_next": True, "end_cursor": "r2", "total": 6},
            "r2": {"items": page2, "has_next": True, "end_cursor": "r4", "total": 6},
            "r4": {"items": page3, "has_next": False, "end_cursor": None, "total": 6,
                   "stale": False, "sync_status": {"synced_at": iso(-5)}},
        }
        return pages.get(cursor, {"items": [], "has_next": False, "end_cursor": None, "total": 6})

    # ---- account / tools ----------------------------------------------------
    async def miniapp_seller_account(self, telegram_id: int):
        self.calls.append(("seller_account", telegram_id))
        return {
            "account": {"username": "synthetic_seller", "role": "seller", "is_online": True,
                        "rating": 4.8, "reviews_count": 126, "is_blocked": False,
                        "has_frozen_balance": True, "can_publish_items": True,
                        "phone_linked": True, "has_confirmed_phone_number": True},
            "balance": {"available": 12300, "value": 13800},
            "balance_available": True,
        }

    def miniapp_team(self, telegram_id: int):
        self.calls.append(("team", telegram_id))
        return {"members": [{"id": 1, "member_telegram_id": 900001, "role": "operator",
                             "consent_status": "accepted"}]}

    def miniapp_team_invites(self, telegram_id: int):
        return {"invites": []}

    async def miniapp_auto_reply_config(self, telegram_id: int):
        return {"enabled": False, "rules": [], "paid_reply_text": "", "paid_reply_enabled": False,
                "event_replies": {}, "buyer_reminder_enabled": False,
                "buyer_reminder_interval_minutes": 1440, "buyer_reminder_text": ""}

    async def miniapp_deal_deadlines(self, telegram_id: int):
        return {"items": [{"item_name": "PUBG Mobile · 120 UC", "deal_id": "deal-1",
                           "due_at": iso(60), "seconds_remaining": 3600,
                           "urgency": "high", "stage": "paid"}],
                "active_paid": 1, "verified": 1, "urgent": 1, "overdue": 0,
                "unverified_timestamp": 0,
                "note": "Синтетические сроки H1."}


def build_app(service: H1SyntheticService):
    config = Config(
        db_path=":memory:", owner_telegram_id=777, license_pepper="p" * 32,
        telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600,
        rate_limit_requests=100_000, rate_limit_window_seconds=60,
    )
    app = create_app(config, service)

    async def control(request: web.Request) -> web.Response:
        body = await request.json()
        scenario = str(body.get("scenario") or "normal")
        allowed = {"normal", "wallet_partial", "wallet_incomplete", "wallet_rate_limit",
                   "wallet_forbidden", "reviews_partial", "reviews_error"}
        if scenario not in allowed:
            return web.json_response({"error": "unknown_scenario"}, status=400)
        service.scenario = scenario
        return web.json_response({"scenario": service.scenario})

    async def calls(request: web.Request) -> web.Response:
        return web.json_response({"calls": service.calls[-200:]})

    async def reset(request: web.Request) -> web.Response:
        service.scenario = "normal"
        service.active_connection = 1
        service.calls.clear()
        return web.json_response({"ok": True})

    app.router.add_post("/__h1/control", control)
    app.router.add_get("/__h1/calls", calls)
    app.router.add_post("/__h1/reset", reset)
    return app


async def main(port: int) -> None:
    service = H1SyntheticService()
    app = build_app(service)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    print(f"H1 mock server on http://127.0.0.1:{port} init_data={signed_init_data(777)}", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=H1_PORT)
    args = parser.parse_args()
    asyncio.run(main(args.port))