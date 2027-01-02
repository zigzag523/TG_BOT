"""Аналитика и отчёты: вынесенные методы BotService (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Правило «нет данных ≠ ноль» сохраняется: отсутствующие поля остаются `None`.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from bot.replies import DENIED_OWNER, Reply
from bot.safe_value import safe_observed_counter as _safe_metric_int
from core.connections import ClientAuthError, ClientForbidden, ClientRateLimited
from core.permissions import AccessDenied, Feature
from database.repository import iso
from modules.statistics import build_report
from modules.item_sync import enrich_missing_metric_pairs

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


_ACCOUNT_READ_TIMEOUT = 8.0
_ACCOUNT_WORKERS = 2
_ACCOUNT_READ_POOL = ThreadPoolExecutor(max_workers=_ACCOUNT_WORKERS, thread_name_prefix="account-analytics")
_ACCOUNT_READ_SLOTS = threading.BoundedSemaphore(_ACCOUNT_WORKERS)


class AnalyticsOpsMixin:
    async def miniapp_item_testimonial_stats(self, telegram_id: int, item_id: str) -> dict:
        """Отзывы и рейтинг собственной карточки; чужие ID не раскрывают статистику."""
        item_key = str(item_id or "").strip()
        if not item_key or len(item_key) > 128:
            raise ValueError("invalid_item_id")
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.ITEMS_LIST)
        await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.SALES_STATS)
        summary = await asyncio.to_thread(ctx.scope.item_review_summary, item_key)
        return {"item_id": item_key, **summary}

    def _dashboard_metrics(self, telegram_id, active):
        try:
            ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST, audit=False)
            if ctx.scope.connection_id == active.id:
                return ctx.scope.latest_metric_totals()
        except Exception as error:  # noqa: BLE001 — a local preview is optional
            log.debug("dashboard_metrics: %s", type(error).__name__)
            return None

    def _dashboard_data_coverage(self, telegram_id, ctx, active, settings, now):
        """Expose only authorized metadata from the same verified shop."""
        if (active is None or getattr(ctx.scope, "connection_id", None) != active.id
                or not getattr(active, "credentials_ref", None)
                or not str(getattr(active, "playerok_account_id", None) or "").strip()):
            return []
        domains = set()
        for feature, names in (
            (Feature.ITEMS_LIST, {"catalog"}),
            (Feature.SALES_STATS, {"sales", "reviews", "wallet"}),
            (Feature.NEW_SALES, {"buyers"}),
        ):
            try:
                authorized = self.perms.authorize(telegram_id, feature, audit=False)
            except AccessDenied:
                continue
            if (authorized.user_id != ctx.user_id or authorized.team_role != ctx.team_role
                    or authorized.scope.connection_id != active.id):
                # The selected store/identity changed while the dashboard was built.
                return []
            if feature == Feature.SALES_STATS:
                names = set(names)
                if settings.get("stats_visible", True) is False:
                    names.discard("sales")
                if authorized.team_role not in (None, "operator"):
                    names.discard("wallet")
            domains.update(names)
        # Scope and entitlement may have changed since the first settings read.
        try:
            latest = self.perms.authorize_basic(telegram_id)
        except AccessDenied:
            return []
        if (latest.user_id != ctx.user_id or latest.team_role != ctx.team_role
                or latest.scope.connection_id != active.id):
            return []
        current = next((row for row in latest.scope.list_connections() if row.id == active.id), None)
        if (current is None or current.playerok_account_id != active.playerok_account_id
                or current.credentials_ref != active.credentials_ref):
            return []
        for feature, names in (
            (Feature.ITEMS_LIST, {"catalog"}),
            (Feature.SALES_STATS, {"sales", "reviews", "wallet"}),
            (Feature.NEW_SALES, {"buyers"}),
        ):
            if not self.perms.allows(latest, feature):
                domains.difference_update(names)
        from modules.data_coverage import build_data_coverage
        return build_data_coverage(settings, now, domains, current.status)

    async def miniapp_support_snapshot(self, telegram_id: int, connection_id: int) -> dict:
        """Owner-only manual diagnostic snapshot, no upstream call or raw log."""
        if type(connection_id) is not int or connection_id <= 0:
            raise ValueError("invalid_connection_id")
        import secrets
        from bot.version import BOT_VERSION
        from modules.support_snapshot import support_snapshot

        def binding():
            ctx = self.perms.authorize(telegram_id, Feature.ITEMS_LIST, audit=False)
            active = ctx.scope.get_connection(connection_id)
            if (ctx.team_role is not None or ctx.scope.connection_id != connection_id
                    or active is None or not active.playerok_account_id or not active.credentials_ref):
                raise AccessDenied("support_scope_changed", "Выберите ранее подтверждённый собственный магазин.")
            return ctx, active, (ctx.user_id, ctx.team_role, ctx.plan, active.status,
                                 active.playerok_account_id, active.credentials_ref, connection_id)

        def read():
            ctx, active, original = binding()
            settings = ctx.scope.get_settings()
            now = self.repo.clock()
            rows = self._dashboard_data_coverage(telegram_id, ctx, active, settings, now)
            _, latest_store, latest = binding()
            if latest != original or not any(row.get("domain") == "catalog" for row in rows):
                raise AccessDenied("support_scope_changed", "Аккаунт или права изменились. Повторите проверку.")
            text = support_snapshot(now, secrets.token_hex(6), latest_store.status, rows, BOT_VERSION)
            return {"connection_id": connection_id, "text": text, "schema": 1}
        return await asyncio.to_thread(read)

    async def miniapp_analytics(self, telegram_id: int) -> dict:
        """Live-метрики карточек и финансовая история активного аккаунта пользователя."""
        ctx, _connection_id, client = await self._api(telegram_id, Feature.ITEMS_LIST)
        # Never wait on Playerok for a fresh cache hit. For a miss, join
        # this connection's in-flight sync once, then recheck the snapshot.
        manager = getattr(self, "listeners", None)
        current_pass = getattr(manager, "catalog_pass", None)
        ready = current_pass(ctx.user_id, _connection_id) if callable(current_pass) else None
        for attempt in range(2):
            now_utc = self.repo.clock().astimezone(timezone.utc)
            items: list[dict] | None = None
            catalog_source = "playerok"
            catalog_cache_age_seconds: int | None = None
            try:
                settings = await asyncio.to_thread(ctx.scope.get_settings)
                cached_catalog = await asyncio.to_thread(ctx.scope.items_cache_list)
                metric_snapshot = await asyncio.to_thread(ctx.scope.latest_item_metric_snapshot)

                def parsed_utc(value: object) -> datetime | None:
                    if not isinstance(value, str) or not value:
                        return None
                    try:
                        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    except (TypeError, ValueError, OverflowError):
                        return None
                    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)

                catalog_synced = parsed_utc(settings.get("own_items_catalog_synced_at"))
                metrics_collected = parsed_utc(metric_snapshot.get("collected_at"))
                catalog_age = (now_utc - catalog_synced).total_seconds() if catalog_synced else None
                metrics_age = (now_utc - metrics_collected).total_seconds() if metrics_collected else None
                cached_ids = {str(row.get("id") or "") for row in cached_catalog if row.get("id")}
                snapshot_rows = metric_snapshot.get("items") if isinstance(metric_snapshot, dict) else []
                snapshot_by_id = {
                    str(row.get("id") or ""): row for row in snapshot_rows
                    if isinstance(row, dict) and row.get("id")
                } if isinstance(snapshot_rows, list) else {}
                # Reuse only a full, matching catalog and a metric batch younger than 30 minutes.
                # A partial cache or mismatched IDs always falls back to Playerok pagination.
                cache_is_complete = bool(cached_catalog) and cached_ids == set(snapshot_by_id)
                if (catalog_age is not None and 0 <= catalog_age <= 1800
                        and metrics_age is not None and 0 <= metrics_age < 1800
                        and cache_is_complete):
                    items = [{**row,
                              "views_counter": snapshot_by_id[str(row["id"])].get("views_counter"),
                              "deals_counter": snapshot_by_id[str(row["id"])].get("deals_counter")}
                             for row in cached_catalog]
                    catalog_source = "snapshot_cache"
                    catalog_cache_age_seconds = max(0, int(metrics_age))
            except Exception as error:  # noqa: BLE001 — повреждённый кэш не должен ломать аналитику
                log.debug("miniapp_analytics_cache_read: %s", type(error).__name__)
            if items is not None or attempt or ready is None:
                break
            await asyncio.wait_for(ready.wait(), timeout=30)
        if items is None:
            items = await self._fetch_all_items(client, None)
        # Only enrich a fresh observation batch. A cached batch must remain
        # internally consistent and opening it must not spend new API quota.
        if catalog_source != "snapshot_cache":
            await enrich_missing_metric_pairs(client, items)
        history = await asyncio.to_thread(ctx.scope.item_metric_history, 1000)
        local_sales_by_item = await asyncio.to_thread(ctx.scope.item_success_counts)
        if catalog_source == "snapshot_cache":
            # The cached batch is the current sample, not the previous one; exclude it
            # so views_delta is calculated against an older sample (or remains unknown).
            current_sample_at = str(metric_snapshot.get("collected_at") or "")
            history = [row for row in history if str(row.get("collected_at") or "") < current_sample_at]
        previous: dict[str, dict] = {}
        for row in history:
            previous.setdefault(str(row["item_id"]), row)

        view_values = [_safe_metric_int(item.get("views_counter")) for item in items]
        deal_values = [_safe_metric_int(item.get("deals_counter")) for item in items]
        # Do not report a partial sum as the total: a missing Playerok counter is
        # unknown data, not zero. Per-card values remain available in top_items.
        views_known = sum(value is not None for value in view_values)
        deals_known = sum(value is not None for value in deal_values)
        metrics_complete = bool(items) and views_known == len(items) and deals_known == len(items)
        total_views = sum(value for value in view_values if value is not None) if views_known == len(items) and items else None
        total_deals = sum(value for value in deal_values if value is not None) if deals_known == len(items) and items else None
        expired_count = sum(str(item.get("status") or "").upper() == "EXPIRED" for item in items)
        pairs = [(v, d) for v, d in zip(view_values, deal_values) if v is not None and d is not None]
        paired_views = sum(v for v, _ in pairs)
        sample = None
        if paired_views and not metrics_complete:
            sample = {"count": len(pairs), "percent": round(sum(d for _, d in pairs) * 100 / paired_views, 2)}
        no_deals = sum(views is not None and deals is not None and views >= 30 and deals == 0
                       for views, deals in zip(view_values, deal_values))
        top = sorted(items, key=lambda item: (
            _safe_metric_int(item.get("views_counter")) is not None,
            _safe_metric_int(item.get("views_counter")) if _safe_metric_int(item.get("views_counter")) is not None else -1,
        ), reverse=True)[:20]
        top_items = []
        for item in top:
            old = previous.get(str(item.get("id")))
            views = _safe_metric_int(item.get("views_counter"))
            deals = _safe_metric_int(item.get("deals_counter"))
            delta = None
            if old and old.get("views") is not None and views is not None:
                old_views = _safe_metric_int(old.get("views"))
                delta = views - old_views if old_views is not None and views >= old_views else None
            published_at = item.get("approval_date")
            created_at = item.get("created_at")
            age_source = "published" if published_at else "created" if created_at else None
            age_days = None
            age_value = published_at or created_at
            if age_value:
                try:
                    age_dt = datetime.fromisoformat(str(age_value).replace("Z", "+00:00"))
                    if age_dt.tzinfo is None:
                        age_dt = age_dt.replace(tzinfo=timezone.utc)
                    age_days = max(0, int((now_utc - age_dt.astimezone(timezone.utc)).total_seconds() // 86400))
                except (TypeError, ValueError):
                    age_days = None
            top_items.append({
                "id": str(item.get("id") or "")[:128],
                "name": str(item.get("name") or "Без названия")[:180],
                "photo_url": item.get("photo_url"),
                "status": str(item.get("status") or "UNKNOWN")[:40].upper(),
                "views": views,
                "deals": deals if deals is not None else local_sales_by_item.get(str(item.get("id") or "")),
                "deals_source": "playerok" if deals is not None else (
                    "local_history" if str(item.get("id") or "") in local_sales_by_item else None
                ),
                "conversion_percent": round(deals / views * 100, 2) if views and views > 0 and deals is not None else None,
                "views_delta": delta,
                "created_at": created_at,
                "published_at": published_at,
                "age_days": age_days,
                "age_source": age_source,
            })

        from modules.statistics import _timezone_for
        from sales_stats import period_bounds
        tz, _tz_name = _timezone_for(ctx.scope)
        start, end = period_bounds("month", now_utc.astimezone(tz))
        start_iso, end_iso = iso(start.astimezone(timezone.utc)), iso(end.astimezone(timezone.utc))

        sales = None
        all_time = None
        sales_ctx = self._optional_feature_context(telegram_id, Feature.SALES_STATS)
        if sales_ctx is not None:
            stats_settings = await asyncio.to_thread(sales_ctx.scope.get_settings)
            if stats_settings.get("stats_visible", True) is not False:
                sold_count, revenue, missing_price = await asyncio.to_thread(
                    sales_ctx.scope.period_summary, "success_at", start_iso, end_iso)
                waiting_count, waiting_total, waiting_missing = await asyncio.to_thread(
                    sales_ctx.scope.active_summary)
                sales = {
                    "period_days": 30,
                    "confirmed_count": sold_count,
                    "revenue": round(revenue, 2),
                    "missing_price_count": missing_price,
                    "waiting_count": waiting_count,
                    "waiting_total": round(waiting_total, 2),
                }
                all_sales_count, all_revenue, all_missing_price, all_unknown_date = await asyncio.to_thread(
                    sales_ctx.scope.all_time_sales_summary)
                all_refunds, refund_amount, missing_refund_price, refund_unknown_date = await asyncio.to_thread(
                    sales_ctx.scope.category_summary, "refund")
                all_cancellations, cancel_amount, missing_cancel_price, cancel_unknown_date = await asyncio.to_thread(
                    sales_ctx.scope.category_summary, "cancelled")
                all_waiting, all_waiting_amount, all_waiting_missing = await asyncio.to_thread(
                    sales_ctx.scope.active_summary)
                sync = stats_settings.get("sales_sync")
                history_status = sync.get("state") if isinstance(sync, dict) else None
                if stats_settings.get("sales_sync_cursor"):
                    history_status = "partial"
                settlement = await asyncio.to_thread(sales_ctx.scope.all_time_settlement_summary)
                all_time = {
                    "settlement": settlement,
                    "sales_count": int(all_sales_count),
                    "revenue": round(float(all_revenue), 2),
                    "missing_price": int(all_missing_price),
                    "sales_unknown_date_count": int(all_unknown_date),
                    "refund_count": int(all_refunds),
                    "refund_amount": round(float(refund_amount), 2),
                    "refund_missing_price": int(missing_refund_price),
                    "refund_unknown_date_count": int(refund_unknown_date),
                    "cancellation_count": int(all_cancellations),
                    "cancellation_amount": round(float(cancel_amount), 2),
                    "cancellation_missing_price": int(missing_cancel_price),
                    "cancellation_unknown_date_count": int(cancel_unknown_date),
                    "active_count": int(all_waiting),
                    "active_amount": round(float(all_waiting_amount), 2),
                    "active_missing_price": int(all_waiting_missing),
                    "source": "local_deal_history",
                    "history_status": history_status if history_status in ("running", "partial", "done") else "unknown",
                }

        profit = None
        profit_ctx = self._optional_feature_context(telegram_id, Feature.PROFIT)
        if profit_ctx is not None:
            summary = await asyncio.to_thread(profit_ctx.scope.period_profit_summary, start_iso, end_iso)
            profit = {
                "gross_profit": round(summary["gross_profit"], 2) if summary["gross_profit"] is not None else None,
                "missing_cost": int(summary["missing_cost"]),
                "costed_count": int(summary["costed_count"]),
                "receipt_cost_count": int(summary.get("receipt_cost_count", 0)),
                "estimated_cost_count": int(summary.get("estimated_cost_count", summary["costed_count"])),
                "nonintact_count": int(summary.get("nonintact_count", 0)),
            }
            if all_time is not None:
                all_summary = await asyncio.to_thread(
                    profit_ctx.scope.period_profit_summary, "0001-01-01T00:00:00Z", iso(now_utc + timedelta(seconds=1)))
                all_rows = await asyncio.to_thread(
                    profit_ctx.scope.period_profit_rows, "0001-01-01T00:00:00Z", iso(now_utc + timedelta(seconds=1)))
                from modules.profit import net_summary, profit_net_breakdown
                all_settings = await asyncio.to_thread(profit_ctx.scope.get_settings)
                net = net_summary(all_rows, all_settings)
                breakdown = profit_net_breakdown(net, all_settings)
                all_time.update({
                    "gross_profit": round(all_summary["gross_profit"], 2) if all_summary["gross_profit"] is not None else None,
                    **breakdown,
                    "missing_cost": int(all_summary["missing_cost"]),
                    "costed_count": int(all_summary["costed_count"]),
                    "profit_sales_count": int(all_summary["sales_count"]),
                    "receipt_cost_count": int(all_summary.get("receipt_cost_count", 0)),
                    "estimated_cost_count": int(all_summary.get("estimated_cost_count", all_summary["costed_count"])),
                    "nonintact_count": int(all_summary.get("nonintact_count", 0)),
                })

        # Mini App тоже собирает контрольную точку, но не чаще раза в 15 минут.
        # Сначала считаем дельты по предыдущему снимку, затем сохраняем текущие значения.
        latest_snapshot_at = (
            str(metric_snapshot.get("collected_at") or "") if catalog_source == "snapshot_cache"
            else max((str(row.get("collected_at") or "") for row in history), default="")
        )
        snapshot_due = catalog_source != "snapshot_cache"
        if snapshot_due and latest_snapshot_at:
            try:
                latest_dt = datetime.fromisoformat(latest_snapshot_at.replace("Z", "+00:00"))
                if latest_dt.tzinfo is None:
                    latest_dt = latest_dt.replace(tzinfo=timezone.utc)
                snapshot_due = (now_utc - latest_dt.astimezone(timezone.utc)).total_seconds() >= 900
            except ValueError:
                snapshot_due = True
        if snapshot_due and items:
            try:
                await asyncio.to_thread(ctx.scope.save_item_metric_snapshots, items)
            except Exception as error:  # noqa: BLE001 — аналитика чтения не должна падать из-за БД снимков
                log.warning("miniapp_metric_snapshot: %s", type(error).__name__)

        return {
            "items_count": len(items),
            "catalog_source": catalog_source,
            "catalog_cache_age_seconds": catalog_cache_age_seconds,
            "views_total": total_views,
            "deals_total": total_deals,
            "local_deals_total": sum(local_sales_by_item.values()),
            "local_deals_items_count": len(local_sales_by_item),
            "views_known_count": views_known,
            "deals_known_count": deals_known,
            "metrics_complete": metrics_complete,
            "expired_count": expired_count,
            "high_views_no_deals_count": no_deals if pairs else None,
            "conversion_sample": sample,
            "conversion_percent": round(total_deals / total_views * 100, 2)
            if total_views is not None and total_views > 0 and total_deals is not None else None,
            "top_items": top_items,
            "sales": sales,
            "all_time": all_time,
            "profit": profit,
        }
    async def miniapp_financials(self, telegram_id: int, period_days: int = 30) -> dict:
        """Периодическая финансовая сводка только из локальной истории сделок пользователя."""
        if isinstance(period_days, bool) or int(period_days) not in {7, 30, 90}:
            raise ValueError("unsupported_financial_period")
        days = int(period_days)
        from modules.statistics import _timezone_for

        now = self.repo.clock()
        base_ctx = await asyncio.to_thread(self._ctx, telegram_id)
        sales_ctx = await asyncio.to_thread(
            self._optional_feature_context, telegram_id, Feature.SALES_STATS
        )
        sales = None
        refunds = None
        cancellations = None
        stats_visible = (
            await asyncio.to_thread(sales_ctx.scope.get_settings)
            if sales_ctx is not None else {}
        )
        if sales_ctx is not None and stats_visible.get("stats_visible", True) is not False:
            tz, tz_name = await asyncio.to_thread(_timezone_for, sales_ctx.scope)
            local_end = now.astimezone(tz)
            local_start = local_end - timedelta(days=days)
            start_iso = iso(local_start.astimezone(timezone.utc))
            end_iso = iso(local_end.astimezone(timezone.utc))
            confirmed_count, revenue, missing_price = await asyncio.to_thread(
                sales_ctx.scope.period_summary, "success_at", start_iso, end_iso
            )
            waiting_count, waiting_total, waiting_missing = await asyncio.to_thread(
                sales_ctx.scope.active_summary
            )
            refund_count, refund_total, refund_missing = await asyncio.to_thread(
                sales_ctx.scope.period_summary, "refund_at", start_iso, end_iso
            )
            cancel_count, cancel_total, cancel_missing = await asyncio.to_thread(
                sales_ctx.scope.period_summary, "cancel_at", start_iso, end_iso
            )
            sales = {
                "confirmed_count": confirmed_count,
                "revenue": round(revenue, 2),
                "missing_price_count": missing_price,
                "waiting_count": waiting_count,
                "waiting_total": round(waiting_total, 2),
                "waiting_missing_price_count": waiting_missing,
            }
            _refund_all_count, _refund_all_amount, _refund_all_missing_price, refund_unknown_date = await asyncio.to_thread(
                sales_ctx.scope.category_summary, "refund")
            _cancel_all_count, _cancel_all_amount, _cancel_all_missing_price, cancel_unknown_date = await asyncio.to_thread(
                sales_ctx.scope.category_summary, "cancelled")
            refunds = {"count": refund_count, "amount": round(refund_total, 2),
                       "missing_price_count": refund_missing,
                       "unknown_date_count": refund_unknown_date}
            cancellations = {"count": cancel_count, "amount": round(cancel_total, 2),
                             "missing_price_count": cancel_missing,
                             "unknown_date_count": cancel_unknown_date}
        else:
            tz, tz_name = await asyncio.to_thread(_timezone_for, base_ctx.scope)
            local_end = now.astimezone(tz)
            local_start = local_end - timedelta(days=days)
            start_iso = iso(local_start.astimezone(timezone.utc))
            end_iso = iso(local_end.astimezone(timezone.utc))

        profit_ctx = await asyncio.to_thread(
            self._optional_feature_context, telegram_id, Feature.PROFIT
        )
        profit = None
        if profit_ctx is not None:
            summary = await asyncio.to_thread(
                profit_ctx.scope.period_profit_summary, start_iso, end_iso
            )
            from modules.profit import net_summary, profit_net_breakdown
            profit_rows = await asyncio.to_thread(
                profit_ctx.scope.period_profit_rows, start_iso, end_iso
            )
            profit_settings = await asyncio.to_thread(profit_ctx.scope.get_settings)
            net = net_summary(profit_rows, profit_settings)
            if sales is not None and summary["revenue"] is None:
                sales["revenue"] = None
            profit = {
                "sales_count": int(summary["sales_count"]),
                "revenue": round(summary["revenue"], 2) if summary["revenue"] is not None else None,
                "recorded_cost": round(float(summary["recorded_cost"]), 2),
                "gross_profit": round(summary["gross_profit"], 2) if summary["gross_profit"] is not None else None,
                "costed_count": int(summary["costed_count"]),
                "missing_cost": int(summary["missing_cost"]),
                "missing_price": int(summary["missing_price"]),
                **profit_net_breakdown(net, profit_settings),
                "receipt_cost_count": int(summary.get("receipt_cost_count", 0)),
                "estimated_cost_count": int(summary.get("estimated_cost_count", summary["costed_count"])),
                "nonintact_count": int(summary.get("nonintact_count", 0)),
            }
        return {
            "period_days": days,
            "timezone": str(tz_name)[:64],
            "start_at": start_iso,
            "end_at": end_iso,
            "sales": sales,
            "refunds": refunds,
            "cancellations": cancellations,
            "profit": profit,
        }
    async def miniapp_sku_economics(self, telegram_id: int, period_days: int, connection_id: int, *, compare: bool = False) -> dict:
        """Local read only, with exact current actor/store binding before and after reading."""
        if type(period_days) is not int or period_days not in (7, 30, 90) or type(compare) is not bool:
            raise ValueError("invalid_period")
        if type(connection_id) is not int or connection_id <= 0:
            raise ValueError("invalid_connection_id")
        from modules.sku_economics import MAX_SOURCE_ROWS, sku_economics
        from modules.statistics import _timezone_for

        def binding():
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT, audit=False)
            store = ctx.scope.get_connection(connection_id)
            if (ctx.scope.connection_id != connection_id or store is None or store.status != "active"
                    or not store.playerok_account_id or not store.credentials_ref):
                raise AccessDenied("sku_connection_changed", "Выберите подтверждённый магазин.")
            return ctx, (ctx.user_id, ctx.team_role, ctx.plan, store.playerok_account_id,
                         store.credentials_ref, connection_id)

        def read():
            ctx, original = binding()
            tz, tz_name = _timezone_for(ctx.scope)
            end = self.repo.clock().astimezone(tz)
            start = end - timedelta(days=period_days)
            start_iso, end_iso = iso(start), iso(end)
            prior_iso = iso(start - timedelta(days=period_days)) if compare else None
            # One bounded SQLite snapshot covers both adjacent periods; no
            # second read can see a different cost revision midway.
            rows = ctx.scope.sku_period_rows(prior_iso or start_iso, end_iso, MAX_SOURCE_ROWS + 1)
            result = sku_economics(rows, start_iso, end_iso,
                                   prior_rows=rows if compare else None, prior_start=prior_iso)
            _, latest = binding()
            if original != latest:
                raise AccessDenied("sku_connection_changed", "Активный магазин изменился.")
            return {**result, "connection_id": connection_id, "period_days": period_days,
                    "start_at": start_iso, "end_at": end_iso, "timezone": str(tz_name)[:64],
                    "coverage": "local_history_only", "currency": "RUB"}

        return await asyncio.to_thread(read)

    async def miniapp_owner_portfolio(self, telegram_id: int, period_days: int) -> dict:
        """Owner-only exact-store local comparison. Legacy team portfolio remains unchanged."""
        if type(period_days) is not int or period_days not in (7, 30, 90):
            raise ValueError("unsupported_period")
        from modules.statistics import _timezone_for
        from modules.sku_economics import MAX_SOURCE_ROWS
        from modules.portfolio_coverage import portfolio_observation, summarize_portfolio

        def actor_binding(feature):
            ctx = self.perms.authorize(telegram_id, feature, audit=False)
            if ctx.team_role is not None or ctx.telegram_id != telegram_id or ctx.scope.user_id != ctx.user_id:
                raise AccessDenied("portfolio_owner_only", "Сравнение магазинов доступно только владельцу.")
            return ctx

        def fingerprint(ctx):
            return ctx.user_id, ctx.telegram_id, ctx.team_role, ctx.plan, ctx.enabled_features

        def verified(row):
            return (row is not None and row.status == "active"
                    and isinstance(row.credentials_ref, str) and bool(row.credentials_ref.strip())
                    and isinstance(row.playerok_account_id, str) and bool(row.playerok_account_id.strip())
                    and row.playerok_account_id == row.playerok_account_id.strip())

        def read():
            base = actor_binding(Feature.SALES_STATS)
            owner = fingerprint(base)

            def current_actor():
                latest = actor_binding(Feature.SALES_STATS)
                if fingerprint(latest) != owner:
                    raise AccessDenied("portfolio_scope_changed", "Права изменились. Откройте отчёт заново.")
                return latest

            def profit_access():
                try:
                    allowed = actor_binding(Feature.PROFIT)
                except AccessDenied:
                    return False
                if fingerprint(allowed) != owner:
                    raise AccessDenied("portfolio_scope_changed", "Права изменились. Откройте отчёт заново.")
                return True

            include_cost = profit_access()
            tz, tz_name = _timezone_for(base.scope)
            end_at = self.repo.clock().astimezone(tz)
            start, end = iso(end_at - timedelta(days=period_days)), iso(end_at)
            connections = base.scope.list_connections()
            # Maximum configured live connections is 20; historical excess
            # remains explicitly outside this bounded projection.
            selected = connections[:20]
            truncated = len(connections) > len(selected)
            accounts = []

            def bound_store(connection, latest):
                scoped = latest.for_connection(connection.id).scope
                if scoped.connection_id != connection.id or scoped.user_id != base.user_id:
                    return None, "changed"
                row = scoped.get_connection(connection.id)
                if (row is None or row.id != connection.id or row.user_id != base.user_id
                        or row.status != connection.status or row.playerok_account_id != connection.playerok_account_id
                        or row.credentials_ref != connection.credentials_ref):
                    return None, "changed"
                if not verified(row):
                    return None, "unverified"
                if scoped.get_settings().get("stats_visible", True) is False:
                    return None, "hidden"
                return scoped, "observed"

            for index, connection in enumerate(selected, 1):
                account = {"connection_id": connection.id, "label": f"Аккаунт {index}",
                           "status": "unavailable", "observation": None}
                try:
                    latest = current_actor()
                    if profit_access() != include_cost:
                        raise AccessDenied("portfolio_scope_changed", "Права изменились. Откройте отчёт заново.")
                    scope, status = bound_store(connection, latest)
                    account["status"] = status
                    if scope is not None:
                        rows = scope.portfolio_period_rows(start, end, MAX_SOURCE_ROWS + 1, include_cost=include_cost)
                        observed = portfolio_observation(rows, start, end, include_cost=include_cost)
                        _, status = bound_store(connection, current_actor())
                        if status == "observed":
                            account["status"] = "observed" if observed is not None else "period_too_large"
                            account["observation"] = observed
                        else:
                            account["status"] = status
                except AccessDenied:
                    raise
                except Exception as error:  # a store failure is not a zero sale count
                    log.warning("portfolio store read: %s", type(error).__name__)
                    account["status"], account["observation"] = "unavailable", None
                accounts.append(account)

            latest = current_actor()
            if profit_access() != include_cost:
                raise AccessDenied("portfolio_scope_changed", "Права изменились. Откройте отчёт заново.")
            if [row.id for row in latest.scope.list_connections()] != [row.id for row in connections]:
                truncated = True
            for connection, account in zip(selected, accounts):
                if account["observation"] is not None:
                    try:
                        _, status = bound_store(connection, latest)
                    except Exception:  # don't expose a failed final binding
                        status = "unavailable"
                    if status != "observed":
                        account["status"], account["observation"] = status, None
            # The comparison is local-only; current authorization is rechecked before return.
            current_actor()
            if profit_access() != include_cost:
                raise AccessDenied("portfolio_scope_changed", "Права изменились. Откройте отчёт заново.")
            return {"version": 1, "source": "local_deals", "coverage": "observed_only",
                    "currency": "RUB", "currency_basis": "local_model", "period_days": period_days,
                    "start_at": start, "end_at": end, "timezone": str(tz_name)[:64],
                    "profit_available": include_cost, "truncated": truncated,
                    "accounts": accounts, "aggregate": summarize_portfolio(accounts, truncated=truncated)}

        return await asyncio.to_thread(read)

    async def miniapp_accounts_analytics(self, telegram_id: int, period_days: int = 30) -> dict:
        """Сводка по собственным подключениям пользователя; только локально сохранённые сделки."""
        if isinstance(period_days, bool) or int(period_days) not in {7, 30, 90}:
            raise ValueError("unsupported_period")
        days = int(period_days)
        # SQLite's busy timeout may outlive the HTTP request. No unbounded
        # executor queue, and a cancelled waiter cannot recycle a running slot.
        slots = _ACCOUNT_READ_SLOTS
        if not slots.acquire(blocking=False):
            raise TimeoutError
        stopped = threading.Event()
        try:
            future = _ACCOUNT_READ_POOL.submit(self._read_accounts, telegram_id, days, stopped)
        except BaseException:
            slots.release()
            raise
        future.add_done_callback(lambda _: slots.release())
        try:
            async with asyncio.timeout(_ACCOUNT_READ_TIMEOUT):
                return await asyncio.wrap_future(future)
        finally:
            stopped.set()

    def _accounts_binding(self, telegram_id: int, checkpoint):
        checkpoint()
        base = self.perms.authorize(telegram_id, Feature.SALES_STATS, audit=False)
        if base.telegram_id != telegram_id or base.scope.user_id != base.user_id:
            raise AccessDenied("accounts_scope_changed", "Откройте отчёт заново.")
        membership = None
        if base.team_role is not None:
            membership = next((row for row in base.scope.team_members_list()
                               if row["member_telegram_id"] == telegram_id and row["consent_status"] == "accepted"
                               and row["role"] == base.team_role), None)
            if not membership:
                raise AccessDenied("accounts_scope_changed", "Права доступа изменились.")
        connections = base.scope.list_connections()
        settings = {}
        for store in connections:
            checkpoint()
            settings[store.id] = base.for_connection(store.id).scope.get_settings()
        checkpoint()
        # Connection snapshots include status, verified account and credential reference.
        # Preserve the existing multi-store scope, including hidden rows with null totals.
        revision = (base.user_id, base.telegram_id, base.team_role, base.is_owner, base.plan,
                    base.enabled_features, base.scope.connection_id, membership,
                    base.scope.current_subscription(), connections,
                    tuple(row.get("stats_visible", True) is not False for row in settings.values()))
        return base, connections, settings, revision

    def _read_accounts(self, telegram_id: int, days: int, stopped: threading.Event) -> dict:
        def checkpoint():
            if stopped.is_set():
                raise TimeoutError

        base, connections, by_store, original = self._accounts_binding(telegram_id, checkpoint)
        now = self.repo.clock().astimezone(timezone.utc)
        start = iso(now - timedelta(days=days))
        end = iso(now + timedelta(seconds=1))
        rows: list[dict] = []
        for index, connection in enumerate(connections, 1):
            checkpoint()
            scoped = base.for_connection(connection.id)
            settings = by_store[connection.id]
            if settings.get("stats_visible", True) is False:
                rows.append({"connection_id": connection.id, "label": f"Аккаунт {index}", "visible": False,
                             "sales_count": None, "revenue": None, "refund_count": None, "refund_amount": None,
                             "profit": None})
                continue
            sales_count, revenue, missing = scoped.scope.period_summary("success_at", start, end)
            checkpoint()
            refund_count, refund_amount, _ = scoped.scope.period_summary("refund_at", start, end)
            profit = None
            if Feature.PROFIT in base.enabled_features:
                checkpoint()
                summary = scoped.scope.period_profit_summary(start, end)
                checkpoint()
                profit_rows = scoped.scope.period_profit_rows(start, end)
                from modules.profit import net_summary
                checkpoint()
                net = net_summary(profit_rows, settings)
                # The portfolio shows total profit, not a partial costed subset.
                if net["net_count"] and net["net_count"] == summary["sales_count"]:
                    profit = round(float(net["net_profit"]), 2)
            rows.append({"connection_id": connection.id, "label": f"Аккаунт {index}", "visible": True,
                         "sales_count": int(sales_count), "revenue": round(float(revenue), 2),
                         "missing_price": int(missing), "refund_count": int(refund_count),
                         "refund_amount": round(float(refund_amount), 2), "profit": profit})
        visible = [row for row in rows if row["visible"]]
        aggregate = {
            "sales_count": sum(row["sales_count"] or 0 for row in visible),
            "revenue": round(sum(row["revenue"] or 0 for row in visible), 2),
            "refund_count": sum(row["refund_count"] or 0 for row in visible),
            "refund_amount": round(sum(row["refund_amount"] or 0 for row in visible), 2),
            "profit": (round(sum(row["profit"] or 0 for row in visible), 2)
                       if visible and all(row["profit"] is not None for row in visible) else None),
        }
        _, _, _, latest = self._accounts_binding(telegram_id, checkpoint)
        if latest != original:
            raise AccessDenied("accounts_scope_changed", "Права или аккаунты изменились. Откройте отчёт заново.")
        return {"period_days": days, "start_at": start, "end_at": end, "accounts": rows,
                "aggregate": aggregate,
                "note": ("Данные только из локальной истории сделок подключений. Отсутствующие и не синхронизированные сделки "
                         "не учитываются. Итоговая прибыль доступна только при расчёте по всем продажам видимых аккаунтов; "
                         "себестоимость при просмотре не проставляется.")}

    async def miniapp_seller_account(self, telegram_id: int) -> dict:
        """Свежий профиль собственного аккаунта и доступный баланс."""
        self._ctx(telegram_id)
        access_ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS)
        if getattr(access_ctx, "team_role", None) not in (None, "operator"):
            raise AccessDenied(
                "team_role_restricted",
                "Просмотр профиля продавца и баланса доступен только владельцу магазина и оператору.",
            )
        ctx, connection_id, client = await self._api(telegram_id, Feature.SALES_STATS)
        snapshot = await client.get_account_snapshot()
        balance = None
        balance_error = None
        try:
            balance = await client.get_balance()
        except (ClientAuthError, ClientRateLimited):
            raise
        except ClientForbidden:
            balance_error = "forbidden"
        except Exception:  # noqa: BLE001 — профиль остаётся полезен даже если endpoint баланса недоступен
            balance_error = "unavailable"
        return {"connection_id": connection_id, "account": snapshot, "balance": balance,
                "balance_available": bool(balance), "balance_error": balance_error,
                "note": "Показаны только данные собственного подключённого аккаунта."}
    def _analytics_now(self) -> datetime:
        """Текущее UTC-время из общего источника (репозиторий/часы), а не из окружения."""
        repo = getattr(self, "repo", None)
        clock = getattr(repo, "clock", None)
        if callable(clock):
            moment = clock()
            return moment.astimezone(timezone.utc) if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc)

    def _cache_age_seconds(self, cached_at: object) -> int | None:
        """Возраст снимка в секундах; неизвестное/битое время — None, а не ноль."""
        if not isinstance(cached_at, str) or not cached_at:
            return None
        try:
            moment = datetime.fromisoformat(cached_at.replace("Z", "+00:00"))
        except (TypeError, ValueError, OverflowError):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return max(0, int((self._analytics_now() - moment.astimezone(timezone.utc)).total_seconds()))

    @staticmethod
    def _cache_age_label(seconds: int) -> str:
        if seconds < 60:
            return f"{seconds} с назад"
        if seconds < 3600:
            return f"{seconds // 60} мин назад"
        if seconds < 86400:
            return f"{seconds // 3600} ч назад"
        return f"{seconds // 86400} дн назад"

    async def miniapp_seller_transactions(self, telegram_id: int, cursor: str | None = None) -> dict:
        if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 512):
            raise ValueError("invalid_transaction_cursor")
        self._ctx(telegram_id)
        access_ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS)
        if getattr(access_ctx, "team_role", None) not in (None, "operator"):
            raise AccessDenied(
                "team_role_restricted",
                "История операций кошелька доступна только владельцу магазина и оператору.",
            )
        ctx, _connection_id, client = await self._api(telegram_id, Feature.SALES_STATS)
        try:
            page = await client.list_transactions(cursor=cursor, first=24)
        except (ClientAuthError, ClientForbidden, ClientRateLimited):
            # 401/403 are definitive permission failures, not transient outages.
            # Never mask a wallet endpoint prohibition with an old cached snapshot.
            raise
        except Exception:
            if cursor is None:
                cached = (await asyncio.to_thread(ctx.scope.get_settings)).get("seller_transactions_cache")
                if isinstance(cached, dict) and isinstance(cached.get("items"), list):
                    age = self._cache_age_seconds(cached.get("cached_at"))
                    warning = "Playerok временно недоступен. Показаны последние успешно загруженные операции."
                    if age is not None:
                        warning = (f"Playerok временно недоступен. Показаны операции, загруженные "
                                   f"{self._cache_age_label(age)}.")
                    return {**cached, "stale": True, "cache_age_seconds": age, "warning": warning}
            raise
        page_data = page if isinstance(page, dict) else {}
        items = []
        seen = set()
        for row in page_data.get("items") or []:
            if not isinstance(row, dict):
                continue
            key = str(row.get("id") or "").strip()
            if key and key in seen:
                continue
            seen.add(key)
            items.append(dict(row))
        # Реквизиты/props уже удалены в PlayerokClient; здесь оставляем только ленту и агрегаты страницы.
        inflow = Decimal("0")
        outflow = Decimal("0")
        fees = Decimal("0")
        invalid_amounts = 0
        for row in items:
            parsed: dict[str, Decimal | None] = {}
            for field in ("value", "fee"):
                raw_amount = row.get(field)
                if raw_amount is None or not str(raw_amount).strip():
                    row[field] = None
                    parsed[field] = None
                    # Комиссия может отсутствовать у конкретной операции — это не ошибка данных.
                    if field == "value":
                        invalid_amounts += 1
                    continue
                try:
                    amount = Decimal(str(raw_amount).strip())
                except (InvalidOperation, TypeError, ValueError):
                    amount = None
                if amount is None or not amount.is_finite():
                    row[field] = None
                    if field == "fee":
                        row["invalid_fee"] = True
                    invalid_amounts += 1
                    parsed[field] = None
                else:
                    parsed[field] = amount
            if row.get("status") != "CONFIRMED":
                continue
            value, fee = parsed["value"], parsed["fee"]
            direction = str(row.get("direction") or "").strip().upper()
            if value is not None and direction in {"IN", "INCOMING"}:
                inflow += abs(value)
            elif value is not None and direction in {"OUT", "OUTGOING"}:
                outflow += abs(value)
            if fee is not None:
                fees += abs(fee)
        end_cursor = page_data.get("end_cursor")
        can_continue = bool(page_data.get("has_next") and items and isinstance(end_cursor, str)
                            and end_cursor.strip() and len(end_cursor) <= 512 and end_cursor != cursor)
        result = {"items": items, "has_next": can_continue,
                  "incomplete": bool(page_data.get("incomplete") or (page_data.get("has_next") and not can_continue)),
                  "end_cursor": end_cursor, "total": page_data.get("total"),
                  "page_summary": {"inflow": str(inflow), "outflow": str(outflow), "fees": str(fees)},
                  "invalid_amount_count": invalid_amounts, "stale": False}
        if cursor is None:
            # Время снимка храним вместе с данными: без него нельзя честно сказать,
            # насколько устарел показанный кэш.
            payload = {**result, "cached_at": iso(self._analytics_now())}
            try:
                await asyncio.to_thread(ctx.scope.update_settings, {"seller_transactions_cache": payload})
            except ValueError:
                log.debug("Wallet snapshot exceeds settings capacity")
        return result
    def _stats(self, telegram_id: int, kind: str) -> Reply:
        ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS)        # проверка на каждый запрос отчёта
        if ctx.scope.get_settings().get("stats_visible", True) is False:
            return Reply("Отчёты статистики отключены. Данные продолжают собираться.",
                         (("🟢 Включить отчёты", "m:stats:toggle:"),))
        menu = [(t, f"stats_{k}") for t, k in (("За 1 день", "day"), ("За 7 дней", "week"), ("За 30 дней", "month"))
                if k != kind]
        menu.append(("🔕 Отключить отчёты" if ctx.scope.get_settings().get("stats_visible", True) is not False
                     else "🟢 Включить отчёты", "m:stats:toggle:"))
        return Reply(build_report(ctx.scope, kind, self.repo.clock()), tuple(menu))
    def stats_toggle(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS)
            visible = ctx.scope.get_settings().get("stats_visible", True) is not False
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        self.set_stats_visible(telegram_id, not visible)
        return self._stats(telegram_id, "day")
    def set_stats_visible(self, telegram_id: int, visible: bool) -> Reply:
        try:
            ctx = self._team_operator_ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        ctx.scope.update_settings({"stats_visible": bool(visible)})
        return Reply("Отчёты статистики включены." if visible else "Отчёты статистики отключены. Данные продолжают собираться.")
    def owner_stats(self, telegram_id: int) -> Reply:
        try:
            self._owner(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        c = self.repo.owner_counts()
        fmt = lambda d: ", ".join(f"{k} {v}" for k, v in sorted(d.items())) or "—"
        return Reply(f"📈 Сводка сервиса\nПользователи: {fmt(c['users'])}\nПодписки сейчас: {fmt(c['plans'])}\n"
                     f"Коды: {fmt(c['licenses'])}\nВыдачи: {fmt(c['deliveries'])}")
    async def items_analytics(self, telegram_id: int) -> Reply:
        try:
            ctx, _connection_id, client = await self._api(telegram_id, Feature.ITEMS_LIST)
            items = await self._fetch_all_items(client, None)
            await enrich_missing_metric_pairs(client, items)
            history = await asyncio.to_thread(ctx.scope.item_metric_history, 500)
            previous: dict[str, dict] = {}
            for row in history:
                previous.setdefault(str(row["item_id"]), row)
            await asyncio.to_thread(ctx.scope.save_item_metric_snapshots, items)
            metric_rows = [
                (item, _safe_metric_int(item.get("views_counter")),
                 _safe_metric_int(item.get("deals_counter")))
                for item in items
            ]
            views_known = sum(views is not None for _item, views, _deals in metric_rows)
            deals_known = sum(deals is not None for _item, _views, deals in metric_rows)
            total_views = (sum(views for _item, views, _deals in metric_rows if views is not None)
                           if items and views_known == len(items) else None)
            total_deals = (sum(deals for _item, _views, deals in metric_rows if deals is not None)
                           if items and deals_known == len(items) else None)
            dates_known = sum(bool(item.get("created_at")) for item in items)
            ratio = (total_deals / total_views * 100) if total_views is not None and total_views > 0 and total_deals is not None else None
            high_views_no_deals = [item for item, views, deals in metric_rows
                                   if views is not None and deals is not None and views >= 30 and deals == 0]
            expired_count = sum(str(item.get("status") or "").upper() == "EXPIRED" for item in items)
            lines = ["📊 АНАЛИТИКА КАРТОЧЕК", f"Карточек в выборке: {len(items)}",
                     f"Просмотры суммарно: {total_views if total_views is not None else 'нет данных (Playerok не вернул счётчики по всем карточкам)'}",
                     f"Сделки суммарно: {total_deals if total_deals is not None else 'нет данных (Playerok не вернул счётчики по всем карточкам)'}",
                     f"Наблюдаемых сделок на 100 просмотров: {ratio:.2f} (соотношение счётчиков)" if ratio is not None
                     else "Наблюдаемых сделок на 100 просмотров: нет данных",
                     f"Дата создания доступна: {dates_known}/{len(items)} карточек",
                     "\nТОП ПО ПРОСМОТРАМ"]
            ranked = sorted(metric_rows, key=lambda row: row[1] if row[1] is not None else -1, reverse=True)
            for item, views, deals in ranked[:12]:
                old = previous.get(str(item.get("id")))
                trend = ""
                old_views = _safe_metric_int(old.get("views")) if old else None
                if views is not None and old_views is not None and views >= old_views:
                    delta = views - old_views
                    trend = f" · разница показаний {delta:+d}"
                views_label = str(views) if views is not None else "—"
                deals_label = str(deals) if deals is not None else "—"
                lines.append(f"• {str(item.get('name') or 'Без названия')[:46]} — {views_label} просмотров, {deals_label} сделок{trend}")
            if not items:
                lines.append("Товаров не найдено.")
            lines.append("\n🧠 РЕКОМЕНДАЦИИ")
            if high_views_no_deals:
                lines.append(f"• У {len(high_views_no_deals)} карточек 30+ наблюдаемых просмотров при нулевом счётчике сделок. Можно проверить карточки вручную; период и смысл счётчиков не подтверждены.")
            if expired_count:
                lines.append(f"• Истекло {expired_count} карточек. Перед перевыставлением проверьте актуальность цены и наличие товара.")
            if dates_known < len(items):
                lines.append(f"• Для {len(items) - dates_known} карточек Playerok не вернул дату создания. Не используйте возраст этих карточек для автоматических решений.")
            if not high_views_no_deals and not expired_count and dates_known == len(items):
                lines.append("• Явных проблем по доступным счётчикам не найдено. Продолжайте собирать контрольные точки.")
            lines.append("\nПовторное открытие экрана собирает следующую контрольную точку для сравнения динамики. Счётчики не доказывают уникальную конверсию или эффект продвижения.")
            return Reply("\n".join(lines)[:3900])
        except Exception as error:
            return await self._api_error(telegram_id, error)
