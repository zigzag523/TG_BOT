"""Legacy listing rules remain available for inspection, stop and deletion only."""
from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Awaitable, Callable

from core.listing_safety import LISTING_POLICY_NOTICE, ListingPolicyError
from core.permissions import AccessDenied, Feature, UserContext
from database.models import Plan

log = logging.getLogger(__name__)
TASK_TYPE = "listing_rule"
DAY_LIMITS = {Plan.START: 0, Plan.PRO: 100, Plan.ULTRA: 300}      # товаров за 24 ч на пользователя
OWNER_DAY_LIMIT = 500
STATE_LABELS = {"active": "🟢 работает", "waiting": "⏳ ждёт старта", "stopped": "⏹ остановлено вами",
                "finished": "✅ завершено", "paused_unknown": "⛔ пауза: неясный исход",
                "paused_error": "⛔ пауза: ошибка", "paused_limit": "⏸ суточный лимит"}


def _parse(text: str) -> datetime:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def day_limit(ctx: UserContext) -> int:
    return OWNER_DAY_LIMIT if ctx.is_owner else DAY_LIMITS.get(ctx.plan, 0)


class ListingScheduleService:
    def __init__(self, repo, secrets, notify: Callable[[int, str], Awaitable[None]] | None = None,
                 pause: float = 0.6):
        self.repo, self.secrets, self.notify, self.pause = repo, secrets, notify, pause

    # ───────────── доступ и создание ─────────────

    @staticmethod
    def check_access(ctx: UserContext, rules: list[dict]) -> None:
        if Feature.EXCEL_IMPORT_LISTING not in ctx.enabled_features:
            raise PermissionError("Выставление товаров из Excel не включено в вашем тарифе.")
        repeating = [r["key"] for r in rules if r.get("enabled") and r.get("interval_minutes")]
        if repeating and Feature.AUTOMATION_REPEAT not in ctx.enabled_features:
            raise PermissionError("Расписание («Интервал») требует возможности «Повторная автоматизация». "
                                  "Для проверки без расписания уберите интервал. "
                                  "Правила с интервалом: " + ", ".join(repeating))
        if any(r.get("enabled") and r.get("publish") for r in rules) and day_limit(ctx) <= 0:
            raise PermissionError("Ваш тариф не позволяет массовое выставление.")

    def preview_lines(self, rules: list[dict], tz: tzinfo) -> list[str]:
        lines = []
        for r in rules:
            if not r["enabled"]:
                lines.append(f"• {r['key']}: ⚪ выключено (Вкл = нет) — пропускается")
                continue
            when = "один раз сразу" if not r["interval_minutes"] else f"каждые {_human_minutes(r['interval_minutes'])}"
            if r.get("start_at"):
                when += f", старт {datetime.fromisoformat(r['start_at']).astimezone(tz):%Y-%m-%d %H:%M}"
            if r.get("stop_at"):
                when += f", до {datetime.fromisoformat(r['stop_at']).astimezone(tz):%Y-%m-%d %H:%M}"
            if r.get("max_runs"):
                when += f", не более {r['max_runs']} запусков"
            lines.append(f"• {r['key']}: {r['per_run']} шт. × «{r['name'][:30]}» по {r['price']} ₽ — {when}; "
                         + ("публикация" if r["publish"] else "черновики"))
            if r["per_run"] > 1 and not r.get("variants") and "{" not in r["name"]:
                lines.append("   ↳ все названия одинаковые — так и задумано? Для нумерации добавьте {n} в название.")
        return lines

    async def apply(self, ctx: UserContext, connection_id: int, rules: list[dict]) -> list[str]:
        self.check_access(ctx, rules)
        raise ListingPolicyError()

    # ───────────── управление ─────────────

    async def _tasks(self, ctx: UserContext) -> list:
        tasks = [t for t in await asyncio.to_thread(ctx.scope.list_tasks) if t.task_type == TASK_TYPE]
        normalized = []
        for task in tasks:
            connection_id = task.settings.get("connection_id")
            if connection_id is None:
                if ctx.scope.connection_id is None or not await asyncio.to_thread(
                        ctx.scope.bind_legacy_task_to_active_connection, task.id):
                    continue
                connection_id = ctx.scope.connection_id
                task = dataclasses.replace(task, settings={**task.settings, "connection_id": int(connection_id)})
            normalized.append(task)
        return normalized

    async def _find(self, ctx: UserContext, key: str):
        """Поиск по ID задачи (без коллизий между аккаунтами) либо по метке, если она уникальна."""
        key = (key or "").strip()
        tasks = await self._tasks(ctx)
        if key.startswith("id_") and key[3:].isdigit():
            task_id = int(key[3:])
            return next((task for task in tasks if task.id == task_id), None)
        matches = [task for task in tasks if str(task.settings.get("rule_key") or "") == key]
        return matches[0] if len(matches) == 1 else None

    async def status(self, ctx: UserContext) -> list:
        return await self._tasks(ctx)

    async def has_active(self, ctx: UserContext, connection_id: int) -> bool:
        # main checks this before acquiring the marketplace client.
        return False

    async def stop(self, ctx: UserContext, key: str) -> bool:
        task = await self._find(ctx, key)
        if task is None:
            return False
        st = dict(task.settings, state="stopped", state_label=STATE_LABELS["stopped"])
        await asyncio.to_thread(ctx.scope.update_task_settings, task.id, st)
        await asyncio.to_thread(ctx.scope.set_task_enabled, task.id, False)
        await asyncio.to_thread(ctx.scope.log, "listing_rule_stop", "ok", f"key={st.get('rule_key')}")
        return True

    async def resume(self, ctx: UserContext, key: str) -> str:
        raise AccessDenied("listing_policy", LISTING_POLICY_NOTICE)

    async def delete(self, ctx: UserContext, key: str) -> bool:
        task = await self._find(ctx, key)
        if task is None:
            return False
        ref = task.settings.get("rule_ref")
        deleted = await asyncio.to_thread(ctx.scope.delete_task, task.id)
        if not deleted:
            return False
        if ref:
            await self._drop_secret(ctx, ref)
        await asyncio.to_thread(ctx.scope.log, "listing_rule_delete", "ok", f"key={task.settings.get('rule_key')}")
        return True

    async def _drop_secret(self, ctx: UserContext, ref: str) -> None:
        try:
            await asyncio.to_thread(self.secrets.delete, ref, ctx.user_id)
        except Exception:  # noqa: BLE001 — сиротский секрет не должен ломать управление
            log.warning("listing_rule: secret delete failed")

    async def created_last_24h(self, ctx: UserContext) -> int:
        cutoff = self.repo.clock() - timedelta(hours=24)
        total = 0
        for task in await self._tasks(ctx):
            for entry in task.settings.get("history", []):
                try:
                    if _parse(entry["at"]) >= cutoff:
                        total += int(entry.get("created", 0))
                except (KeyError, ValueError, TypeError):
                    continue
        return total

    async def run_due(self, ctx: UserContext, client, connection_id: int, tz: tzinfo = timezone.utc) -> int:
        return 0

    async def _run_task(self, ctx, client, connection_id, task, st: dict, now: datetime, tz: tzinfo) -> int:
        return 0

    async def _create_items(self, ctx, client, connection_id: int, rule: dict, items: list[dict],
                            *, task_id: int | None = None) -> dict:
        raise ListingPolicyError()


def _human_minutes(minutes: int) -> str:
    if minutes % 1440 == 0:
        return f"{minutes // 1440} дн"
    if minutes % 60 == 0:
        return f"{minutes // 60} ч"
    return f"{minutes} мин"
