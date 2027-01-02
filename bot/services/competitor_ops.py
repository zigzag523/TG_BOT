"""Конкуренты, авторепрайсинг и прогноз продаж (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Автоматическое снижение цены ограничено прибылью и очередью проверки; публичные данные
конкурентов не выдаются за собственные продажи.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
import re
from datetime import datetime, timedelta, timezone

from bot.dialog_state import DIALOG_TTL, DialogState as _Dialog
from bot.replies import GENERIC_ERROR, Reply
from bot.safe_value import exact_positive_price as _exact_positive_price
from core.listing_safety import QUANTITY_ITEM_NOTICE, is_quantity_item
from core.connections import ClientAuthError, ClientTransientError
from core.permissions import AccessDenied, Feature, UserContext
from database.repository import iso
from modules.competitor_pricing import cap_automatic_drop, recommend_price
from modules.excel import ExcelInputError, extract_playerok_item_ref
from modules.pricing import PricingInputError

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


class CompetitorOpsMixin:
    """Мониторинг конкурентов, правила авторепрайсинга, seller intelligence."""

    async def miniapp_competitors(self, telegram_id: int) -> dict:
        """Public competitor prices, scoped links to own items and bounded price history."""
        ctx = self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES)
        def comparison_binding(current):
            if getattr(current,"team_role","unknown") is not None:
                return None
            reader = getattr(current.scope,"competitor_comparison_binding",None)
            binding = reader() if callable(reader) else None
            if binding is None:
                return None
            return (current.user_id,current.telegram_id,current.plan,binding)

        original_comparison = await asyncio.to_thread(comparison_binding,ctx)
        comparison_as_of = self.repo.now_iso() if original_comparison is not None else None
        watches = await asyncio.to_thread(ctx.scope.competitor_watches, 60)
        rules = {int(row["watch_id"]): row for row in await asyncio.to_thread(ctx.scope.competitor_price_rules)}
        linked_item_ids = [str(row.get("own_item_id") or "") for row in rules.values()]
        name_reader = getattr(ctx.scope, "items_cache_names", None)
        linked_item_names = (await asyncio.to_thread(name_reader, linked_item_ids)
                             if callable(name_reader) else {})
        history = await asyncio.to_thread(ctx.scope.competitor_recent_points, [row["id"] for row in watches])
        items = []
        for watch in watches:
            watch_id = int(watch["id"])
            rule = rules.get(watch_id)
            items.append({
                "id": watch_id, "item_id": str(watch["item_id"])[:128],
                "label": str(watch.get("label") or "")[:140],
                "threshold_percent": float(watch.get("threshold_percent") or 5),
                "baseline_price": watch.get("baseline_price"), "last_price": watch.get("last_price"),
                "last_alert_price": watch.get("last_alert_price"),
                "last_checked_at": watch.get("last_checked_at"), "enabled": bool(watch.get("enabled")),
                "history": history.get(watch_id, []),
                "rule": ({"own_item_id": str(rule["own_item_id"]),
                          "own_item_name": linked_item_names.get(str(rule["own_item_id"]), ""),
                          "strategy": rule["strategy"], "adjustment": int(rule["adjustment"]),
                          "min_price": int(rule["min_price"]), "target_profit": rule.get("target_profit"),
                          "updated_at": rule.get("updated_at")}
                         if rule else None),
            })
        comparison_connection_id = None
        if original_comparison is not None:
            def recheck():
                try:
                    latest = self.perms.authorize(telegram_id,Feature.COMPETITOR_PRICES,audit=False)
                    return comparison_binding(latest)
                except AccessDenied:
                    return None
            if await asyncio.to_thread(recheck) == original_comparison:
                comparison_connection_id = original_comparison[3][0]
            else:
                comparison_as_of = None
        return {"items": items, "count": len(items), "active_count": sum(item["enabled"] for item in items),
                "comparison_as_of": comparison_as_of, "comparison_connection_id": comparison_connection_id,
                "note": "Цены берутся из успешных проверок публичных карточек; между циклами изменения могут быть пропущены."}
    async def miniapp_competitor_own_items(self, telegram_id: int, query: str) -> dict:
        """Ищет только свои карточки: свежий полный кэш либо полный проход Playerok."""
        text = " ".join(str(query or "").split())
        if len(text) < 2 or len(text) > 100:
            raise ValueError("Введите минимум 2 символа названия (до 100).")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.COMPETITOR_PRICES)
        scope = ctx.scope
        reader = getattr(scope, "items_cache_search", None)
        cached_rows = await asyncio.to_thread(reader, text, 30) if callable(reader) else []
        settings_reader = getattr(scope, "get_settings", None)
        settings = await asyncio.to_thread(settings_reader) if callable(settings_reader) else {}
        synced_at = settings.get("own_items_catalog_synced_at") if isinstance(settings, dict) else None
        cache_is_fresh = False
        if isinstance(synced_at, str):
            try:
                synced = datetime.fromisoformat(synced_at.replace("Z", "+00:00"))
                if synced.tzinfo is None:
                    synced = synced.replace(tzinfo=timezone.utc)
                age_seconds = (datetime.now(timezone.utc) - synced).total_seconds()
                cache_is_fresh = 0 <= age_seconds <= 600
            except (TypeError, ValueError, OverflowError):
                cache_is_fresh = False
        if cache_is_fresh:
            return {
                "items": [{"id": str(row.get("id") or "")[:128],
                           "name": str(row.get("name") or "")[:180],
                           "price": row.get("price"), "status": str(row.get("status") or "")[:32]}
                          for row in cached_rows],
                "count": len(cached_rows), "source": "cache", "stale": False,
                "note": "Поиск по полному кэшу собственных карточек выбранного аккаунта.",
            }

        matches: dict[str, dict] = {}
        cursor = None
        seen_cursors: set[str] = set()
        seen_item_ids: set[str] = set()
        scanned = 0
        reported_total: int | None = None
        complete = False
        truncated = False
        started_reader = getattr(scope, "items_cache_clock", None)
        started_at = await asyncio.to_thread(started_reader) if callable(started_reader) else None
        needle = text.casefold()
        try:
            # 60 страниц совпадает с защитным пределом фоновой синхронизации.
            # Если 30 совпадений найдены раньше, дальнейший обход не нужен.
            for _ in range(60):
                page = await client.list_my_items(None, cursor, 24)
                if not isinstance(page, dict):
                    raise ClientTransientError("Playerok вернул некорректную страницу каталога.")
                page_rows = page.get("items")
                page_rows = page_rows if isinstance(page_rows, list) else []
                safe_rows = [dict(row) for row in page_rows
                             if isinstance(row, dict) and str(row.get("id") or "").strip()]
                if safe_rows:
                    writer = getattr(scope, "items_cache_upsert", None)
                    if callable(writer):
                        await asyncio.to_thread(writer, safe_rows)
                for row in safe_rows:
                    item_id = str(row.get("id") or "")[:128]
                    if item_id in seen_item_ids:
                        continue
                    seen_item_ids.add(item_id)
                    name = str(row.get("name") or "")[:180]
                    if needle in name.casefold():
                        matches[item_id] = {
                            "id": item_id, "name": name,
                            "price": row.get("price"), "status": str(row.get("status") or "")[:32],
                        }
                scanned = len(seen_item_ids)
                raw_total = page.get("total")
                try:
                    if raw_total is not None:
                        reported_total = max(0, int(raw_total))
                except (TypeError, ValueError, OverflowError):
                    pass

                next_cursor = page.get("end_cursor")
                cursor_returned = (isinstance(next_cursor, str) and bool(next_cursor)
                                   and len(next_cursor) <= 512)
                cursor_valid = (cursor_returned and next_cursor != cursor
                                and next_cursor not in seen_cursors)
                has_next = bool(page.get("has_next"))
                if (not has_next and cursor_returned and not cursor_valid
                        and len(safe_rows) >= 24):
                    raise ClientTransientError("Playerok не продвинул курсор каталога.")
                # Восстанавливаем продолжение, если pageInfo ошибочно говорит false,
                # но totalCount и endCursor подтверждают следующие записи.
                if (not has_next and cursor_valid
                        and ((reported_total is not None and scanned < reported_total)
                             or len(safe_rows) >= 24)):
                    has_next = True
                if len(matches) >= 30:
                    truncated = has_next or (reported_total is not None and scanned < reported_total)
                    break
                if not has_next:
                    if reported_total is not None and scanned < reported_total:
                        raise ClientTransientError(
                            "Playerok сообщил о дополнительных карточках, но не вернул следующий курсор."
                        )
                    complete = True
                    break
                if not cursor_valid:
                    raise ClientTransientError("Playerok вернул некорректный курсор каталога.")
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            else:
                truncated = True
        except ClientAuthError:
            raise
        except Exception as error:
            if cached_rows:
                return {
                    "items": [{"id": str(row.get("id") or "")[:128],
                               "name": str(row.get("name") or "")[:180],
                               "price": row.get("price"), "status": str(row.get("status") or "")[:32]}
                              for row in cached_rows],
                    "count": len(cached_rows), "source": "cache", "stale": True,
                    "note": "Playerok временно не ответил. Показаны последние сохранённые результаты поиска.",
                }
            if isinstance(error, ClientTransientError):
                raise
            raise ClientTransientError("Не удалось загрузить собственные карточки Playerok.") from None

        if complete and callable(started_reader):
            prune = getattr(scope, "items_cache_prune", None)
            if callable(prune) and isinstance(started_at, str):
                for status in ("APPROVED", "EXPIRED", "DRAFT", "SOLD"):
                    await asyncio.to_thread(prune, status, started_at)
            update_settings = getattr(scope, "update_settings", None)
            if callable(update_settings):
                synced_at = await asyncio.to_thread(started_reader)
                await asyncio.to_thread(update_settings, {"own_items_catalog_synced_at": synced_at})

        items = list(matches.values())[:30]
        return {
            "items": items, "count": len(items), "source": "playerok", "stale": False,
            "truncated": truncated,
            "note": ("Поиск выполнен по собственным карточкам выбранного аккаунта. "
                     "ID повторно проверяется Playerok при сохранении связи."),
        }
    async def _single_link_cards(self, client, own_id: str, ref: str) -> dict:
        own = await client.get_item(own_id)
        rival = await client.get_public_item_summary(ref, require_competitor=True)
        rival_id = str(rival.get("id") or "")
        if (own.get("id") != own_id or not rival_id or rival_id == own_id
                or rival.get("status") != "APPROVED"):
            raise ValueError("invalid_competitor")
        if is_quantity_item(own) or is_quantity_item(rival):
            raise ValueError(QUANTITY_ITEM_NOTICE)

        def card(item):
            return {"id": item["id"], "name": str(item.get("name") or "")[:140],
                    "price": _exact_positive_price(item.get("price"))}

        return {"own": card(own), "competitor": card(rival)}

    async def miniapp_link_preview(self, telegram_id: int, own_id, value) -> dict:
        if (not isinstance(own_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", own_id)
                or not isinstance(value, str) or len(value) > 500):
            raise ValueError("invalid_link")
        value = value.strip()
        uuid = r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}"
        product = r"[a-f0-9]{12}(?:-[a-z0-9_-]+)?"
        link = rf"(?:https://)?(?:www[.])?playerok[.]com/products?/({uuid}|{product})/?"
        match = re.fullmatch(link, value, re.I | re.ASCII)
        if match:
            value = match.group(1)
        if not re.fullmatch(rf"{uuid}|{product}", value, re.I | re.ASCII):
            raise ValueError("invalid_link")
        ref = extract_playerok_item_ref(value)
        ctx, connection, client = await self._api(telegram_id, Feature.COMPETITOR_PRICES)
        if ctx.scope.connection_id != connection:
            raise ValueError("stale_preview")
        cards = await self._single_link_cards(client, own_id, ref)
        token = self._local_preview(ctx, "link", cards)
        return {**cards, "confirmation_token": token}

    async def miniapp_link_confirm(self, telegram_id: int, token) -> dict:
        ctx, connection, client = await self._api(telegram_id, Feature.COMPETITOR_PRICES)
        cards = self._local_preview(ctx, "link", token=token)
        own, rival = cards["own"], cards["competitor"]
        fresh = await self._single_link_cards(client, own["id"], rival["id"])
        active = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.COMPETITOR_PRICES)
        if (fresh != cards or active.user_id != ctx.user_id or active.scope.connection_id != connection
                or ctx.scope.connection_id != connection):
            raise ValueError("stale_preview")
        watch = await asyncio.to_thread(
            ctx.scope.competitor_watch_add, rival["id"], rival["name"], rival["price"],
            own_item_id=own["id"], floor=own["price"],
        )
        if watch is None:
            raise ValueError("duplicate_link")
        return {"saved": True, "watch_id": watch, "auto_apply": False}

    async def miniapp_competitor_add(self, telegram_id: int, url: str, threshold_percent: float = 5.0) -> dict:
        if not isinstance(url, str) or not url.strip() or len(url.strip()) > 500:
            raise ValueError("invalid_competitor_url")
        if isinstance(threshold_percent, bool) or not isinstance(threshold_percent, (int, float))                 or not 1 <= float(threshold_percent) <= 50:
            raise ValueError("invalid_competitor_threshold")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.COMPETITOR_PRICES)
        try:
            item_id = extract_playerok_item_ref(url.strip())
        except ExcelInputError:
            raise ValueError("Укажите публичную ссылку или ID карточки Playerok.") from None
        summary = await client.get_public_item_summary(item_id)
        if is_quantity_item(summary):
            raise ValueError(QUANTITY_ITEM_NOTICE)
        try:
            price = float(summary.get("price"))
            if not math.isfinite(price) or price <= 0:
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError("Не удалось прочитать публичную цену этой карточки.") from None
        normalized_id = str(summary.get("id") or item_id)
        watch_id = await asyncio.to_thread(
            ctx.scope.competitor_watch_add, normalized_id, str(summary.get("name") or normalized_id)[:140],
            price, float(threshold_percent),
        )
        if watch_id is None:
            raise ValueError("Эта карточка уже отслеживается в активном аккаунте.")
        await asyncio.to_thread(ctx.scope.log, "competitor_watch_add", "ok", f"watch={watch_id}")
        return {"id": int(watch_id), "item_id": normalized_id, "label": str(summary.get("name") or normalized_id)[:140],
                "price": price, "message": "Наблюдение добавлено. Проверки выполняются фоновым циклом."}
    def miniapp_competitor_toggle(self, telegram_id: int, watch_id: int, enabled: bool) -> dict:
        if isinstance(watch_id, bool) or not isinstance(enabled, bool):
            raise ValueError("invalid_competitor_toggle")
        ctx = self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES)
        changed = ctx.scope.competitor_watch_update(int(watch_id), enabled=enabled)
        if not changed:
            raise ValueError("Наблюдение не найдено в активном аккаунте.")
        ctx.scope.log("competitor_watch_toggle", "ok", f"watch={int(watch_id)};enabled={enabled}")
        return {"changed": True, "enabled": enabled}
    def miniapp_competitor_remove(self, telegram_id: int, watch_id: int) -> dict:
        if isinstance(watch_id, bool):
            raise ValueError("invalid_competitor_id")
        ctx = self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES)
        removed = ctx.scope.competitor_watch_remove(int(watch_id))
        if not removed:
            raise ValueError("Наблюдение не найдено в активном аккаунте.")
        ctx.scope.log("competitor_watch_remove", "ok", f"watch={int(watch_id)}")
        return {"removed": True}
    async def miniapp_competitor_save_rule(self, telegram_id: int, watch_id: int, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) - {
            "own_item_id", "strategy", "adjustment", "min_price", "target_profit",
            "auto_apply", "max_drop_percent", "max_daily_drop_percent", "cooldown_minutes",
        }:
            raise ValueError("invalid_competitor_rule")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.COMPETITOR_PRICES)
        watch = await asyncio.to_thread(ctx.scope.competitor_watch_history, int(watch_id), 1)
        if watch is None:
            raise ValueError("Наблюдение не найдено в активном аккаунте.")
        own_item_id = str(payload.get("own_item_id") or "").strip()
        if not own_item_id or len(own_item_id) > 128:
            raise ValueError("Укажите ID своего товара.")
        own_item = await client.get_item(own_item_id)  # owner-check against active Playerok account
        if is_quantity_item(own_item):
            raise ValueError(QUANTITY_ITEM_NOTICE)
        try:
            _exact_positive_price(own_item.get("price"))
        except ValueError:
            raise ValueError("У своего товара неизвестна корректная целая цена.") from None
        strategy = payload.get("strategy", "undercut")
        if strategy not in {"undercut", "match"}:
            raise ValueError("Выберите стратегию «ниже конкурента» или «на уровне конкурента».")
        adjustment = payload.get("adjustment", 1)
        min_price = payload.get("min_price")
        target_profit = payload.get("target_profit")
        auto_apply = payload.get("auto_apply", False)
        max_drop_percent = payload.get("max_drop_percent", 10)
        max_daily_drop_percent = payload.get("max_daily_drop_percent", 10)
        cooldown_minutes = payload.get("cooldown_minutes", 60)
        if (not isinstance(auto_apply, bool)
                or any(isinstance(value, bool) or not isinstance(value, int) for value in
                       (max_drop_percent, max_daily_drop_percent, cooldown_minutes))
                or not 1 <= max_drop_percent <= 25
                or not 1 <= max_daily_drop_percent <= 25
                or not 15 <= cooldown_minutes <= 1440):
            raise ValueError("Лимит за шаг и сутки должен быть 1–25%, пауза — 15–1440 минут.")
        for value, name in ((adjustment, "adjustment"), (min_price, "min_price")):
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError("Некорректные параметры защитной цены.")
        try:
            adjustment = int(adjustment)
            min_price = int(min_price)
            if target_profit is not None:
                if isinstance(target_profit, bool):
                    raise ValueError
                target_profit = int(target_profit)
        except (TypeError, ValueError):
            raise ValueError("Цены и прибыль должны быть целыми числами.") from None
        if not 0 <= adjustment <= 100000 or min_price < 1 or (target_profit is not None and target_profit < 1):
            raise ValueError("Проверьте значения: скидка от 0, минимальная цена от 1, целевая прибыль от 1.")
        if target_profit is not None:
            settings = await asyncio.to_thread(ctx.scope.get_settings)
            # Fail closed if cost or commission is unknown.
            self.pricing.profit_floor(settings, own_item_id, target_profit)
        if auto_apply:
            # Automatic writes are opt-in and require both permissions on the same connection.
            edit_ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.EDIT_ITEMS,
                                               audit=False)
            if edit_ctx.user_id != ctx.user_id:
                raise AccessDenied("account_changed", "Аккаунт изменился. Обновите страницу.")
            edit_ctx = edit_ctx.for_connection(_connection_id)
            if str(own_item.get("status") or "").upper() not in {"APPROVED", "ACTIVE"}:
                raise ValueError("Автоснижение можно включить только для активной карточки.")
        saved = await asyncio.to_thread(
            ctx.scope.competitor_price_rule_save, int(watch_id), own_item_id, strategy,
            adjustment, min_price, target_profit, auto_apply, max_drop_percent,
            max_daily_drop_percent, cooldown_minutes,
        )
        if not saved:
            raise ValueError("Не удалось сохранить правило для этого наблюдения.")
        if auto_apply:
            # Start from the latest known competitor price; enabling the feature must not
            # immediately replay a price movement that happened before the user opted in.
            known_price = watch["watch"].get("last_price") or watch["watch"].get("baseline_price")
            if known_price is not None:
                await asyncio.to_thread(ctx.scope.competitor_watch_update, int(watch_id),
                                        auto_price=float(known_price))
        await asyncio.to_thread(ctx.scope.log, "competitor_price_rule_save", "ok",
                                f"watch={int(watch_id)};own_item={own_item_id};auto={int(auto_apply)}")
        message = (f"Автоснижение включено: не более {max_drop_percent}% за шаг и {max_daily_drop_percent}% за 24 часа; "
                   f"пауза между изменениями {cooldown_minutes} мин., защита минимальной цены и очередь." if auto_apply else
                   "Связь сохранена. Цена меняется только после отдельного подтверждения.")
        return {"saved": True, "message": message}
    async def _miniapp_competitor_recommendation(self, ctx: UserContext, client, watch: dict, rule: dict,
                                                *, refresh_competitor: bool = False) -> dict:
        watch_id, competitor_id = int(watch["id"]), str(watch["item_id"])
        competitor_price = watch.get("last_price")
        checked_at = watch.get("last_checked_at")
        # Legacy watch rows store a number without its pricing model.
        summary = await client.get_public_item_summary(competitor_id)
        if is_quantity_item(summary):
            raise ValueError(QUANTITY_ITEM_NOTICE)
        if refresh_competitor:
            competitor_price = summary.get("price")
            checked_at = self.repo.now_iso()
            try:
                competitor_price = _exact_positive_price(competitor_price)
            except ValueError:
                raise ValueError("Не удалось обновить корректную целую цену конкурента.") from None
            await asyncio.to_thread(ctx.scope.competitor_price_snapshot, watch_id, float(competitor_price), checked_at)
            await asyncio.to_thread(ctx.scope.competitor_watch_update, watch_id, price=float(competitor_price),
                                    checked_at=checked_at)
        try:
            competitor_value = _exact_positive_price(competitor_price)
        except ValueError:
            raise ValueError("У конкурента пока нет корректной целой цены.") from None
        own = await client.get_item(str(rule["own_item_id"]))
        if is_quantity_item(own):
            raise ValueError(QUANTITY_ITEM_NOTICE)
        try:
            current_price = _exact_positive_price(own.get("price"))
        except ValueError:
            raise ValueError("У своего товара неизвестна корректная целая цена.") from None
        floor = int(rule["min_price"])
        if rule.get("target_profit") is not None:
            settings = await asyncio.to_thread(ctx.scope.get_settings)
            floor = max(floor, self.pricing.profit_floor(settings, str(rule["own_item_id"]), int(rule["target_profit"])))
        result = recommend_price(
            current_price=current_price, competitor_price=competitor_value,
            strategy=str(rule["strategy"]), adjustment=int(rule["adjustment"]), min_price=floor,
        )
        return {
            "watch_id": watch_id, "competitor_label": str(watch.get("label") or competitor_id)[:140],
            "competitor_item_id": competitor_id, "competitor_price": result.competitor_price,
            "own_item_id": str(rule["own_item_id"]), "own_item_name": str(own.get("name") or rule["own_item_id"])[:140],
            "current_price": result.current_price, "suggested_price": result.suggested_price,
            "change": result.change, "floor_price": result.floor_price, "floor_limited": result.floor_limited,
            "last_checked_at": checked_at, "status": "ready" if result.change else "no_change",
            "auto_apply": bool(rule.get("auto_apply")),
            "max_drop_percent": int(rule.get("max_drop_percent") or 10),
            "message": ("Целевая цена ограничена защитой прибыли." if result.floor_limited
                        else "Рекомендация рассчитана по последней доступной цене конкурента."),
        }
    async def miniapp_competitor_recommendations(self, telegram_id: int) -> dict:
        ctx, _connection_id, client = await self._api(telegram_id, Feature.COMPETITOR_PRICES)
        watches = {int(row["id"]): row for row in await asyncio.to_thread(ctx.scope.competitor_watches, 60)}
        rules = await asyncio.to_thread(ctx.scope.competitor_price_rules)
        recommendations = []
        for rule in rules:
            watch = watches.get(int(rule["watch_id"]))
            if not watch or not watch.get("enabled"):
                continue
            try:
                recommendations.append(await self._miniapp_competitor_recommendation(ctx, client, watch, rule))
            except Exception as error:  # noqa: BLE001 - per-rule failure must not hide other suggestions
                recommendations.append({"watch_id": int(rule["watch_id"]), "status": "unavailable",
                                        "message": (QUANTITY_ITEM_NOTICE if str(error) == QUANTITY_ITEM_NOTICE else
                                                    "Недостаточно данных для расчёта: " + type(error).__name__)})
        return {"items": recommendations, "count": len(recommendations),
                "note": "Рекомендации в этом блоке применяются вручную; отдельно включённые правила авторепрайсинга работают по порогу изменения цены конкурента."}
    async def miniapp_competitor_apply(self, telegram_id: int, watch_id: int) -> dict:
        ctx, _connection_id, client = await self._api(telegram_id, Feature.COMPETITOR_PRICES)
        edit_ctx = self.perms.authorize(telegram_id, Feature.EDIT_ITEMS)
        if edit_ctx.user_id != ctx.user_id or edit_ctx.scope.connection_id != ctx.scope.connection_id:
            raise AccessDenied("account_changed", "Активный аккаунт изменился. Обновите рекомендации.")
        watch = next((row for row in await asyncio.to_thread(ctx.scope.competitor_watches, 100)
                      if int(row["id"]) == int(watch_id)), None)
        rule = await asyncio.to_thread(ctx.scope.competitor_price_rule_get, int(watch_id))
        if watch is None or rule is None or not watch.get("enabled"):
            raise ValueError("Активное правило конкурента не найдено.")
        recommendation = await self._miniapp_competitor_recommendation(ctx, client, watch, rule,
                                                                         refresh_competitor=True)
        if recommendation["status"] == "no_change":
            return {"queued": False, "message": "Текущая цена уже совпадает с рекомендацией."}
        change_id = await self.pricing.enqueue(edit_ctx, client, recommendation["own_item_id"],
                                               recommendation["suggested_price"], reason="competitor_recommendation")
        await asyncio.to_thread(ctx.scope.log, "competitor_price_apply", "ok",
                                f"watch={int(watch_id)};change={change_id};item={recommendation['own_item_id']}")
        return {"queued": True, "change_id": int(change_id), "suggested_price": recommendation["suggested_price"],
                "message": "Рекомендация добавлена в защищённую очередь. Перед изменением цена будет сверена повторно."}
    def miniapp_competitor_remove_rule(self, telegram_id: int, watch_id: int) -> dict:
        ctx = self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES)
        removed = ctx.scope.competitor_price_rule_remove(int(watch_id))
        return {"removed": bool(removed)}
    async def miniapp_competitor_apply_batch(self, telegram_id: int, watch_ids: list[int]) -> dict:
        if not isinstance(watch_ids, list) or not 1 <= len(watch_ids) <= 10:
            raise ValueError("Выберите от 1 до 10 рекомендаций.")
        if len(set(watch_ids)) != len(watch_ids) or any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in watch_ids):
            raise ValueError("Некорректный список рекомендаций.")
        results = []
        for watch_id in watch_ids:
            try:
                result = await self.miniapp_competitor_apply(telegram_id, watch_id)
                results.append({"watch_id": watch_id, "success": True, "result": result})
            except Exception as error:
                results.append({"watch_id": watch_id, "success": False, "error": type(error).__name__})
        return {"success": all(row["success"] for row in results), "results": results,
                "message": "Каждая рекомендация повторно проверена; изменения добавлены только в очередь Pricing."}
    async def miniapp_seller_intelligence(self, telegram_id: int, connection_id: int) -> dict:
        """Local scenario only; pin current verified shop and grant across reads."""
        if type(connection_id) is not int or connection_id <= 0:
            raise ValueError("invalid_connection_id")

        def binding():
            ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS, audit=False)
            store = ctx.scope.get_connection(connection_id)
            settings = ctx.scope.get_settings()
            selected = settings.get("active_connection_id")
            if (ctx.scope.user_id != ctx.user_id or ctx.scope.connection_id != connection_id
                    or settings.get("stats_visible", True) is False
                    or (selected is not None and (type(selected) is not int or selected != connection_id))
                    or (selected is None and len(ctx.scope.list_connections()) != 1)
                    or store is None or store.status != "active" or not store.playerok_account_id
                    or store.playerok_account_id.strip() != store.playerok_account_id
                    or not store.credentials_ref or not store.credentials_ref.strip()):
                raise AccessDenied("forecast_connection_changed", "Выберите подтверждённый магазин с доступной статистикой.")
            return ctx, (ctx.user_id, ctx.team_role, ctx.plan, ctx.is_owner, connection_id,
                         store.playerok_account_id, store.credentials_ref), settings

        ctx, original, settings = await asyncio.to_thread(binding)
        now = self.repo.clock()
        today = now.astimezone(timezone.utc).date()
        last_closed = today - timedelta(days=1)
        start_dt = datetime.combine(today - timedelta(days=28), datetime.min.time(), tzinfo=timezone.utc)
        closed_end = datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc)
        end_dt = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
        rows = await asyncio.to_thread(ctx.scope.sales_daily_series, iso(start_dt), iso(closed_end))
        # Не вызываем miniapp_analytics повторно: он заново загружает весь каталог
        # Playerok. Для рекомендаций используем последний локальный снимок карточек.
        metric_summary = await asyncio.to_thread(ctx.scope.item_metric_summary)
        # Свежесть кэша: рекомендации построены по последней контрольной точке,
        # поэтому её возраст отдаём явно — «нет данных» не выдаём за свежие.
        metrics_collected_at = metric_summary.get("collected_at") if isinstance(metric_summary, dict) else None
        metrics_age_seconds: int | None = None
        if isinstance(metrics_collected_at, str) and metrics_collected_at:
            try:
                collected_dt = datetime.fromisoformat(metrics_collected_at.replace("Z", "+00:00"))
                if collected_dt.tzinfo is None:
                    collected_dt = collected_dt.replace(tzinfo=timezone.utc)
                metrics_age_seconds = max(0, int((now.astimezone(timezone.utc)
                                                  - collected_dt.astimezone(timezone.utc)).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                metrics_age_seconds = None
        items_count = int(metric_summary["items_count"] or 0)
        views_known = int(metric_summary["views_known_count"] or 0)
        deals_known = int(metric_summary["deals_known_count"] or 0)
        analytics = {
            "items_count": items_count or None,
            "views_total": metric_summary["views_sum"] if items_count and views_known == items_count else None,
            "deals_total": metric_summary["deals_sum"] if items_count and deals_known == items_count else None,
            "conversion_percent": (
                round(metric_summary["deals_sum"] / metric_summary["views_sum"] * 100, 2)
                if metric_summary["views_sum"] and metric_summary["deals_sum"] is not None
                and views_known == items_count and deals_known == items_count else None
            ),
            "high_views_no_deals_count": (
                metric_summary["high_views_no_deals_count"] if views_known and deals_known else None
            ),
            "expired_count": int(metric_summary["expired_count"] or 0),
            "metrics_collected_at": metrics_collected_at or None,
            "metrics_age_seconds": metrics_age_seconds,
            # Старше суток — рекомендации по устаревшим данным; флаг честно это сообщает.
            "metrics_stale": bool(metrics_age_seconds is not None and metrics_age_seconds > 86400),
        }
        from modules.seller_intelligence import build_sales_forecast
        forecast = build_sales_forecast(rows, last_closed, history_days=28)
        def matching_profit_context():
            profit_ctx = self._optional_feature_context(telegram_id, Feature.PROFIT)
            if (profit_ctx is None or profit_ctx.user_id != ctx.user_id or profit_ctx.team_role != ctx.team_role
                    or profit_ctx.plan != ctx.plan or profit_ctx.scope.connection_id != connection_id):
                return None
            return profit_ctx

        profit_ctx = await asyncio.to_thread(matching_profit_context)
        profit = None
        if profit_ctx is not None:
            start_7 = iso(datetime.combine(today - timedelta(days=6), datetime.min.time(), tzinfo=timezone.utc))
            profit = await asyncio.to_thread(profit_ctx.scope.period_profit_summary, start_7, iso(end_dt))
            if await asyncio.to_thread(matching_profit_context) is None:
                profit = None
        _, latest, _ = await asyncio.to_thread(binding)
        if original != latest:
            raise AccessDenied("forecast_connection_changed", "Магазин или разрешения изменились.")
        commission_configured = settings.get("commission_default") in (10, 20) or bool(settings.get("commission_by_item"))
        from modules.seller_intelligence import build_seller_insights
        insights = build_seller_insights(
            analytics=analytics, forecast=forecast, profit=profit,
            expired_count=int(analytics.get("expired_count") or 0),
            commission_configured=commission_configured,
        )
        return {"connection_id": connection_id, "forecast": forecast, "insights": insights, "analytics": {
            "items_count": analytics.get("items_count"), "views_total": analytics.get("views_total"),
            "conversion_percent": analytics.get("conversion_percent"),
            "high_views_no_deals_count": analytics.get("high_views_no_deals_count"),
            "expired_count": analytics.get("expired_count"),
            "metrics_collected_at": analytics.get("metrics_collected_at"),
            "metrics_age_seconds": analytics.get("metrics_age_seconds"),
            "metrics_stale": analytics.get("metrics_stale"),
        }, "generated_at": iso(now), "engine": "rules_v1",
            "note": "Рекомендации рассчитаны локально по статистике. Генеративная AI-модель и внешние данные не используются."}
    def competitor_watch_start(self, telegram_id: int) -> Reply:
        try:
            self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES)
            self._dialog[int(telegram_id)] = _Dialog("watch_add", "reference", self.repo.clock() + DIALOG_TTL, {})
            return self._dialog_reply("📉 Пришлите ссылку/ID публичной карточки конкурента. Бот будет проверять цену раз в 15 минут и уведомлять об изменении от 5%.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
    async def competitor_watch_input(self, telegram_id: int, value: str) -> Reply:
        try:
            ctx, _connection_id, client = await self._api(telegram_id, Feature.COMPETITOR_PRICES)
            try:
                item_id = extract_playerok_item_ref(str(value).strip())
            except ExcelInputError as error:
                return self._dialog_reply(str(error))
            summary = await client.get_public_item_summary(item_id)
            if is_quantity_item(summary):
                return Reply(QUANTITY_ITEM_NOTICE)
            item_id = str(summary.get("id") or item_id)
            try:
                price = float(summary.get("price"))
                if price <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                return self._dialog_reply("У карточки не удалось прочитать цену. Проверьте ссылку и попробуйте снова.")
            watch_id = await asyncio.to_thread(ctx.scope.competitor_watch_add, item_id,
                                               str(summary.get("name") or "")[:140], price, 5.0)
            if watch_id is None:
                return Reply("Эта карточка уже есть в списке наблюдения.")
            self._dialog.pop(int(telegram_id), None)
            await asyncio.to_thread(ctx.scope.log, "competitor_watch_add", "ok", f"watch_id={watch_id}")
            return Reply(f"✅ Наблюдение добавлено: {str(summary.get('name') or item_id)[:120]}\nТекущая цена: {price:g} ₽\nПорог уведомления: 5%\nПроверка — примерно раз в 15 минут.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(telegram_id, error)
    def competitor_watch_list(self, telegram_id: int) -> Reply:
        try:
            # authorize() возвращает scope выбранного активного аккаунта; ID подключения из текста не принимается.
            ctx = self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES)
            rows = ctx.scope.competitor_watches(50)
            if not rows:
                return Reply("Наблюдений пока нет. Добавьте карточку конкурента — бот проверяет её цену раз в 15 минут и сообщает, если она изменилась на 5% или больше.")
            lines = ["📉 МОНИТОРИНГ ЦЕН КОНКУРЕНТОВ"]
            buttons = []
            for row in rows[:15]:
                checked = str(row.get("last_checked_at") or "")[:16].replace("T", " ") or "ещё не проверялась"
                lines.append(
                    f"\n#{row['id']} · {str(row['label'] or row['item_id'])[:70]}\n"
                    f"Цена: {row['last_price'] if row['last_price'] is not None else '—'} ₽ · "
                    f"порог {row['threshold_percent']:g}% · {'вкл' if row['enabled'] else 'выкл'}\n"
                    f"Проверка: {checked} UTC"
                )
                buttons.append((f"📈 История #{row['id']}", f"m:watch:history:{row['id']}"))
                buttons.append((f"{'⏸ Выключить' if row['enabled'] else '▶️ Включить'} #{row['id']}",
                                f"m:watch:toggle:{row['id']}"))
                buttons.append((f"🗑 Удалить #{row['id']}", f"m:watch:remove:{row['id']}"))
            return Reply("\n".join(lines)[:3900], tuple(buttons))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.warning("competitor_watch_list: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
    def competitor_watch_history(self, telegram_id: int, watch_id: str) -> Reply:
        """История публичной цены; watch_id проверяется внутри UserScope."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES)
            history = ctx.scope.competitor_watch_history(int(watch_id), 30)
            if history is None:
                return Reply("Наблюдение не найдено в текущем аккаунте.")
            watch, points = history["watch"], history["points"]
            if not points:
                return Reply("История пока пуста. Дождитесь следующего изменения цены.",
                             (("↩️ К наблюдениям", "m:watch:list:"),))
            prices = [float(point["price"]) for point in points]
            first, last = prices[0], prices[-1]
            delta = ((last - first) / first * 100) if first else 0.0
            direction = "📈" if delta > 0 else ("📉" if delta < 0 else "➖")
            lines = [
                f"📈 ИСТОРИЯ ЦЕНЫ · #{watch['id']}",
                str(watch.get("label") or watch.get("item_id") or "Карточка")[:100],
                f"Первая цена: {first:g} ₽ · последняя: {last:g} ₽",
                f"Минимум: {min(prices):g} ₽ · максимум: {max(prices):g} ₽",
                f"Изменение от первой точки: {direction} {delta:+.1f}%",
                "", "Последние изменения:",
            ]
            for point in reversed(points[-12:]):
                stamp = str(point["recorded_at"])[:16].replace("T", " ").removesuffix("Z")
                lines.append(f"• {stamp} UTC — {float(point['price']):g} ₽")
            lines += ["", "Учитываются только зафиксированные изменения публичной цены."]
            return Reply("\n".join(lines), (("↩️ К наблюдениям", "m:watch:list:"),))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (TypeError, ValueError):
            return Reply("Некорректный ID наблюдения.")
    def competitor_watch_toggle(self, telegram_id: int, watch_id: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES)
            parsed_id = int(watch_id)
            rows = ctx.scope.competitor_watches(100)
            row = next((entry for entry in rows if int(entry["id"]) == parsed_id), None)
            if row is None:
                return Reply("Наблюдение не найдено.")
            enabled = not bool(row.get("enabled"))
            changed = ctx.scope.competitor_watch_update(parsed_id, enabled=enabled)
            if not changed:
                return Reply("Не удалось изменить наблюдение.")
            updated = self.competitor_watch_list(telegram_id)
            prefix = "✅ Наблюдение включено.\n\n" if enabled else "⏸ Наблюдение приостановлено.\n\n"
            return Reply(prefix + updated.text, updated.menu)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (TypeError, ValueError):
            return Reply("Некорректный ID наблюдения.")
    def competitor_watch_remove(self, telegram_id: int, watch_id: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES)
            removed = ctx.scope.competitor_watch_remove(int(watch_id))
            return Reply("✅ Наблюдение удалено." if removed else "Наблюдение не найдено.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (TypeError, ValueError):
            return Reply("Некорректный ID наблюдения.")
    async def _auto_reprice_competitor(self, ctx: UserContext, client, watch: dict,
                                       competitor_price: int, baseline_price: int) -> dict | None:
        """Queue one conservative downward price step after a competitor lowers their public price."""
        watch_id = int(watch["id"])
        rule = await asyncio.to_thread(ctx.scope.competitor_price_rule_get, watch_id)
        if not rule or not bool(rule.get("auto_apply")) or competitor_price >= baseline_price:
            return None

        connection_id = ctx.scope.connection_id
        if connection_id is None:
            return {"status": "skipped_no_connection"}
        edit_ctx = await asyncio.to_thread(self.perms.authorize, ctx.telegram_id, Feature.EDIT_ITEMS,
                                           audit=False)
        if edit_ctx.user_id != ctx.user_id:
            return {"status": "skipped_user_changed"}
        edit_ctx = edit_ctx.for_connection(connection_id)

        own_item_id = str(rule.get("own_item_id") or "")
        if not own_item_id:
            return {"status": "skipped_no_item"}
        own = await client.get_item(own_item_id)
        if is_quantity_item(own):
            return {"status": "skipped_quantity", "message": QUANTITY_ITEM_NOTICE}
        if str(own.get("status") or "").upper() not in {"APPROVED", "ACTIVE"}:
            return {"status": "skipped_inactive"}
        current_price = _exact_positive_price(own.get("price"))
        floor = int(rule.get("min_price") or 1)
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        if rule.get("target_profit") is not None:
            floor = max(floor, self.pricing.profit_floor(
                settings, own_item_id, int(rule["target_profit"])))

        # Guard total downward movement over a rolling 24h window, not just each step.
        now = self.repo.clock()
        history = await asyncio.to_thread(
            ctx.scope.competitor_auto_reprice_history, own_item_id,
            iso(now - timedelta(hours=24)),
        )
        daily_limit = int(rule.get("max_daily_drop_percent") or 10)
        baseline = current_price
        if history:
            last_at = history[-1].get("updated_at")
            cooldown = int(rule.get("cooldown_minutes") or 60)
            try:
                last_dt = datetime.fromisoformat(str(last_at).replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if (now - last_dt.astimezone(timezone.utc)).total_seconds() < cooldown * 60:
                    return {"status": "skipped_cooldown", "retry_after_minutes": cooldown}
            except (TypeError, ValueError):
                return {"status": "skipped_history_unknown"}
            try:
                baseline = max(int(history[0]["old_price"]), current_price)
            except (KeyError, TypeError, ValueError):
                return {"status": "skipped_history_unknown"}
        # Apply the daily floor even on the very first automatic change.
        daily_floor = int(math.ceil(baseline * (100 - daily_limit) / 100))
        floor = max(floor, daily_floor)
        if current_price <= floor:
            return {"status": "skipped_daily_limit", "daily_limit_percent": daily_limit}

        recommendation = recommend_price(
            current_price=current_price,
            competitor_price=int(competitor_price),
            strategy=str(rule.get("strategy") or "undercut"),
            adjustment=int(rule.get("adjustment") or 0),
            min_price=floor,
        )
        target_price = cap_automatic_drop(
            current_price=current_price,
            target_price=recommendation.suggested_price,
            floor_price=floor,
            max_drop_percent=int(rule.get("max_drop_percent") or 10),
        )
        if target_price >= current_price:
            return {"status": "no_reduction"}

        # A listing with a recent paid/successful deal is left untouched for 24 hours.
        try:
            recent_sale = await self.pricing._sold_recently(
                edit_ctx, own_item_id, iso(self.repo.clock() - timedelta(hours=24)))
        except Exception as error:  # noqa: BLE001 — unknown sales state must not trigger an unattended write
            await asyncio.to_thread(ctx.scope.log, "competitor_auto_reprice", "skipped",
                                    f"watch={watch_id};sales_check={type(error).__name__}")
            return {"status": "skipped_sales_unknown"}
        if recent_sale:
            return {"status": "skipped_recent_sale"}

        try:
            change_id = await self.pricing.enqueue(
                edit_ctx, client, own_item_id, target_price, reason="competitor_auto_reprice")
        except PricingInputError as error:
            # A pending change or an unchanged/out-of-policy price is not retried as a second operation.
            await asyncio.to_thread(ctx.scope.log, "competitor_auto_reprice", "skipped",
                                    f"watch={watch_id};reason={str(error)[:100]}")
            return {"status": "skipped_queue_guard", "reason": str(error)[:120]}
        await asyncio.to_thread(ctx.scope.log, "competitor_auto_reprice", "queued",
                                f"watch={watch_id};change={change_id};item={own_item_id};"
                                f"price={current_price}->{target_price}")
        return {"status": "queued", "change_id": int(change_id), "old_price": current_price,
                "new_price": target_price}
    async def _competitor_check_connection(self, connection_id: int, telegram_id: int) -> None:
        try:
            ctx = await asyncio.to_thread(
                self.perms.authorize, telegram_id, Feature.COMPETITOR_PRICES, audit=False
            )
            ctx = ctx.for_connection(connection_id)
            watches = await asyncio.to_thread(ctx.scope.competitor_watches, 50)
            if not watches:
                return
            client = await self.connections.get_client(ctx, connection_id)
            for watch in watches:
                if not watch.get("enabled"):
                    continue
                try:
                    summary = await client.get_public_item_summary(str(watch["item_id"]))
                    if is_quantity_item(summary):
                        continue
                    current = float(summary.get("price"))
                    if current <= 0:
                        continue
                except Exception as error:  # noqa: BLE001
                    log.warning("competitor_price_read: %s", type(error).__name__)
                    continue
                now = self.repo.now_iso()
                await asyncio.to_thread(ctx.scope.competitor_price_snapshot, watch["id"], current, now)
                baseline = float(watch.get("last_alert_price") or watch.get("baseline_price") or current)
                threshold = float(watch.get("threshold_percent") or 5.0)
                changed = baseline > 0 and abs(current - baseline) / baseline * 100 >= threshold
                auto_result = None
                auto_price_marker = None
                auto_rule = await asyncio.to_thread(ctx.scope.competitor_price_rule_get, int(watch["id"]))
                auto_enabled = bool(auto_rule and auto_rule.get("auto_apply"))
                if auto_enabled:
                    auto_baseline = float(watch.get("last_auto_price") or watch.get("last_price")
                                          or watch.get("baseline_price") or current)
                    auto_changed = (auto_baseline > 0 and current < auto_baseline and
                                    (auto_baseline - current) / auto_baseline * 100 >= threshold)
                    if auto_changed:
                        try:
                            competitor_int = _exact_positive_price(current)
                            baseline_int = _exact_positive_price(auto_baseline)
                            auto_result = await self._auto_reprice_competitor(
                                ctx, client, watch, competitor_int, baseline_int)
                        except AccessDenied:
                            auto_result = {"status": "skipped_permission"}
                        except Exception as error:  # noqa: BLE001
                            log.warning("competitor_auto_reprice: %s", type(error).__name__)
                            auto_result = {"status": "error"}
                        if auto_result and auto_result.get("status") != "error":
                            auto_price_marker = current
                    else:
                        auto_price_marker = current
                await asyncio.to_thread(ctx.scope.competitor_watch_update, watch["id"], price=current,
                                        checked_at=now, auto_price=auto_price_marker)
                prefs = await asyncio.to_thread(ctx.scope.get_settings)
                if changed and prefs.get("notify_competitors", True) is False:
                    await asyncio.to_thread(ctx.scope.competitor_watch_update, watch["id"], alert_price=current)
                    continue
                if changed and self.notify_user is not None:
                    direction = "подешевела" if current < baseline else "подорожала"
                    text = (f"📉 Изменилась цена отслеживаемой карточки\n{str(summary.get('name') or watch['item_id'])[:140]}\n"
                            f"Было: {baseline:g} ₽ → стало: {current:g} ₽ ({direction})\n"
                            f"https://playerok.com/products/{watch['item_id']}")
                    if auto_result and auto_result.get("status") == "queued":
                        text += (f"\n\n🤖 Автоснижение: {auto_result['old_price']} → "
                                 f"{auto_result['new_price']} ₽ добавлено в защищённую очередь.")
                    try:
                        callback_params = inspect.signature(self.notify_user).parameters.values()
                        supports_silent = any(p.name == "silent" or p.kind == inspect.Parameter.VAR_KEYWORD
                                              for p in callback_params)
                    except (TypeError, ValueError):
                        supports_silent = False
                    try:
                        if supports_silent:
                            await self.notify_user(telegram_id, text, silent=prefs.get("notify_competitors_silent") is True)
                        else:
                            await self.notify_user(telegram_id, text)
                    except Exception as error:
                        log.warning("competitor_price_notify: %s", type(error).__name__)
                    else:
                        await asyncio.to_thread(ctx.scope.competitor_watch_update, watch["id"], alert_price=current)
        except AccessDenied:
            return
        except Exception as error:  # noqa: BLE001
            log.warning("competitor_prices_once: %s", type(error).__name__)

    async def competitor_prices_once(self) -> None:
        """Плановая проверка только публичных полей; подключения обрабатываются ограниченно параллельно."""
        rows = await asyncio.to_thread(self.repo.list_retryable_connections)
        if not rows:
            return
        semaphore = asyncio.Semaphore(3)

        async def run(connection_id: int, telegram_id: int) -> None:
            async with semaphore:
                await self._competitor_check_connection(connection_id, telegram_id)

        await asyncio.gather(*(run(row[0], row[2]) for row in rows), return_exceptions=True)
