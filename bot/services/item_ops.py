"""Карточки товаров: список, правка, массовые операции, перевыставление (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Ограничения площадки (лимиты страниц, статусов и размеров массовых операций) объявлены здесь
рядом с кодом, который их применяет; торговые мутации не повторяются без проверки результата.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import secrets
import time
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.dialog_state import DIALOG_TTL, DialogState as _Dialog
from bot.formatting import fmt_money as _fmt_money
from bot.replies import GENERIC_ERROR, Reply
from bot.safe_value import safe_metric_int as _safe_metric_int
from core.listing_safety import QUANTITY_ITEM_NOTICE, is_quantity_item, QuantityItemError
from core.connections import (ClientAuthError, ClientError, ClientForbidden, ClientNotSent, ClientRateLimited,
                              ClientTransientError, ClientValidationError)
from core.permissions import AccessDenied, Feature
from database.repository import DealCostScopeChanged
from modules.customer_delivery import norm_name
from modules.excel import MAX_ROWS as EXCEL_MAX_ROWS, ITEM_STATUSES

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)

ITEM_STATUS_RE = re.compile(r"^[A-Z_]{3,30}$")
ITEMS_PAGE, ITEMS_MAX_PAGE = 20, 25
BULK_DESC_MAX = 100  # потолок одной операции /bulk_desc; /bulk_edit ограничен 50 карточками
_DESC_MODES = {"replace": "replace", "заменить": "replace", "append": "append", "добавить": "append",
               "prepend": "prepend", "начало": "prepend"}
BULK_DESC_HELP = ("📝 Массовое изменение описания (ULTRA)\n"
                  "/bulk_desc РЕЖИМ ВЫБОР | ТЕКСТ\n"
                  "Режим: replace (заменить), append (дописать в конец), prepend (добавить в начало).\n"
                  "Выбор: часть названия (от 3 символов) или id:ID1,ID2.\n"
                  "Пример: /bulk_desc replace +888 | Новое описание…\n"
                  f"До {BULK_DESC_MAX} товаров за раз; сначала предпросмотр, изменения — после подтверждения.")


class ItemOpsMixin:
    """Список карточек, правка, массовые операции и перевыставление."""

    async def miniapp_relist_preview(self, telegram_id: int, *, limit: int | None = None) -> dict:
        if self.relist is None:
            raise ValueError("relist_unavailable")
        ctx, connection_id, client = await self._api(telegram_id, Feature.RELIST_EXPIRED)
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 20):
            raise ValueError("Лимит EXPIRED должен быть целым числом от 1 до 20.")
        if limit is None:
            settings = await asyncio.to_thread(ctx.scope.get_settings) if hasattr(ctx, "scope") else {}
            requested = settings.get("relist_limit", 20)
        else:
            requested = limit
        expired, truncated = await self.relist.find_expired(client)
        if limit is not None:
            await asyncio.to_thread(ctx.scope.update_settings, {"relist_limit": requested})
        limit = self.relist.effective_limit(ctx, requested)
        chosen = expired[:limit]
        token = secrets.token_urlsafe(24)
        self._miniapp_relist_pending[int(telegram_id)] = {
            "token": token, "user_id": ctx.user_id, "connection_id": connection_id,
            "expires_at": time.monotonic() + 300, "found": len(expired),
            "item_ids": [str(item["id"]) for item in chosen if item.get("id")],
        }
        return {
            "confirmation_token": token, "expires_in": 300, "found": len(expired),
            "limit": limit, "requested_limit": requested, "truncated": bool(truncated),
            "items": [{"name": str(item.get("name") or item.get("id") or "Без названия")[:120],
                       "price": item.get("price")} for item in chosen],
            "message": ("Это массовое бесплатное повторное размещение только истёкших карточек. "
                        f"Сохранённый лимит: {requested}. В этом запуске — до {limit}. "
                        "Для первой проверки нового аккаунта действует защитный лимит 1 карточка. "
                        "Активные товары и платное поднятие в эту операцию не входят. "
                        "Перевыставляется исходная карточка; статус каждой позиции проверяется до и после публикации."),
        }
    async def miniapp_relist_run(self, telegram_id: int, confirmation_token: str) -> dict:
        tid = int(telegram_id)
        pending = self._miniapp_relist_pending.get(tid)
        if (not pending or not isinstance(confirmation_token, str)
                or not secrets.compare_digest(str(pending.get("token") or ""), confirmation_token)):
            raise ValueError("relist_preview_missing")
        self._miniapp_relist_pending.pop(tid, None)  # одноразовый токен: повторный POST невозможен
        if time.monotonic() > float(pending.get("expires_at") or 0):
            raise ValueError("relist_preview_expired")
        if tid in self._relist_running:
            raise ValueError("relist_already_running")
        self._relist_running.add(tid)
        self._relist_stop.discard(tid)
        try:
            ctx, connection_id, client = await self._api(tid, Feature.RELIST_EXPIRED)
            if ctx.user_id != pending["user_id"] or connection_id != pending["connection_id"]:
                raise ValueError("active_connection_changed")
            selected_item_ids = set(pending.get("item_ids") or [])
            if not selected_item_ids:
                return {"success": False, "found": 0, "limit": 20, "verified": [], "skipped": [],
                        "failed": [], "stopped": "В предпросмотре не было карточек для перевыставления."}
            report = await self.relist.run(
                ctx, client, min(20, len(selected_item_ids)), should_stop=lambda: tid in self._relist_stop,
                selected_item_ids=selected_item_ids,
            )
            failed = list(report.get("failed") or [])
            stopped = str(report.get("stopped") or "")[:200]
            return {
                "success": not failed and not stopped,
                "found": int(report.get("found") or 0), "limit": int(report.get("limit") or 1),
                "verified": list(report.get("verified") or [])[:5],
                "skipped": [[str(x[0])[:100], str(x[1])[:160]] for x in (report.get("skipped") or [])[:5]],
                "failed": [[str(x[0])[:100], str(x[1])[:160]] for x in failed[:5]],
                "stopped": stopped,
            }
        finally:
            self._relist_running.discard(tid)
            self._relist_stop.discard(tid)
    ITEMS_CURSOR_TTL_SECONDS = 120

    def _items_cursor_cache(self) -> dict:
        cache = getattr(self, "_items_cursors", None)
        if cache is None:
            cache = {}
            self._items_cursors = cache
        return cache

    def _items_cursor_key(self, ctx, connection_id: int, status: str, page_size: int) -> tuple:
        return (int(ctx.user_id), int(connection_id), str(status), int(page_size))

    def _items_cached_cursor(self, key: tuple, page: int):
        cache = self._items_cursor_cache()
        entry = cache.get(key)
        if not entry:
            return None
        if entry["expires"] <= time.monotonic():
            cache.pop(key, None)
            return None
        return entry["cursors"].get(int(page))

    def _items_remember_cursor(self, key: tuple, page: int, next_cursor, has_next: bool) -> None:
        cache = self._items_cursor_cache()
        entry = cache.get(key)
        now = time.monotonic()
        if not entry or entry["expires"] <= now:
            entry = {"expires": now + self.ITEMS_CURSOR_TTL_SECONDS, "cursors": {1: None}}
            cache[key] = entry
        else:
            entry["expires"] = now + self.ITEMS_CURSOR_TTL_SECONDS
        if has_next and next_cursor:
            entry["cursors"][int(page) + 1] = next_cursor
        else:
            for stale in [p for p in entry["cursors"] if p > int(page)]:
                entry["cursors"].pop(stale, None)
        if len(cache) > 500:
            oldest = min(cache, key=lambda k: cache[k]["expires"])
            cache.pop(oldest, None)

    async def _items_fetch_page(self, client, ctx, connection_id: int, status: str, number: int,
                                page_size: int, api_status: str | None) -> dict:
        """Читает страницу N, используя кэш курсоров; холодный прыжок идёт с первой страницы."""
        key = self._items_cursor_key(ctx, connection_id, status, page_size)
        cursor = self._items_cached_cursor(key, number)
        data: dict | None = None
        if cursor is not None:
            try:
                data = await client.list_my_items(api_status, cursor, page_size)
                self._items_remember_cursor(key, number, data.get("end_cursor"), bool(data.get("has_next")))
                return data
            except ClientError:
                self._items_cursor_cache().pop(key, None)
                cursor = None
        cursor = None
        for page_no in range(1, number + 1):
            data = await client.list_my_items(api_status, cursor, page_size)
            self._items_remember_cursor(key, page_no, data.get("end_cursor"), bool(data.get("has_next")))
            if page_no < number:
                next_cursor = data.get("end_cursor")
                if not data.get("has_next") or not next_cursor or next_cursor == cursor:
                    # Страниц меньше запрошенной: возвращаем последнюю доступную.
                    return {**data, "page": page_no}
                cursor = next_cursor
        return data or {"items": [], "has_next": False, "end_cursor": None, "total": None}

    async def miniapp_cached_items(self, telegram_id: int, *, query: str, connection_id: int) -> dict:
        """Local-only results never participate in live catalog mutations."""
        if (type(connection_id) is not int or not 1 <= connection_id < 2**63
                or not isinstance(query, str) or len(query) > 128
                or len(" ".join(query.split())) < 2 or any(ord(ch) < 32 for ch in query)):
            raise ValueError("invalid_catalog_query")

        def scope():
            ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST, audit=False)
            connection = ctx.scope.get_connection(connection_id)
            if (ctx.scope.connection_id != connection_id or connection is None
                    or connection.user_id != ctx.user_id or connection.status != "active"
                    or not connection.credentials_ref or not str(connection.playerok_account_id or "").strip()):
                raise AccessDenied("catalog_connection_changed", "Выберите проверенный аккаунт Playerok.")
            return ctx, connection

        ctx, connection = await asyncio.to_thread(scope)
        # Staff still see the existing authorized search projection. The new
        # store-wide observation breakdown awaits explicit staff store grants.
        result = await asyncio.to_thread(ctx.scope.items_cache_search_snapshot, query,
                                         include_observations=ctx.team_role is None)
        current, current_connection = await asyncio.to_thread(scope)
        if ((current.user_id, current.telegram_id, current.team_role, current.scope.connection_id)
                != (ctx.user_id, ctx.telegram_id, ctx.team_role, connection_id)
                or current_connection.playerok_account_id != connection.playerok_account_id
                or current_connection.credentials_ref != connection.credentials_ref):
            raise AccessDenied("catalog_connection_changed", "Активный аккаунт изменился.")
        # Even genuinely recent row observations cannot establish completeness.
        result.update({"connection_id": connection_id, "coverage": "unknown", "source": "local_cache"})
        for item in result["items"]:
            try:
                price = float(item["price"])
                item["price"] = round(price, 2) if math.isfinite(price) else None
            except (TypeError, ValueError, OverflowError):
                item["price"] = None
        return result

    async def miniapp_items(self, telegram_id: int, *, status: str = "ALL", page: int = 1) -> dict:
        """Read-only paginated own-items data for Mini App. Search is applied client-side to this page."""
        status = str(status or "ALL").strip().upper()
        if status != "ALL" and status not in ITEM_STATUSES:
            raise ValueError("invalid_item_status")
        number = max(1, min(int(page), ITEMS_MAX_PAGE))
        ctx, _connection_id, client = await self._api(telegram_id, Feature.ITEMS_LIST)
        data = await self._items_fetch_page(
            client, ctx, _connection_id, status, number, 24,
            None if status == "ALL" else status,
        )
        number = int(data.get("page") or number)
        raw_items = data.get("items") or []
        await asyncio.to_thread(ctx.scope.items_cache_upsert, raw_items)
        ids = [str(item.get("id") or "") for item in raw_items if item.get("id")]
        try:
            organizations = await asyncio.to_thread(ctx.scope.item_organization_map, ids)
        except Exception as error:  # noqa: BLE001
            log.warning("miniapp_item_organization_read: %s", type(error).__name__)
            organizations = {}

        items = []
        profit_ctx = self._optional_feature_context(telegram_id, Feature.PROFIT)
        cost_defaults = (await asyncio.to_thread(profit_ctx.scope.catalog_item_cost_defaults)
                         if profit_ctx is not None and profit_ctx.user_id == ctx.user_id
                         and profit_ctx.scope.connection_id == _connection_id else {})
        for item in raw_items:
            item_id = str(item.get("id") or "")
            if not item_id:
                continue
            org = organizations.get(item_id, {})
            price = item.get("price")
            try:
                parsed_price = float(price) if price is not None else None
                price_value = round(parsed_price, 2) if parsed_price is not None and math.isfinite(parsed_price) else None
            except (TypeError, ValueError, OverflowError):
                price_value = None
            items.append({
                "id": item_id[:128],
                "name": str(item.get("name") or "Без названия")[:180],
                "status": str(item.get("status") or "UNKNOWN")[:40].upper(),
                "price": price_value,
                "photo_url": item.get("photo_url"),
                **({"quantity_listing": True} if is_quantity_item(item) else {}),
                "views": _safe_metric_int(item.get("views_counter")),
                "deals": _safe_metric_int(item.get("deals_counter")),
                "cost_price": cost_defaults.get(item_id),
                "created_at": item.get("created_at"),
                "published_at": item.get("approval_date"),
                "favorite": bool(org.get("favorite")),
                "folder": str(org.get("folder") or "")[:80],
                "tags": [str(tag)[:40] for tag in (org.get("tags") or [])[:10]],
                "note": str(org.get("note") or "")[:300],
            })
        return {
            "items": items,
            "page": number,
            "page_size": 24,
            "total": data.get("total"),
            "has_next": bool(data.get("has_next")),
            "has_previous": number > 1,
            "status": status,
            "search_scope": "page",
        }
    def _bound_catalog_read_context(self, telegram_id: int, connection_id: int):
        ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
        if ctx.team_role is not None:
            raise AccessDenied("team_store_grant_required", "Доступ сотрудников к магазину пока недоступен.")
        ctx = ctx.for_connection(connection_id)
        row = ctx.scope.get_connection(connection_id)
        if (row is None or row.user_id != ctx.user_id or row.status != "active"
                or not row.credentials_ref or not str(row.playerok_account_id or "").strip()):
            raise AccessDenied("store_unverified", "Требуется проверенный магазин.")
        return ctx, row

    async def miniapp_bound_catalog_page(self, telegram_id: int, connection_id: int,
                                         *, status: str = "ALL", favorites_only: bool = False) -> dict:
        """One warm, explicit-store page for display only (#29 partial).

        No implicit active selector, cache upsert, connection recovery, or action IDs.
        """
        if type(connection_id) is not int or not 1 <= connection_id < 2**63:
            raise ValueError("invalid_connection_id")
        if not isinstance(status, str) or status not in {"ALL", *ITEM_STATUSES}:
            raise ValueError("invalid_item_status")
        if type(favorites_only) is not bool:
            raise ValueError("invalid_favorites_only")
        ctx, row = await asyncio.to_thread(self._bound_catalog_read_context, telegram_id, connection_id)
        client = self.connections.verified_cached_client(ctx, row)

        def recheck(current_ctx, current_row):
            if (current_ctx.user_id != ctx.user_id or current_ctx.telegram_id != ctx.telegram_id
                    or current_row.credentials_ref != row.credentials_ref
                    or current_row.playerok_account_id != row.playerok_account_id
                    or self.connections.verified_cached_client(current_ctx, current_row) is not client):
                raise AccessDenied("store_changed", "Магазин изменился. Повторите запрос.")

        data = await client.list_my_items(None if status == "ALL" else status, None, 24)
        current_ctx, current_row = await asyncio.to_thread(
            self._bound_catalog_read_context, telegram_id, connection_id)
        recheck(current_ctx, current_row)
        raw = data.get("items")
        if not isinstance(raw, list) or len(raw) > 24 or type(data.get("has_next")) is not bool:
            raise ValueError("invalid_catalog_page")
        ids = []
        for item in raw:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not 1 <= len(item["id"]) <= 128):
                raise ValueError("invalid_catalog_page")
            if item.get("owner_id") and item["owner_id"] != row.playerok_account_id:
                raise AccessDenied("store_mismatch", "Магазин изменился. Повторите запрос.")
            if status != "ALL" and item.get("status") != status:
                raise ValueError("invalid_catalog_page")
            ids.append(item["id"])
        favorites = await asyncio.to_thread(current_ctx.scope.catalog_page_favorites, ids)
        final_ctx, final_row = await asyncio.to_thread(
            self._bound_catalog_read_context, telegram_id, connection_id)
        recheck(final_ctx, final_row)
        items = []
        for item in raw:
            favorite = item["id"] in favorites
            if favorites_only and not favorite:
                continue
            name = item.get("name")
            item_status = item.get("status")
            items.append({"name": (name if isinstance(name, str) and name else "Без названия")[:180],
                          "status": item_status if isinstance(item_status, str) and item_status in ITEM_STATUSES else "UNKNOWN",
                          "favorite": favorite})
        return {"version": 1, "connection_id": connection_id, "status": status,
                "favorites_only": favorites_only, "items": items, "page": 1, "page_size": 24,
                "loaded_count": len(raw), "has_next": data["has_next"],
                "coverage": "first_page_only", "read_only": True}

    async def miniapp_cost_package(self, telegram_id: int, connection_id: int, package_text: str | None = None) -> dict:
        """Read-only local portability; never calls Playerok or applies changes."""
        from modules.cost_package import build_cost_package, parse_cost_package, preview_cost_package
        if type(connection_id) is not int or not 1 <= connection_id < 2**63:
            raise ValueError("invalid_connection_id")

        def binding():
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT, audit=False)
            # Reuse the verified selected-store binding added for peer comparison.
            selection = ctx.scope.competitor_comparison_binding() if ctx.team_role is None else None
            if selection is None or ctx.scope.connection_id != connection_id or selection[0] != connection_id:
                raise AccessDenied("cost_package_scope_changed", "Выберите проверенный собственный магазин.")
            row=ctx.scope.get_connection(connection_id)
            if (row is None or row.status!="active" or row.playerok_account_id!=selection[1]
                    or row.credentials_ref!=selection[2]):
                raise AccessDenied("cost_package_scope_changed", "Выберите проверенный собственный магазин.")
            return ctx, (ctx.user_id,ctx.telegram_id,ctx.plan,selection,row.updated_at)

        def read():
            ctx, original = binding()
            if package_text is None:
                result = build_cost_package(ctx.scope.cost_package_rows(), self.repo.now_iso())
            else:
                items = parse_cost_package(package_text)
                cached, defaults = ctx.scope.cost_package_preview_rows([row["item_id"] for row in items])
                result = {"items":preview_cost_package(items,cached,defaults),
                          "coverage":"local_cache_unknown", "read_only":True}
            _, current = binding()
            if current != original:
                raise AccessDenied("cost_package_scope_changed","Магазин или права изменились. Повторите запрос.")
            return {"connection_id":connection_id,**result}

        return await asyncio.to_thread(read)

    @staticmethod
    def _rub_cost(value) -> float:
        text = str(value).strip().replace(",", ".")
        if not re.fullmatch(r"[0-9]{1,12}(?:[.][0-9]{1,2})?", text):
            raise ValueError("invalid_cost")
        return float(Decimal(text))

    async def miniapp_cost_preview(self, telegram_id: int, items) -> dict:
        if not isinstance(items, list) or not 1 <= len(items) <= 20:
            raise ValueError("invalid_cost_batch")
        costs = {}
        for row in items:
            if not isinstance(row, dict) or set(row) != {"id", "cost_price"}:
                raise ValueError("invalid_cost_batch")
            key = row["id"]
            if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key) or key in costs:
                raise ValueError("invalid_cost_batch")
            costs[key] = self._rub_cost(row["cost_price"])
        ctx, connection, client = await self._api(telegram_id, Feature.PROFIT)
        if connection != ctx.scope.connection_id:
            raise ValueError("stale_preview")
        rows = []
        for key, cost in costs.items():
            item = await client.get_item(key)
            if item.get("id") != key:
                raise ValueError("invalid_cost_batch")
            before = await asyncio.to_thread(ctx.scope.catalog_item_cost, key)
            rows.append({"id": key, "name": str(item.get("name") or "")[:140], "cost_price": cost,
                         "old_cost": before["cost_price_rub"] if before else None, "before": before})
        token = self._local_preview(ctx, "cost", rows)
        return {"confirmation_token": token, "items": [
            {k: v for k, v in row.items() if k != "before"} for row in rows]}

    async def miniapp_cost_confirm(self, telegram_id: int, token) -> dict:
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.PROFIT)
        rows = self._local_preview(ctx, "cost", token=token)
        await asyncio.to_thread(ctx.scope.apply_cost_preview, rows)
        corrected = await asyncio.to_thread(ctx.scope.apply_item_costs,
                                            {row["id"]: row["cost_price"] for row in rows}, selected_only=True)
        return {"saved": len(rows), "corrected_sales": corrected}

    def _current_item_cost_context(self, telegram_id: int, binding: dict):
        """Fail closed if the authorized shop or grant changed since request admission."""
        try:
            ctx, current = self._cost_context(telegram_id)
            if current != binding:
                raise DealCostScopeChanged
            return ctx
        except (DealCostScopeChanged, AccessDenied):
            raise ValueError("stale_preview") from None

    def _commit_item_cost(self, telegram_id: int, binding: dict, item_key: str,
                          amount: float | None) -> tuple[bool, int]:
        # Reauthorize in the actual synchronous writer. The repository also
        # rechecks the binding inside the write lock before changing any rows.
        ctx = self._current_item_cost_context(telegram_id, binding)
        try:
            return ctx.scope.set_verified_item_cost(binding, item_key, amount)
        except DealCostScopeChanged:
            raise ValueError("stale_preview") from None

    async def miniapp_item_cost_set(self, telegram_id: int, item_id: str, cost_price) -> dict:
        """Себестоимость собственной карточки в текущем аккаунте; None очищает значение."""
        item_key = str(item_id or "").strip()
        if not item_key or len(item_key) > 128 or any(ch.isspace() for ch in item_key):
            raise ValueError("Некорректный ID карточки.")
        amount = None if cost_price is None or cost_price == "" else self._rub_cost(cost_price)
        try:
            _, binding = await asyncio.to_thread(self._cost_context, telegram_id)
        except DealCostScopeChanged:
            raise ValueError("stale_preview") from None
        if binding["connection_id"] is None:
            raise ValueError("stale_preview")
        ctx, connection_id, client = await self._api(telegram_id, Feature.PROFIT)
        # Bind the actual client context to the pre-await actor/store. The
        # selected store and grant can change while the client is acquired.
        if (ctx.user_id != binding["user_id"] or ctx.scope.user_id != binding["user_id"]
                or ctx.scope.connection_id != binding["connection_id"] or connection_id != binding["connection_id"]
                or ctx.telegram_id != binding["actor"] or ctx.team_role != binding["role"]
                or ctx.plan is None or ctx.plan.value != binding["plan"] or ctx.is_owner != binding["service_owner"]):
            raise ValueError("stale_preview")
        await asyncio.to_thread(self._current_item_cost_context, telegram_id, binding)
        # The read port verifies ownership; no marketplace writes.
        item = await client.get_item(item_key)
        if not isinstance(item, dict) or item.get("id") != item_key:
            raise ValueError("invalid_cost_batch")
        changed, corrected = await asyncio.to_thread(self._commit_item_cost, telegram_id, binding, item_key, amount)
        if amount is None:
            message = "Настройка себестоимости удалена; история продаж сохранена." if changed else "Для этой карточки себестоимость не была задана."
        else:
            message = (f"Себестоимость сохранена для карточки; обновлено продаж без ручной себестоимости: {corrected}. "
                       "Для новых продаж нужна подтверждённая дата сделки.")
        return {"success": True, "cost_price": amount, "message": message}

    async def miniapp_bulk_promotion_preview(self, telegram_id: int, item_ids: list[str]) -> dict:
        """Build a one-time paid-promotion preview for up to 50 owned active cards."""
        if not isinstance(item_ids, list) or not 1 <= len(item_ids) <= 50:
            raise ValueError("Выберите от 1 до 50 карточек.")
        ids = [str(value).strip() for value in item_ids]
        if (any(not value or len(value) > 128 or any(ch.isspace() for ch in value) for value in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("ID карточек должны быть непустыми и уникальными.")

        ctx, connection_id, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
        per_item: dict[str, dict[str, dict[str, Any]]] = {}
        item_names: dict[str, str] = {}
        for item_id in ids:
            item = await client.get_item(item_id)  # подтверждает владение и актуальный статус
            if str(item.get("status") or "").upper() != "APPROVED":
                raise ValueError(f"Карточка «{str(item.get('name') or item_id)[:80]}» не активна. Продвигать можно только опубликованные товары.")
            page = await client.get_promotion_options(item_id)
            options = page.get("options") if isinstance(page, dict) else None
            if not isinstance(options, list):
                raise ValueError("Playerok вернул некорректные варианты продвижения.")
            page_name = page.get("item_name") if isinstance(page, dict) else None
            item_names[item_id] = str(item.get("name") or page_name or item_id)[:100]
            normalized: dict[str, dict[str, Any]] = {}
            for option in options:
                if not isinstance(option, dict):
                    continue
                option_id = str(option.get("id") or "").strip()
                if not option_id or len(option_id) > 128 or any(ch.isspace() for ch in option_id) or option.get("is_free"):
                    continue
                try:
                    price = Decimal(str(option.get("price") or ""))
                except (InvalidOperation, TypeError, ValueError):
                    continue
                if not price.is_finite() or price <= 0 or price > Decimal("1000000000000"):
                    continue
                normalized[option_id] = {
                    "id": option_id, "name": str(option.get("name") or option.get("type") or "Продвижение")[:120],
                    "type": str(option.get("type") or "")[:40],
                    "period_days": option.get("period_days"), "price": price,
                }
            per_item[item_id] = normalized
            await asyncio.sleep(0.05)

        common_ids = set.intersection(*(set(rows) for rows in per_item.values())) if per_item else set()
        choices = []
        for option_id in sorted(common_ids):
            rows = [per_item[item_id][option_id] for item_id in ids]
            if len({row["type"] for row in rows}) > 1:
                continue
            total = sum((row["price"] for row in rows), Decimal("0"))
            choices.append({
                "id": option_id, "name": rows[0]["name"], "type": rows[0]["type"],
                "period_days": rows[0]["period_days"], "total_price": format(total, "f"),
                "items": [{"item_id": item_id, "name": item_names[item_id],
                           "price": format(per_item[item_id][option_id]["price"], "f")} for item_id in ids],
            })
        if not choices:
            raise ValueError("У выбранных карточек нет общего платного тарифа. Выберите карточки с совместимыми вариантами продвижения.")
        balance = await client.get_balance()
        try:
            available = Decimal(str(balance.get("available") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("Не удалось прочитать доступный баланс Playerok.") from None
        if not available.is_finite() or available < 0:
            raise ValueError("Playerok вернул некорректный доступный баланс.")

        now = time.monotonic()
        for token, old in list(self._miniapp_bulk_promotion_pending.items()):
            if old.get("expires", 0) <= now or old.get("telegram_id") == int(telegram_id):
                self._miniapp_bulk_promotion_pending.pop(token, None)
        token = secrets.token_hex(16)
        self._miniapp_bulk_promotion_pending[token] = {
            "telegram_id": int(telegram_id), "user_id": int(ctx.user_id),
            "connection_id": int(connection_id), "item_ids": ids, "item_names": item_names,
            "per_item": {item_id: {option_id: format(row["price"], "f")
                                   for option_id, row in options.items()}
                         for item_id, options in per_item.items()},
            "choices": {choice["id"]: choice for choice in choices},
            "expires": now + 300,
        }
        while len(self._miniapp_bulk_promotion_pending) > 100:
            self._miniapp_bulk_promotion_pending.pop(next(iter(self._miniapp_bulk_promotion_pending)))
        return {"ready": True, "confirmation_token": token, "count": len(ids),
                "available_balance": format(available, "f"), "options": choices,
                "note": "Это платное разовое продвижение. Ничего не списано до отдельного подтверждения."}
    async def miniapp_bulk_promotion_confirm(
        self, telegram_id: int, token: str, priority_status_id: str, request_id: str,
    ) -> dict:
        """Revalidate the whole batch and available balance, then charge selected cards once each."""
        token = str(token or "").strip()
        priority_status_id = str(priority_status_id or "").strip()
        request_id = str(request_id or "").strip()
        if (not re.fullmatch(r"[a-f0-9]{32}", token)
                or not priority_status_id or len(priority_status_id) > 128
                or any(ch.isspace() for ch in priority_status_id)
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", request_id)):
            raise ValueError("Некорректное подтверждение массового продвижения.")
        pending = self._miniapp_bulk_promotion_pending.get(token)
        if not pending or pending.get("telegram_id") != int(telegram_id):
            raise ValueError("Предпросмотр истёк или принадлежит другому пользователю. Создайте его заново.")
        self._miniapp_bulk_promotion_pending.pop(token, None)  # consume before first await; no double-click replay
        if time.monotonic() > pending.get("expires", 0):
            raise ValueError("Предпросмотр истёк. Создайте его заново.")
        choice = pending.get("choices", {}).get(priority_status_id)
        if not isinstance(choice, dict):
            raise ValueError("Выбранный тариф отсутствует в предпросмотре. Создайте его заново.")
        ctx, connection_id, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
        if (int(ctx.user_id) != int(pending.get("user_id", -1))
                or int(connection_id) != int(pending.get("connection_id", -1))):
            raise ValueError("Активный аккаунт Playerok изменился после предпросмотра. Создайте его заново.")

        validated_prices: dict[str, Decimal] = {}
        for item_id in pending["item_ids"]:
            item = await client.get_item(item_id)
            if str(item.get("status") or "").upper() != "APPROVED":
                raise ValueError(f"Карточка «{pending['item_names'].get(item_id, item_id)}» больше не активна. Ничего не куплено.")
            page = await client.get_promotion_options(item_id)
            option = next((row for row in page.get("options", [])
                           if isinstance(row, dict) and str(row.get("id") or "") == priority_status_id), None)
            if option is None or option.get("is_free"):
                raise ValueError("Тариф изменился или больше недоступен. Ничего не куплено; создайте предпросмотр заново.")
            try:
                price = Decimal(str(option.get("price") or ""))
            except (InvalidOperation, TypeError, ValueError):
                raise ValueError("Playerok вернул некорректную цену. Ничего не куплено.") from None
            expected = Decimal(str(pending["per_item"][item_id][priority_status_id]))
            if not price.is_finite() or price <= 0 or price != expected:
                raise ValueError("Цена продвижения изменилась после предпросмотра. Ничего не куплено; обновите расчёт.")
            validated_prices[item_id] = price
            await asyncio.sleep(0.05)
        total = sum(validated_prices.values(), Decimal("0"))
        if total != Decimal(str(choice["total_price"])):
            raise ValueError("Итоговая сумма изменилась. Ничего не куплено; создайте предпросмотр заново.")
        balance = await client.get_balance()
        try:
            available = Decimal(str(balance.get("available") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("Не удалось проверить баланс. Ничего не куплено.") from None
        if not available.is_finite() or available < total:
            raise ValueError(f"Недостаточно баланса Playerok. Нужно {total} ₽, доступно {available} ₽. Ничего не куплено.")
        if not await asyncio.to_thread(ctx.scope.claim_event, "miniapp_bulk_promotion", request_id):
            return {"status": "duplicate", "message": "Этот пакет уже обрабатывался. Проверьте карточки и историю кошелька перед повтором."}

        succeeded: list[str] = []
        failed: list[str] = []
        unknown = False
        for index, item_id in enumerate(pending["item_ids"]):
            try:
                result = await client.purchase_promotion(item_id, priority_status_id)
            except ClientNotSent as error:
                failed.append(f"{pending['item_names'].get(item_id, item_id)}: запрос не отправлен ({type(error).__name__})")
                await asyncio.to_thread(ctx.scope.log, "miniapp_bulk_promotion", "not_sent",
                                        f"item={item_id};{type(error).__name__}")
                break
            except Exception as error:  # noqa: BLE001 — исход списания неизвестен; никогда не продолжаем пакет
                unknown = True
                failed.append(f"{pending['item_names'].get(item_id, item_id)}: исход неизвестен ({type(error).__name__})")
                await asyncio.to_thread(ctx.scope.log, "miniapp_bulk_promotion", "unknown",
                                        f"item={item_id};{type(error).__name__}")
                break
            status = str(result.get("status") or "unknown")
            if status == "confirmed":
                succeeded.append(item_id)
                await asyncio.to_thread(ctx.scope.log, "miniapp_bulk_promotion", "confirmed",
                                        f"item={item_id};price={validated_prices[item_id]}")
            else:
                unknown = True
                failed.append(f"{pending['item_names'].get(item_id, item_id)}: Playerok не подтвердил списание/продвижение")
                await asyncio.to_thread(ctx.scope.log, "miniapp_bulk_promotion", "unknown", f"item={item_id}")
                break
            if index + 1 < len(pending["item_ids"]):
                await asyncio.sleep(self.api_pause)
        remaining = len(pending["item_ids"]) - len(succeeded) - len(failed)
        status = "confirmed" if len(succeeded) == len(pending["item_ids"]) else "unknown" if unknown else "partial"
        if status == "confirmed":
            message = f"Продвижение подтверждено для {len(succeeded)} карточек. Списано {sum(validated_prices[item_id] for item_id in succeeded)} ₽."
        else:
            message = (f"Продвижение завершено частично: {len(succeeded)} из {len(pending['item_ids'])}. "
                       f"Следующие карточки не тронуты: {remaining}. "
                       + ("По последней операции исход неизвестен — проверьте Playerok и кошелёк до любых повторов." if unknown
                          else "Пакет остановлен после ошибки; проверьте результат перед новым запуском."))
        return {"status": status, "message": message, "succeeded": len(succeeded),
                "failed": failed, "remaining": remaining}
    async def miniapp_bulk_preview(self, telegram_id: int, item_ids: list[str], field: str, value: str) -> dict:
        if not isinstance(item_ids, list) or not 1 <= len(item_ids) <= 50 \
                or any(not isinstance(item_id, str) for item_id in item_ids):
            raise ValueError("Выберите от 1 до 50 товаров.")
        reply = await self.bulk_edit_preview(telegram_id, ",".join(item_ids), field, value)
        token = ""
        if reply.menu and len(reply.menu) >= 1:
            callback = str(reply.menu[0][1])
            if callback.startswith("bulk_go_"):
                token = callback.removeprefix("bulk_go_")
        if not token:
            return {"ready": False, "message": reply.text[:3000]}
        return {"ready": True, "preview": reply.text[:3000], "confirmation_token": token,
                "expires_in_seconds": 300}
    async def miniapp_bulk_confirm(self, telegram_id: int, token: str) -> dict:
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{16}", token):
            raise ValueError("invalid_bulk_confirmation")
        reply = await self.bulk_edit_confirm(telegram_id, token)
        completed = reply.text.startswith("🧰 Массовая операция завершена:")
        return {"success": completed, "message": reply.text[:3000]}
    def cost_item_apply(self, telegram_id: int, arg: str) -> Reply:
        """Запоминает себестоимость товара и явно применяет её к имеющимся продажам."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
            if ctx.scope.connection_id is None:
                return Reply("Выберите аккаунт Playerok для изменения себестоимости товара.")
            pk, _, raw = (arg or "").partition("_")
            ref = ctx.scope.get_deal_ref(int(pk))
            amount = Decimal(raw)
            if ref is None or not ref["item_id"] or not amount.is_finite() or amount < 0 or amount >= Decimal("1000000000000"):
                raise ValueError
            settings = ctx.scope.get_settings()
            costs = dict(settings.get("cost_by_item") or {})
            if len(costs) >= 500 and ref["item_id"] not in costs:
                return Reply("Слишком много товаров с запомненной себестоимостью.")
            ctx.scope.set_catalog_item_cost_default(ref["item_id"], float(amount), float(amount), "RUB")
            costs[str(ref["item_id"])] = float(amount)
            ctx.scope.update_settings({"cost_by_item": costs})
            done = ctx.scope.apply_item_costs({str(ref["item_id"]): float(amount)}, selected_only=True)
            ctx.scope.log("cost_item_set", "ok", f"applied={done}")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (ValueError, TypeError, InvalidOperation):
            return Reply("Не удалось сохранить. Откройте «🧾 Продажи и себестоимость» заново.")
        name = " ".join(str(ref["item_name"] or "").split())[:50]
        return Reply(f"✅ Для «{name}» запомнила себестоимость {_fmt_money(float(amount))}.\n"
                     f"Проставлено в продажах выбранного товара без ручной себестоимости: {done}. В новых продажах без записанной себестоимости укажите её отдельно.")
    async def items_list(self, telegram_id: int, status: str = "ALL", page: str | int = 1) -> Reply:
        status = (status or "ALL").strip().upper()
        if status != "ALL" and not ITEM_STATUS_RE.fullmatch(status):
            return Reply("Формат: /items [СТАТУС] [СТРАНИЦА], например /items EXPIRED 2")
        try:
            number = max(1, min(int(page), ITEMS_MAX_PAGE))
        except (TypeError, ValueError):
            number = 1
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.ITEMS_LIST)
            data = await self._items_fetch_page(
                client, ctx, _cid, status, number, ITEMS_PAGE,
                None if status == "ALL" else status,
            )
            if int(data.get("page") or number) < number:
                last_page = int(data.get("page") or number)
                return Reply(f"Страниц меньше {number}. Последняя: {last_page}.",
                             ((f"◀ Страница {last_page}", f"items_{status}_{last_page}"),))
            number = int(data.get("page") or number)
        except Exception as error:   # noqa: BLE001
            return await self._api_error(telegram_id, error)
        # Сохраняем только публичную метаинформацию собственных карточек для CRM/избранного.
        # Это не заменяет синхронизацию и не записывает описания или данные выдачи.
        try:
            await asyncio.to_thread(ctx.scope.items_cache_upsert, data["items"])
            org_map = await asyncio.to_thread(ctx.scope.item_organization_map,
                                             [str(item.get("id") or "") for item in data["items"]])
        except Exception as error:
            log.warning("items_organization_read: %s", type(error).__name__)
            org_map = {}
        head = f"📦 МОИ ТОВАРЫ ({'все' if status == 'ALL' else status}), стр. {number}"
        if data["total"] is not None:
            head += f", всего {data['total']}"
        lines = [head, "👇 Под каждой карточкой есть отдельная кнопка «Скопировать ID». Она копирует только ID выбранного товара."]
        copy_buttons: list[tuple[str, str]] = []
        for item_index, item in enumerate(data["items"], start=1):
            item_id = str(item.get("id") or "—")
            name = str(item.get("name") or "Без названия")[:52]
            price = (format(float(item["price"]), "g") + " ₽") if isinstance(item.get("price"), (int, float)) else "цена не указана"
            organization = org_map.get(item_id, {})
            created = str(item.get("created_at") or "")[:16].replace("T", " ") or "нет данных"
            published = str(item.get("approval_date") or "")[:16].replace("T", " ") or "нет данных"
            folder = str(organization.get("folder") or "")
            tags = ", ".join(organization.get("tags") or [])
            crm = (f"\n  📁 {folder}" if folder else "") + (f" · 🏷 {tags}" if tags else "")
            if is_quantity_item(item):
                price += " за минимальный заказ"
            lines.append(f"• {'⭐ ' if organization.get('favorite') else ''}{name} — {price} [{item.get('status') or 'UNKNOWN'}]"
                         f"\n  🆔 {item_id}\n  Создан: {created} UTC · Опубликован: {published} UTC{crm}")
            if item_id != "—" and len(item_id) <= 40:
                copy_buttons.append((f"📋 ID · {item_index}", f"copy:{item_id}"))
                copy_buttons.append(("⭐ Убрать" if organization.get("favorite") else "⭐ В избранное",
                                     f"m:items:fav:{item_id}"))
                copy_buttons.append(("🏷 Категория", f"m:items:org:{item_id}"))
        if not data["items"]:
            lines.append("Товаров не найдено.")
        menu = []
        if number > 1:
            menu.append(("◀ Назад", f"items_{status}_{number - 1}"))
        if data["has_next"]:
            menu.append(("Вперёд ▶", f"items_{status}_{number + 1}"))
        menu += copy_buttons
        menu += [("Активные", "items_APPROVED_1"), ("Истёкшие", "items_EXPIRED_1"), ("Все", "items_ALL_1")]
        return Reply("\n".join(lines), tuple(menu))
    async def edit_item(self, telegram_id: int, item_id: str, field: str, value: str, progress=None) -> Reply:
        """Редактирует одну собственную карточку после явной команды пользователя."""
        item_id = (item_id or "").strip()
        field = (field or "").strip().lower()
        value = (value or "").strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            return Reply("Формат: /edit_item ID name|price|description ЗНАЧЕНИЕ")
        if field not in {"name", "price", "description"} or not value:
            return Reply("Поле: name, price или description. Пример: /edit_item ID price 250")
        changes: dict[str, object]
        if field == "price":
            try:
                amount = Decimal(value.replace(" ", "").replace(",", "."))
                if not amount.is_finite() or amount < 0 or amount > Decimal("1000000000000"):
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                return Reply("Цена должна быть числом от 0 до 1 000 000 000 000.")
            changes = {"price": float(amount)}
        elif field == "name":
            if len(value) > 200:
                return Reply("Название слишком длинное (максимум 200 символов).")
            changes = {"name": value}
        else:
            if len(value) > 10000:
                return Reply("Описание слишком длинное (максимум 10 000 символов).")
            changes = {"description": value}
        try:
            if progress:
                await progress("🔐 Проверяю доступ к карточке и подключение…")
            _ctx, _cid, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
            if field == "price" and is_quantity_item(await client.get_item(item_id)):
                return Reply(QUANTITY_ITEM_NOTICE)
            if progress:
                await progress("✏️ Отправляю изменение в Playerok…")
            updated = await client.edit_item(item_id, changes)
            if progress:
                await progress("✅ Playerok подтвердил изменение — готовлю результат…")
            label = {"name": "Название", "price": "Цена", "description": "Описание"}[field]
            shown = _fmt_money(float(updated.get("price"))) if field == "price" and updated.get("price") is not None else value
            return Reply(f"✅ Карточка обновлена.\nID: {item_id}\n{label}: {shown}\nСтатус: {updated.get('status') or 'неизвестен'}")
        except QuantityItemError:
            return Reply(QUANTITY_ITEM_NOTICE)
        except ClientValidationError:
            if field == "price":
                return Reply("⚠️ Playerok отклонил новую цену. Проверьте допустимый диапазон для этой карточки: площадка может не разрешать цену выше установленной или требовать другой шаг цены. Карточка не изменена.")
            return Reply("⚠️ Playerok отклонил введённые данные. Проверьте формат и ограничения поля (длину и допустимые значения). Карточка не изменена.")
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)
    async def bulk_edit_preview(self, telegram_id: int, raw_ids: str, field: str, value: str) -> Reply:
        """Создаёт одноразовое подтверждение пакетной правки; до подтверждения ничего не меняет."""
        ids = [part.strip() for part in (raw_ids or "").split(",") if part.strip()]
        field, value = (field or "").strip().lower(), (value or "").strip()
        if not ids or len(ids) > 50:
            return Reply("Укажите от 1 до 50 ID через запятую. Пример: /bulk_edit ID1,ID2 price 250")
        if len(set(ids)) != len(ids) or any(len(item_id) > 128 or any(ch.isspace() for ch in item_id) for item_id in ids):
            return Reply("ID должны быть уникальными, без пробелов; максимальная длина ID — 128 символов.")
        if field not in {"name", "price", "description"} or not value:
            return Reply("Поле: name, price или description. Пример: /bulk_edit ID1,ID2 price 250")
        if field == "price":
            try:
                amount = Decimal(value.replace(" ", "").replace(",", "."))
                if not amount.is_finite() or amount < 0 or amount > Decimal("1000000000000"):
                    raise InvalidOperation
                normalized = float(amount)
                shown_value = _fmt_money(normalized)
            except (InvalidOperation, ValueError):
                return Reply("Цена должна быть числом от 0 до 1 000 000 000 000.")
        elif field == "name":
            if len(value) > 200:
                return Reply("Название слишком длинное (максимум 200 символов).")
            normalized, shown_value = value, value
        else:
            if len(value) > 10000:
                return Reply("Описание слишком длинное (максимум 10 000 символов).")
            normalized, shown_value = value, value
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.BULK_MANAGE)
            rows = []
            for item_id in ids:
                item = await client.get_item(item_id)  # адаптер возвращает только карточку владельца
                if field == "price" and is_quantity_item(item):
                    return Reply(QUANTITY_ITEM_NOTICE)
                current = item.get(field)
                rows.append({"id": item_id, "before": current, "after": normalized,
                             "name": str(item.get("name") or item_id)[:48]})
            now_mono = time.monotonic()
            # Один активный черновик на пользователя; просроченные черновики очищаются.
            for old_token, old in list(self._bulk_pending.items()):
                if old.get("expires", 0) <= now_mono or old.get("telegram_id") == int(telegram_id):
                    self._bulk_pending.pop(old_token, None)
            token = secrets.token_hex(8)
            self._bulk_pending[token] = {
                "telegram_id": int(telegram_id), "user_id": int(ctx.user_id),
                "connection_id": int(connection_id), "field": field, "rows": rows,
                "expires": now_mono + 300,
            }
            lines = [f"🧰 Предварительный просмотр: {len(rows)} товаров",
                     f"Поле: {field}", f"Новое значение: {shown_value[:120]}",
                     "\n".join(f"• {r['name']} (ID {r['id'][:18]}): {str(r['before'])[:45]} → {str(r['after'])[:45]}" for r in rows),
                     "Ничего ещё не изменено. Подтвердите в течение 5 минут."]
            return Reply("\n".join(lines), (("✅ Подтвердить", f"bulk_go_{token}"), ("Отмена", f"bulk_cancel_{token}")))
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)
    async def bulk_desc_preview(self, telegram_id: int, mode: str, selector: str, text: str) -> Reply:
        """Предпросмотр массовой правки описания; подтверждение исполняет bulk_edit_confirm (field=description)."""
        mode, selector, text = _DESC_MODES.get((mode or "").strip().lower()), (selector or "").strip(), (text or "").strip()
        if not mode or not selector or not text:
            return Reply(BULK_DESC_HELP)
        if len(text) > 10000:
            return Reply("Текст слишком длинный (максимум 10 000 символов).")
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.BULK_MANAGE)
            if selector.lower().startswith("id:"):
                ids = [part.strip() for part in selector[3:].split(",") if part.strip()]
                if not ids or len(set(ids)) != len(ids) or any(len(i) > 128 or any(ch.isspace() for ch in i) for i in ids):
                    return Reply("ID должны быть уникальными, без пробелов. Пример: id:ID1,ID2")
            else:
                part = norm_name(selector)
                if len(part) < 3:
                    return Reply("Часть названия — минимум 3 символа.")
                items = await self._fetch_all_items(client)
                ids = [str(i["id"]) for i in items if i.get("id") and part in norm_name(i.get("name") or "")]
                if not ids:
                    return Reply(f"Товары с «{selector[:60]}» в названии не найдены.")
            if len(ids) > BULK_DESC_MAX:
                return Reply(f"Найдено {len(ids)} товаров, за раз можно до {BULK_DESC_MAX}. "
                             "Уточните часть названия или укажите id:ID1,ID2.")
            rows, skipped = [], []
            for item_id in ids:
                if rows or skipped:
                    await asyncio.sleep(self.api_pause)  # не упираемся в лимит запросов на больших выборках
                item = await client.get_item(item_id)  # адаптер возвращает только карточку владельца
                before = item.get("description")
                cur = str(before or "")
                if mode == "replace":
                    after = text
                elif text in cur:
                    skipped.append(f"{item_id[:18]}: текст уже есть в описании")
                    continue
                elif mode == "append":
                    after = f"{cur.rstrip()}\n\n{text}" if cur.strip() else text
                else:
                    after = f"{text}\n\n{cur.lstrip()}" if cur.strip() else text
                if after == cur:
                    skipped.append(f"{item_id[:18]}: описание уже такое")
                elif len(after) > 10000:
                    skipped.append(f"{item_id[:18]}: описание превысит 10 000 символов")
                else:
                    rows.append({"id": item_id, "before": before, "after": after,
                                 "name": str(item.get("name") or item_id)[:48]})
            if not rows:
                return Reply("Менять нечего.\n" + "\n".join(skipped[:10]))
            now_mono = time.monotonic()
            for old_token, old in list(self._bulk_pending.items()):
                if old.get("expires", 0) <= now_mono or old.get("telegram_id") == int(telegram_id):
                    self._bulk_pending.pop(old_token, None)
            token = secrets.token_hex(8)
            self._bulk_pending[token] = {
                "telegram_id": int(telegram_id), "user_id": int(ctx.user_id),
                "connection_id": int(connection_id), "field": "description", "rows": rows,
                "expires": now_mono + 300,
            }
            title = {"replace": "заменить", "append": "дописать в конец", "prepend": "добавить в начало"}[mode]
            lines = [f"📝 Предпросмотр: {title}, {len(rows)} товаров", f"Текст: {text[:200]}",
                     "\n".join(f"• {r['name']} (ID {r['id'][:18]}): {len(str(r['before'] or ''))} → {len(r['after'])} симв." for r in rows[:15])
                     + (f"\n…и ещё {len(rows) - 15}" if len(rows) > 15 else "")]
            if skipped:
                lines.append("⏭ Пропущу: " + "; ".join(skipped[:5]))
            lines.append("Ничего ещё не изменено. Подтвердите в течение 5 минут.")
            return Reply("\n".join(lines), (("✅ Подтвердить", f"bulk_go_{token}"), ("Отмена", f"bulk_cancel_{token}")))
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)
    async def bulk_edit_confirm(self, telegram_id: int, token: str) -> Reply:
        """Одноразово исполняет подтверждённую операцию с повторной проверкой владения и исходного значения."""
        pending = self._bulk_pending.get(token)
        if not pending or pending.get("telegram_id") != int(telegram_id):
            return Reply("⚠️ Подтверждение не найдено, уже использовано или принадлежит другому пользователю. Создайте предварительный просмотр заново.")
        self._bulk_pending.pop(token, None)  # consume before the first await: duplicate callbacks cannot replay
        if time.monotonic() > pending.get("expires", 0):
            return Reply("⌛ Подтверждение истекло. Создайте предварительный просмотр заново.")
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.BULK_MANAGE)
            if (int(ctx.user_id) != int(pending.get("user_id", -1))
                    or int(connection_id) != int(pending.get("connection_id", -1))):
                return Reply("⚠️ Активный аккаунт Playerok изменился после предпросмотра. Создайте предпросмотр заново.")
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)
        field = pending["field"]
        succeeded, skipped, failed = [], [], []
        forbidden_streak = 0   # 403 относится к конкретной карточке; 3 подряд — признак системной проблемы
        for row in pending["rows"]:
            try:
                current = await client.get_item(row["id"])
                if field == "price" and is_quantity_item(current):
                    skipped.append((row["id"], QUANTITY_ITEM_NOTICE))
                    continue
                if current.get(field) != row["before"]:
                    skipped.append((row["id"], "значение изменилось после предпросмотра"))
                    continue
                await client.edit_item(row["id"], {field: row["after"]})
                succeeded.append(row["id"])
                forbidden_streak = 0
            except Exception as error:  # noqa: BLE001
                failed.append((row["id"], type(error).__name__))
                if isinstance(error, ClientForbidden):
                    forbidden_streak += 1
                    if forbidden_streak < 3:
                        await asyncio.sleep(self.api_pause)
                        continue
                    for remaining in pending["rows"][pending["rows"].index(row) + 1:]:
                        skipped.append((remaining["id"], "остановлено: 3 отказа доступа (403) подряд"))
                    break
                if isinstance(error, (ClientAuthError, ClientRateLimited, ClientTransientError)):
                    for remaining in pending["rows"][pending["rows"].index(row) + 1:]:
                        skipped.append((remaining["id"], "операция остановлена после ошибки подключения/API"))
                    break
            if len(pending["rows"]) > 1:
                await asyncio.sleep(self.api_pause)
        lines = [f"🧰 Массовая операция завершена: {len(succeeded)} из {len(pending['rows'])}."]
        if succeeded:
            lines.append("✅ Успешно: " + ", ".join(succeeded[:10]))
        if skipped:
            lines.append("⏭ Пропущено: " + "; ".join(f"{i}: {why}" for i, why in skipped[:10]))
        if failed:
            lines.append("❌ Ошибки: " + "; ".join(f"{i}: {why}" for i, why in failed[:10]))
        lines.append("Повторное нажатие не запустит эту операцию снова.")
        return Reply("\n".join(lines))
    def bulk_edit_cancel(self, telegram_id: int, token: str) -> Reply:
        pending = self._bulk_pending.get(token)
        if not pending or pending.get("telegram_id") != int(telegram_id):
            return Reply("Подтверждение не найдено или принадлежит другому пользователю.")
        self._bulk_pending.pop(token, None)
        return Reply("Массовая операция отменена. Товары не изменялись.")
    async def _fetch_all_items(self, client, status: str | None = None, progress=None) -> list[dict]:
        """Читает собственные товары указанного статуса через адаптер и сообщает прогресс страниц."""
        items, cursor, pages, total = [], None, 0, None
        while True:
            page = await client.list_my_items(status, cursor, 24)
            batch = page.get("items") or []
            items.extend(batch)
            pages += 1
            if page.get("total") is not None:
                total = int(page["total"])
            if len(items) > EXCEL_MAX_ROWS:
                raise ValueError("Слишком много товаров для одной выгрузки Excel (максимум 5000).")
            has_next = bool(page.get("has_next"))
            if progress and (pages == 1 or pages % 2 == 0 or not has_next):
                estimate = f"~{total}" if total is not None else "оценка уточняется"
                await progress(f"📥 Получено {len(items)} из {estimate} товаров · страница {pages}.")
            if not has_next:
                return items
            next_cursor = page.get("end_cursor")
            if not next_cursor or next_cursor == cursor:
                raise ValueError("Playerok вернул некорректный курсор пагинации.")
            cursor = next_cursor
    async def relist_preview(self, telegram_id: int) -> Reply:
        if self.relist is None:
            return Reply("Перевыставление недоступно.")
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.RELIST_EXPIRED)
            expired, truncated = await self.relist.find_expired(client)
            limit = self.relist.effective_limit(ctx, 5)
        except Exception as error:   # noqa: BLE001
            return await self._api_error(telegram_id, error)
        if not expired:
            return Reply("♻️ Истёкших товаров нет.")
        names = "\n".join(f"• {(i['name'] or i['id'])[:50]}" for i in expired[:10])
        first = " (первый запуск: только 1 товар, чтобы проверить результат)" if limit == 1 else ""
        return Reply(f"♻️ Истёкших товаров: {len(expired)}{'+' if truncated else ''}\n{names}\n\n"
                     f"За один запуск будет перевыставлено: {limit}{first}.\n"
                     "Это публикация тех же карточек бесплатным тарифом: копии не создаются, оригиналы не удаляются. "
                     "Остановить запуск: /relist_stop", (("▶ Перевыставить", "relist_go"),))
    def relist_stop(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        try:
            self.perms.authorize(tid, Feature.RELIST_EXPIRED)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if tid not in self._relist_running:
            return Reply("Перевыставление сейчас не выполняется.")
        self._relist_stop.add(tid)
        return Reply("⏹ Остановка запрошена: текущий товар завершится безопасно, следующий не начнётся.")
    async def relist_run(self, telegram_id: int) -> Reply:
        if self.relist is None:
            return Reply("Перевыставление недоступно.")
        if telegram_id in self._relist_running:
            return Reply("Перевыставление уже выполняется.")
        self._relist_running.add(telegram_id)
        self._relist_stop.discard(telegram_id)
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.RELIST_EXPIRED)
            rep = await self.relist.run(ctx, client, 5, should_stop=lambda: telegram_id in self._relist_stop)
        except Exception as error:   # noqa: BLE001
            return await self._api_error(telegram_id, error)
        finally:
            self._relist_running.discard(telegram_id)
            self._relist_stop.discard(telegram_id)
        lines = [f"♻️ Найдено истёкших: {rep['found']}. Лимит запуска: {rep['limit']}.",
                 f"✅ Перевыставлено и подтверждено: {len(rep['verified'])}"] + [f"  • {n[:50]}" for n in rep["verified"]]
        if rep["skipped"]:
            lines.append(f"⏭ Пропущено: {len(rep['skipped'])}")
            lines += [f"  • {n[:40]} — {why}" for n, why in rep["skipped"][:10]]
        if rep["failed"]:
            lines.append(f"❌ Не подтверждено: {len(rep['failed'])}")
            lines += [f"  • {n[:40]} — {why}" for n, why in rep["failed"][:5]]
        if rep["stopped"]:
            lines.append("⛔ " + rep["stopped"])
        return Reply("\n".join(lines))
    def items_favorites(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
            rows = ctx.scope.item_organization_list(favorites_only=True, limit=40)
            if not rows:
                return Reply("⭐ Избранное пока пусто. В списке товаров нажмите «⭐ В избранное».")
            lines = ["⭐ ИЗБРАННЫЕ ТОВАРЫ"]
            buttons = []
            for row in rows[:30]:
                name = str(row.get("name") or row["item_id"])[:55]
                price = f"{float(row['price']):g} ₽" if row.get("price") is not None else "цена н/д"
                folder = f" · 📁 {row['folder']}" if row.get("folder") else ""
                lines.append(f"\n• {name} — {price}{folder}\n  ID: {row['item_id']}")
                if len(str(row["item_id"])) <= 40:
                    buttons.append((f"⭐ Убрать · {name[:18]}", f"m:items:fav:{row['item_id']}"))
                    buttons.append((f"🏷️ Категория · {name[:18]}", f"m:items:org:{row['item_id']}"))
            return Reply("\n".join(lines)[:3900], tuple(buttons))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.warning("items_favorites: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
    def items_organized(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
            folders = ctx.scope.item_organization_folders()
            if not folders:
                return Reply("🏷️ Категорий пока нет. Откройте список товаров и нажмите «🏷 Категория» у карточки.")
            lines = ["🏷️ КАТЕГОРИИ ТОВАРОВ"]
            for row in folders:
                lines.append(f"\n📁 {row['folder']} — {row['count']} карточек · ⭐ {row['favorites'] or 0}")
                for item in ctx.scope.item_organization_list(folder=row["folder"], limit=5):
                    lines.append(f"  • {str(item.get('name') or item['item_id'])[:50]} · {item['item_id']}")
            return Reply("\n".join(lines)[:3900])
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.warning("items_organized: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
    def item_organize_start(self, telegram_id: int, item_id: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
            item_id = str(item_id or "").strip()
            if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
                return Reply("Некорректный ID карточки.")
            current = ctx.scope.item_organization_get(item_id) or {}
            self._dialog[int(telegram_id)] = _Dialog(
                "item_organize", "value", self.repo.clock() + DIALOG_TTL,
                {"item_id": item_id, "name": str(current.get("name") or "")},
            )
            return self._dialog_reply(
                "🏷️ Организация карточки\n"
                "Отправьте: ПАПКА | ТЕГ1, ТЕГ2 | ЗАМЕТКА\n"
                "Пример: Аккаунты | gmail, проверен | готов к продаже\n"
                "Чтобы очистить поле, укажите дефис -. Звезда избранного изменяется отдельной кнопкой."
            )
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
    async def item_favorite_toggle(self, telegram_id: int, item_id: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
            item_id = str(item_id or "").strip()
            if not item_id or len(item_id) > 128:
                return Reply("Некорректный ID карточки.")
            # Сохраняем название из локальной выборки, если оно известно; это только личная разметка.
            existing = ctx.scope.item_organization_get(item_id) or {}
            changed = await asyncio.to_thread(ctx.scope.item_organization_toggle_favorite,
                                              item_id, str(existing.get("name") or ""))
            await asyncio.to_thread(ctx.scope.log, "item_favorite", "ok", f"item_id={item_id};favorite={int(changed)}")
            result = self.items_favorites(telegram_id)
            prefix = "⭐ Добавлено в избранное.\n\n" if changed else "⭐ Убрано из избранного.\n\n"
            return Reply(prefix + result.text, result.menu, result.document, result.document_name)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.warning("item_favorite_toggle: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
    async def items_recommendations(self, telegram_id: int) -> Reply:
        """Read-only подсказки по карточкам; не меняют цены, статусы и объявления."""
        reply = await self.items_analytics(telegram_id)
        if not reply.text.startswith("📊 АНАЛИТИКА КАРТОЧЕК"):
            return reply
        # Отдельный экран использует тот же проверенный расчёт, но убирает техническую часть топа.
        marker = "\n🧠 РЕКОМЕНДАЦИИ"
        section = reply.text.find(marker)
        if section < 0:
            return Reply("🧠 Рекомендации пока недоступны. Сначала откройте аналитику карточек.")
        return Reply("🧠 РЕКОМЕНДАЦИИ ПРОДАВЦА\n" + reply.text[section + 1:])
    async def item_metrics_once(self) -> None:
        """Фоновая контрольная точка метрик; только чтение, отдельная авторизация каждого владельца."""
        for connection_id, _user_id, telegram_id in self.repo.list_retryable_connections():
            try:
                ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST).for_connection(connection_id)
                client = await self.connections.get_client(ctx, connection_id)
                items = await self._fetch_all_items(client, None)
                if items:
                    await asyncio.to_thread(ctx.scope.save_item_metric_snapshots, items)
            except asyncio.CancelledError:
                raise
            except AccessDenied:
                continue
            except Exception as error:
                log.warning("item_metrics_snapshot: %s", type(error).__name__)


    def _catalog_saved_view_context(self, telegram_id: int, connection_id: int):
        if type(connection_id) is not int or not 1 <= connection_id < 2**63:
            raise ValueError("invalid_connection_id")
        ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
        # Store-specific team grants are not yet available (#29/#44).
        if ctx.team_role is not None:
            raise AccessDenied("team_store_grant_required", "Личные виды сотрудников пока недоступны.")
        return ctx.for_connection(connection_id)

    async def miniapp_catalog_saved_views(self, telegram_id: int, connection_id: int) -> dict:
        ctx = await asyncio.to_thread(self._catalog_saved_view_context, telegram_id, connection_id)
        slots = await asyncio.to_thread(ctx.scope.catalog_saved_views, ctx.telegram_id)
        return {"version": 1, "connection_id": connection_id, "slots": slots}

    async def miniapp_catalog_saved_view_set(self, telegram_id: int, connection_id: int,
                                             payload: dict) -> dict:
        if set(payload) != {"version", "slot", "revision", "status", "favorites_only"}:
            raise ValueError("invalid_saved_view")
        version, slot, revision = (payload[key] for key in ("version", "slot", "revision"))
        status, favorites = payload["status"], payload["favorites_only"]
        if (type(version) is not int or version != 1 or type(slot) is not int or not 1 <= slot <= 5
                or type(revision) is not int or not 0 <= revision < 2**63 - 1
                or not ((status is None and favorites is None) or
                        (isinstance(status, str) and status in {"ALL", *ITEM_STATUSES}
                         and type(favorites) is bool))):
            raise ValueError("invalid_saved_view")
        ctx = await asyncio.to_thread(self._catalog_saved_view_context, telegram_id, connection_id)
        saved = await asyncio.to_thread(
            ctx.scope.catalog_saved_view_set, ctx.telegram_id, slot, revision, status, favorites)
        return {"version": 1, "connection_id": connection_id, "saved": saved}
