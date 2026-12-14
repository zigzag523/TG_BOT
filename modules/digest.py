"""Утренний дайджест: продажи за сутки, EXPIRED, упавшие задачи, пересоздания, остатки автовыдачи.

Включается пользователем (по умолчанию выключен). Отправляется один раз в локальные сутки (processed_events),
только в окне [час, час+6) по часовому поясу отчётов; если Telegram не принял сообщение, отметка снимается.
Каждый раздел показывается только при наличии соответствующей возможности в подписке.
Сбой API Playerok не отменяет дайджест: раздел EXPIRED помечается «н/д».
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.connections import ClientAuthError
from core.permissions import Feature, UserContext
from database.repository import iso
from modules.customer_delivery import DEFAULT_ALERT_AT
from modules.recreate_schedule import TASK_TYPE as RECREATE_AUTO
from sales_stats import DEFAULT_STATS_TZ_NAME

log = logging.getLogger(__name__)
DEFAULT_HOUR, DEFAULT_MINUTE, WINDOW_HOURS = 9, 0, 6


def _money(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").rstrip("0").rstrip(".") + " ₽"


class DigestService:
    def __init__(self, repo, notify: Callable[[int, str], Awaitable[None]] | None = None):
        self.repo, self.notify = repo, notify

    @staticmethod
    def config(settings: dict[str, Any]) -> tuple[bool, int, int]:
        hour = settings.get("digest_hour", DEFAULT_HOUR)
        minute = settings.get("digest_minute", DEFAULT_MINUTE)
        if not isinstance(hour, int) or isinstance(hour, bool) or not 0 <= hour <= 23:
            hour = DEFAULT_HOUR
        if not isinstance(minute, int) or isinstance(minute, bool) or not 0 <= minute <= 59:
            minute = DEFAULT_MINUTE
        return settings.get("digest_enabled") is True, hour, minute

    @staticmethod
    def _tz(settings: dict[str, Any]) -> ZoneInfo:
        try:
            return ZoneInfo(str(settings.get("stats_timezone") or DEFAULT_STATS_TZ_NAME))
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(DEFAULT_STATS_TZ_NAME)

    async def build(self, ctx: UserContext, client=None) -> str:
        now = self.repo.clock().astimezone(timezone.utc)
        start, end, feats = iso(now - timedelta(hours=24)), iso(now), ctx.enabled_features
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        lines = ["☀️ Дайджест за 24 часа"]

        if Feature.SALES_STATS in feats:
            sold, total, _ = await asyncio.to_thread(ctx.scope.period_summary, "success_at", start, end)
            refunds, _, _ = await asyncio.to_thread(ctx.scope.period_summary, "refund_at", start, end)
            waiting, _, _ = await asyncio.to_thread(ctx.scope.period_summary, "paid_at", start, end)
            lines.append(f"💰 Продажи: {sold} на {_money(total)}; ждут подтверждения: {waiting}; возвраты: {refunds}")

        if Feature.RELIST_EXPIRED in feats:
            lines.append("♻️ EXPIRED: " + await self._expired(client))

        problems: list[str] = []
        if Feature.AUTOMATION_REPEAT in feats:
            for task in await asyncio.to_thread(ctx.scope.list_tasks):
                last = task.settings.get("last_result") or {}
                if task.task_type == RECREATE_AUTO and task.settings.get("quarantine_until", "") and task.settings["quarantine_until"] > end:
                    problems.append(f"задача #{task.id}: карантин до {task.settings['quarantine_until'][:16].replace('T', ' ')} UTC")
                elif task.enabled and isinstance(last, dict) and (last.get("error") or last.get("failed") or last.get("read_error")):
                    problems.append(f"задача #{task.id} ({task.task_type}): последний запуск с ошибкой")
        if Feature.EDIT_ITEMS in feats:
            failed_prices = await asyncio.to_thread(ctx.scope.failed_price_changes_since, start)
            if failed_prices:
                problems.append(f"изменений цены не применено: {failed_prices}")
        if Feature.AUTOMATION_REPEAT in feats or Feature.EDIT_ITEMS in feats:
            lines.append("⚠️ Сбои: " + ("; ".join(problems) if problems else "нет"))

        if Feature.RECREATE_ITEMS in feats:
            recent = await asyncio.to_thread(ctx.scope.recreate_recent, start)
            done = sum(r["status"] == "done" for r in recent)
            bad = [r for r in recent if r["status"] in ("failed", "unknown")]
            pending = await asyncio.to_thread(ctx.scope.recreate_blocking)
            text = f"🔁 Пересоздание: готово {done}, с ошибкой {len(bad)}, в работе/неясно {len(pending)}"
            if bad or pending:
                text += "\n" + "\n".join(f"  • {r['old_item_id']}: {r['status']}" for r in (bad + pending)[:3]) + "\n  Проверьте /recreate_retry"
            lines.append(text)

        if Feature.AUTO_DELIVERY in feats:
            alert_at = settings.get("stock_alert_at", DEFAULT_ALERT_AT)
            low = [r for r in await asyncio.to_thread(ctx.scope.list_customer_delivery_items)
                   if r.get("stock_left") is not None and r["stock_left"] <= (alert_at if isinstance(alert_at, int) else DEFAULT_ALERT_AT)]
            stuck = await asyncio.to_thread(ctx.scope.customer_deliveries_needing_attention)
            text = f"📦 Автовыдача: заканчивается {len(low)}, требуют проверки {len(stuck)}"
            text += "".join(f"\n  • {r['item_id']}: осталось {r['stock_left']}" for r in low[:3])
            text += "".join(f"\n  • сделка {r['playerok_deal_id']}: {r['status']}" for r in stuck[:3])
            lines.append(text)
        return "\n".join(lines)

    @staticmethod
    async def _expired(client) -> str:
        if client is None:
            return "н/д"
        try:
            page = await client.list_my_items("EXPIRED", None, 24)
        except ClientAuthError:
            raise
        except Exception:   # noqa: BLE001 — дайджест важнее одного раздела
            return "н/д"
        shown = sum(1 for i in page.get("items", []) if i.get("status") == "EXPIRED")
        total = page.get("total")
        return str(total) if isinstance(total, int) else f"{shown}{'+' if page.get('has_next') else ''}"

    def is_due(self, ctx: UserContext) -> bool:
        settings = ctx.scope.get_settings()
        enabled, hour, minute = self.config(settings)
        if not enabled:
            return False
        local = self.repo.clock().astimezone(self._tz(settings))
        elapsed_minutes = (local.hour * 60 + local.minute) - (hour * 60 + minute)
        return 0 <= elapsed_minutes < WINDOW_HOURS * 60

    async def send_if_due(self, ctx: UserContext, get_client: Callable[[], Awaitable[Any]]) -> bool:
        """True — дайджест отправлен. get_client вызывается только если пора слать."""
        if self.notify is None or not ctx.enabled_features or not await asyncio.to_thread(self.is_due, ctx):
            return False
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        local_date = self.repo.clock().astimezone(self._tz(settings)).date().isoformat()
        if not await asyncio.to_thread(ctx.scope.claim_event, "digest", local_date):
            return False
        try:
            try:
                client = await get_client()
            except ClientAuthError:
                client = None
            except Exception:   # noqa: BLE001
                client = None
            text = await self.build(ctx, client)
            await self.notify(ctx.telegram_id, text)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.release_event, "digest", local_date)
            raise
        except Exception as error:   # noqa: BLE001 — Telegram не принял: повторим на следующем проходе
            log.warning("digest: %s", type(error).__name__)
            await asyncio.to_thread(ctx.scope.release_event, "digest", local_date)
            return False
        await asyncio.to_thread(ctx.scope.log, "digest", "ok", local_date)
        return True
