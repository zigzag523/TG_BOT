"""Запуск повторяющихся задач пользователя. Сейчас поддерживается безопасное перевыставление EXPIRED."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from core.listing_safety import LISTING_POLICY_NOTICE
from core.permissions import AccessDenied, Feature, UserContext
from database.repository import iso, parse_iso
from modules.relist import RelistService

MIN_INTERVAL_MINUTES, MAX_INTERVAL_MINUTES = 15, 1440


TASK_TITLES = {"relist_expired": "♻️ Перевыставление просроченных", "recreate_auto": "🔄 Пересоздание старых товаров"}


def describe_task(task) -> str:
    """Задача человеческим языком: что делает, как часто, сколько за раз, включена ли."""
    s = task.settings or {}
    try:
        every = int(s.get("interval_minutes", 0))
    except (TypeError, ValueError):
        every = 0
    when = "по расписанию" if every <= 0 else (f"каждые {every // 60} ч" if every % 60 == 0 else f"каждые {every} мин")
    per = s.get("limit") or s.get("per_run")
    body = f"{when}" + (f", до {per} шт. за раз" if per else "")
    if task.task_type == "recreate_auto" and s.get("per_day"):
        body += f", не больше {s['per_day']} в сутки"
    if s.get("quarantine_until"):
        body += "\n⛔ карантин после ошибки (снять: /recreate_unquarantine)"
    title = TASK_TITLES.get(task.task_type, task.task_type)
    return f"#{task.id} {title} — {'🟢 включена' if task.enabled else '⚪ выключена'}\n{body}"


class AutomationInputError(ValueError):
    pass


class AutomationRunner:
    def __init__(self, relist: RelistService, notify=None):
        self.relist = relist
        self.notify = notify          # async (telegram_id, text); сообщает владельцу профиля о сбое задачи

    async def _report_failure(self, ctx: UserContext, task_id: int, reason: str) -> None:
        if self.notify is None:
            return
        try:
            await self.notify(ctx.telegram_id, f"⚠️ Автоматизация #{task_id}: {reason}\nПроверьте /automation_list и товары.")
        except asyncio.CancelledError:
            raise
        except Exception:   # noqa: BLE001 — уведомление не должно ломать расписание
            pass

    async def create_relist_task(self, ctx: UserContext, interval_minutes: int, limit: int = 5):
        if Feature.AUTOMATION_REPEAT not in ctx.enabled_features:
            raise PermissionError("Повторная автоматизация не включена.")
        if Feature.RELIST_EXPIRED not in ctx.enabled_features:
            raise PermissionError("Перевыставление EXPIRED не включено.")
        interval = int(interval_minutes)
        if not MIN_INTERVAL_MINUTES <= interval <= MAX_INTERVAL_MINUTES:
            raise AutomationInputError(f"Интервал должен быть {MIN_INTERVAL_MINUTES}–{MAX_INTERVAL_MINUTES} минут.")
        limit = max(1, min(int(limit), 20))
        settings = {"connection_id": ctx.scope.connection_id, "interval_minutes": interval, "limit": limit,
                    "next_run_at": iso(self.relist.repo.clock() + timedelta(minutes=interval))}
        task = await asyncio.to_thread(ctx.scope.create_task, "relist_expired", settings, True)
        await asyncio.to_thread(ctx.scope.log, "automation_create", "ok", f"task={task.id};type=relist_expired")
        return task

    async def set_enabled(self, ctx: UserContext, task_id: int, enabled: bool) -> bool:
        if Feature.AUTOMATION_REPEAT not in ctx.enabled_features:
            raise PermissionError("Повторная автоматизация не включена.")
        if enabled:
            task = await asyncio.to_thread(ctx.scope.get_task, task_id)
            if task is None:
                return False
            if task.task_type in {"listing_rule", "recreate_auto"}:
                raise AccessDenied("listing_policy", LISTING_POLICY_NOTICE)
        changed = await asyncio.to_thread(ctx.scope.set_task_enabled, task_id, enabled)
        if changed:
            await asyncio.to_thread(ctx.scope.log, "automation_toggle", "ok", f"task={task_id};enabled={enabled}")
        return changed

    async def delete(self, ctx: UserContext, task_id: int) -> bool:
        if Feature.AUTOMATION_REPEAT not in ctx.enabled_features:
            raise PermissionError("Повторная автоматизация не включена.")
        changed = await asyncio.to_thread(ctx.scope.delete_task, task_id)
        if changed:
            await asyncio.to_thread(ctx.scope.log, "automation_delete", "ok", f"task={task_id}")
        return changed

    async def list_tasks(self, ctx: UserContext):
        if Feature.AUTOMATION_REPEAT not in ctx.enabled_features:
            raise PermissionError("Повторная автоматизация не включена.")
        return await asyncio.to_thread(ctx.scope.list_tasks)

    async def run_due(self, ctx: UserContext, client) -> int:
        if Feature.AUTOMATION_REPEAT not in ctx.enabled_features or Feature.RELIST_EXPIRED not in ctx.enabled_features:
            return 0
        tasks = await asyncio.to_thread(ctx.scope.list_tasks)
        now = self.relist.repo.clock()
        completed = 0
        connection_id = ctx.scope.connection_id
        for task in tasks:
            if not task.enabled or task.task_type != "relist_expired":
                continue
            task_connection_id = task.settings.get("connection_id")
            if task_connection_id is None:
                if not await asyncio.to_thread(ctx.scope.bind_legacy_task_to_active_connection, task.id):
                    continue
                task_connection_id = connection_id
            try:
                if int(task_connection_id) != int(connection_id):
                    continue
            except (TypeError, ValueError):
                continue
            next_at = task.settings.get("next_run_at")
            if not isinstance(next_at, str):
                continue
            try:
                due = parse_iso(next_at) <= now
            except ValueError:
                continue
            if not due:
                continue
            # Сдвигаем расписание до вызова API: параллельный scheduler не начнёт ту же задачу.
            interval = max(MIN_INTERVAL_MINUTES, min(int(task.settings.get("interval_minutes", 60)), MAX_INTERVAL_MINUTES))
            new_settings = dict(task.settings)
            new_settings["connection_id"] = int(connection_id) if connection_id is not None else None
            new_settings.update({"next_run_at": iso(now + timedelta(minutes=interval)), "last_run_at": iso(now)})
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, new_settings)
            try:
                result = await self.relist.run(ctx, client, int(task.settings.get("limit", 5)))
                new_settings["last_result"] = {"verified": len(result.get("verified", [])),
                                                "failed": len(result.get("failed", [])),
                                                "stopped": str(result.get("stopped", ""))[:160]}
                stopped = str(result.get("stopped", ""))
                if result.get("failed"):
                    await self._report_failure(ctx, task.id, f"не удалось перевыставить {len(result['failed'])} шт.")
                elif stopped and "по вашей команде" not in stopped:
                    await self._report_failure(ctx, task.id, stopped[:160])
            except Exception as error:
                new_settings["last_result"] = {"error": type(error).__name__}
                await self._report_failure(ctx, task.id, f"ошибка выполнения ({type(error).__name__})")
            await asyncio.to_thread(ctx.scope.update_task_settings, task.id, new_settings)
            await asyncio.to_thread(ctx.scope.log, "automation_run", "ok", f"task={task.id}")
            completed += 1
        return completed
