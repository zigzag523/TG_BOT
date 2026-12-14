"""Safe, account-scoped event workflows with durable delayed owner notifications."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Awaitable, Callable

from core.permissions import Feature, UserContext
from database.repository import iso, parse_iso

TRIGGERS = {
    "deal_paid": {"PAID"},
    "deal_confirmed": {"CONFIRMED"},
    "deal_refund": {"ROLLED_BACK", "REFUNDED", "REFUND"},
    "deal_failed": {"FAILED", "CANCELLED", "CANCELED"},
}
MAX_WORKFLOW_STEPS = 5
MAX_DELAY_MINUTES = 10_080  # seven days


class EventWorkflowError(ValueError):
    """Invalid workflow configuration."""


def validate_workflow(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise EventWorkflowError("Некорректный сценарий.")
    allowed = {"trigger", "item_id", "buyer_id", "min_price", "max_price", "message", "actions"}
    if set(payload) - allowed:
        raise EventWorkflowError("В сценарии есть неизвестные параметры.")
    trigger = str(payload.get("trigger") or "").strip()
    if trigger not in TRIGGERS:
        raise EventWorkflowError("Выберите событие.")

    def clean_identifier(value: object, label: str) -> str:
        result = str(value or "").strip()
        if len(result) > 128 or any(ch.isspace() for ch in result):
            raise EventWorkflowError(f"Некорректный {label}.")
        return result

    item_id = clean_identifier(payload.get("item_id"), "ID карточки")
    buyer_id = clean_identifier(payload.get("buyer_id"), "ID покупателя")

    def price_value(value: object, label: str, *, optional: bool = False) -> int | None:
        if optional and value in (None, ""):
            return None
        if isinstance(value, bool):
            raise EventWorkflowError(f"{label} должна быть целым числом.")
        try:
            amount = int(value or 0)
        except (TypeError, ValueError):
            raise EventWorkflowError(f"{label} должна быть целым числом.") from None
        if amount < 0 or amount > 1_000_000_000:
            raise EventWorkflowError(f"{label}: допустимо от 0 до 1 000 000 000.")
        return amount

    minimum = price_value(payload.get("min_price", 0), "Минимальная сумма") or 0
    maximum = price_value(payload.get("max_price"), "Максимальная сумма", optional=True)
    if maximum is not None and maximum > 0 and maximum < minimum:
        raise EventWorkflowError("Максимальная сумма не может быть меньше минимальной.")

    raw_actions = payload.get("actions")
    if raw_actions is None:
        # Backward compatibility for Stage 95 event workflows.
        raw_actions = [{"type": "notify_owner", "delay_minutes": 0,
                        "message": payload.get("message") or "Событие {status}: {item} · {price} ₽ · сделка #{deal_id}"}]
    if not isinstance(raw_actions, list) or not 1 <= len(raw_actions) <= MAX_WORKFLOW_STEPS:
        raise EventWorkflowError(f"Добавьте от 1 до {MAX_WORKFLOW_STEPS} действий.")

    actions: list[dict] = []
    for raw in raw_actions:
        if not isinstance(raw, dict) or set(raw) - {"type", "delay_minutes", "message"}:
            raise EventWorkflowError("Некорректное действие в сценарии.")
        action_type = str(raw.get("type") or "notify_owner")
        if action_type != "notify_owner":
            raise EventWorkflowError("Пока доступны только безопасные уведомления владельцу.")
        delay = raw.get("delay_minutes", 0)
        if isinstance(delay, bool):
            raise EventWorkflowError("Задержка должна быть целым числом минут.")
        try:
            delay = int(delay or 0)
        except (TypeError, ValueError):
            raise EventWorkflowError("Задержка должна быть целым числом минут.") from None
        if not 0 <= delay <= MAX_DELAY_MINUTES:
            raise EventWorkflowError("Задержка должна быть от 0 до 10 080 минут.")
        message = str(raw.get("message") or "").strip()
        if not message:
            message = "Событие {status}: {item} · {price} ₽ · сделка #{deal_id}"
        if len(message) > 240:
            raise EventWorkflowError("Текст каждого уведомления — не более 240 символов.")
        actions.append({"type": action_type, "delay_minutes": delay, "message": message})

    return {
        "trigger": trigger, "item_id": item_id, "buyer_id": buyer_id,
        "min_price": minimum, "max_price": maximum, "actions": actions,
        "message": actions[0]["message"],
    }


class EventWorkflowRunner:
    """Run account-scoped workflows and persist delayed notification steps as tasks."""

    def __init__(self, notify: Callable[[int, str], Awaitable[None]] | None = None) -> None:
        self.notify = notify

    @staticmethod
    def _render_message(template: str, values: dict[str, str]) -> str:
        message = template
        for key, value in values.items():
            message = message.replace("{" + key + "}", value)
        return message[:800]

    async def _send_once(self, ctx: UserContext, key: str, message: str) -> bool:
        if self.notify is None:
            return False
        if await asyncio.to_thread(ctx.scope.has_event, "event_workflow_step_done", key):
            return False
        claimed = await asyncio.to_thread(
            ctx.scope.claim_event_with_ttl, "event_workflow_step_pending", key, 300
        )
        if not claimed:
            return False
        try:
            await self.notify(ctx.telegram_id, "🔔 Сценарий автоматизации\n" + message)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.release_event, "event_workflow_step_pending", key)
            raise
        except Exception:
            await asyncio.to_thread(ctx.scope.release_event, "event_workflow_step_pending", key)
            return False
        await asyncio.to_thread(ctx.scope.claim_event, "event_workflow_step_done", key)
        await asyncio.to_thread(ctx.scope.release_event, "event_workflow_step_pending", key)
        return True

    async def handle_deal(self, ctx: UserContext, deal: dict) -> int:
        if (self.notify is None or not isinstance(deal, dict) or deal.get("direction") != "OUT"
                or (not ctx.is_owner and Feature.AUTOMATION_REPEAT not in ctx.enabled_features)):
            return 0
        deal_id = str(deal.get("id") or "").strip()
        status = str(deal.get("status") or "").upper()
        if not deal_id:
            return 0
        item_id = str(deal.get("item_id") or "")
        buyer_id = str(deal.get("buyer_id") or "")
        try:
            amount = Decimal(str(deal.get("item_price") or deal.get("price") or 0))
            if not amount.is_finite() or amount < 0:
                amount = Decimal(0)
        except (InvalidOperation, TypeError, ValueError):
            amount = Decimal(0)
        tasks = await asyncio.to_thread(ctx.scope.list_tasks)
        handled = 0
        for task in tasks:
            if not task.enabled or task.task_type != "event_workflow":
                continue
            settings = task.settings if isinstance(task.settings, dict) else {}
            connection_id = settings.get("connection_id")
            if connection_id is not None and str(connection_id) != str(ctx.scope.connection_id):
                continue
            trigger = str(settings.get("trigger") or "")
            if status not in TRIGGERS.get(trigger, set()):
                continue
            if settings.get("item_id") and str(settings.get("item_id")) != item_id:
                continue
            if settings.get("buyer_id") and str(settings.get("buyer_id")) != buyer_id:
                continue
            try:
                minimum = Decimal(str(settings.get("min_price") or 0))
                maximum_raw = settings.get("max_price")
                maximum = Decimal(str(maximum_raw)) if maximum_raw not in (None, "", 0, "0") else None
            except (InvalidOperation, TypeError, ValueError):
                continue
            if amount < minimum or (maximum is not None and amount > maximum):
                continue
            event_key = f"{int(task.id)}:{deal_id}:{status}"
            actions = settings.get("actions")
            if not isinstance(actions, list):
                actions = [{"type": "notify_owner", "delay_minutes": 0,
                            "message": settings.get("message") or "Событие {status}: {item} · {price} ₽ · сделка #{deal_id}"}]
            values = {
                "status": status, "item": str(deal.get("item_name") or "Товар")[:100],
                "price": f"{amount:g}", "deal_id": deal_id[:64], "buyer_id": buyer_id[:64],
            }
            cumulative_delay = 0
            for index, action in enumerate(actions[:MAX_WORKFLOW_STEPS]):
                if not isinstance(action, dict) or action.get("type", "notify_owner") != "notify_owner":
                    continue
                step_key = f"{event_key}:{index}"
                if await asyncio.to_thread(ctx.scope.has_event, "event_workflow_step_done", step_key):
                    continue
                message = self._render_message(str(action.get("message") or "Событие {status}"), values)
                try:
                    delay_minutes = max(0, min(int(action.get("delay_minutes") or 0), MAX_DELAY_MINUTES))
                except (TypeError, ValueError):
                    delay_minutes = 0
                cumulative_delay += delay_minutes
                if cumulative_delay == 0:
                    if await self._send_once(ctx, step_key, message):
                        handled += 1
                    continue
                # Protect the narrow crash window between creating the queued task and
                # writing the completion marker by checking for an existing queue row.
                latest_tasks = await asyncio.to_thread(ctx.scope.list_tasks)
                if any(t.task_type == "workflow_action" and
                       str((t.settings or {}).get("step_key") or "") == step_key for t in latest_tasks):
                    await asyncio.to_thread(ctx.scope.claim_event, "event_workflow_step_done", step_key)
                    continue
                claimed = await asyncio.to_thread(
                    ctx.scope.claim_event_with_ttl, "event_workflow_step_schedule_pending", step_key, 300
                )
                if not claimed:
                    continue
                run_at = iso(parse_iso(ctx.scope.now_iso()) + timedelta(minutes=cumulative_delay))
                try:
                    await asyncio.to_thread(ctx.scope.create_task, "workflow_action", {
                        "connection_id": ctx.scope.connection_id, "workflow_id": int(task.id),
                        "step_key": step_key, "run_at": run_at, "message": message,
                        "trigger": trigger, "deal_id": deal_id[:64],
                    }, True)
                    await asyncio.to_thread(ctx.scope.claim_event, "event_workflow_step_done", step_key)
                    handled += 1
                finally:
                    await asyncio.to_thread(ctx.scope.release_event, "event_workflow_step_schedule_pending", step_key)
            await asyncio.to_thread(ctx.scope.log, "event_workflow_run", "ok",
                                    f"task={int(task.id)};trigger={trigger};deal={deal_id[:64]};steps={len(actions[:MAX_WORKFLOW_STEPS])};connection={ctx.scope.connection_id}")
        return handled

    async def run_due_actions(self, ctx: UserContext) -> int:
        """Deliver due delayed steps, scoped to the connection and recoverable after restart."""
        if self.notify is None or (not ctx.is_owner and Feature.AUTOMATION_REPEAT not in ctx.enabled_features):
            return 0
        now = parse_iso(ctx.scope.now_iso())
        tasks = await asyncio.to_thread(ctx.scope.list_tasks)
        completed = 0
        for task in tasks:
            if task.task_type != "workflow_action" or not task.enabled:
                continue
            settings = task.settings if isinstance(task.settings, dict) else {}
            if str(settings.get("connection_id")) != str(ctx.scope.connection_id):
                continue
            workflow_id = settings.get("workflow_id")
            try:
                workflow = await asyncio.to_thread(ctx.scope.get_task, int(workflow_id))
            except (TypeError, ValueError):
                workflow = None
            parent_connection = (workflow.settings or {}).get("connection_id") if workflow is not None else None
            if (workflow is None or not workflow.enabled or workflow.task_type != "event_workflow"
                    or str(parent_connection) != str(ctx.scope.connection_id)):
                await asyncio.to_thread(ctx.scope.delete_task, int(task.id))
                continue
            try:
                due = parse_iso(str(settings.get("run_at") or "")) <= now
            except (TypeError, ValueError):
                continue
            if not due:
                continue
            key = str(settings.get("step_key") or f"delayed:{task.id}")
            if await asyncio.to_thread(ctx.scope.has_event, "workflow_action_done", key):
                await asyncio.to_thread(ctx.scope.delete_task, int(task.id))
                continue
            claimed = await asyncio.to_thread(ctx.scope.claim_event_with_ttl, "workflow_action_pending", key, 300)
            if not claimed:
                continue
            try:
                await self.notify(ctx.telegram_id, "⏱ Отложенный шаг автоматизации\n" + str(settings.get("message") or "Событие обработано.")[:800])
            except asyncio.CancelledError:
                await asyncio.to_thread(ctx.scope.release_event, "workflow_action_pending", key)
                raise
            except Exception:
                await asyncio.to_thread(ctx.scope.release_event, "workflow_action_pending", key)
                continue
            await asyncio.to_thread(ctx.scope.claim_event, "workflow_action_done", key)
            await asyncio.to_thread(ctx.scope.release_event, "workflow_action_pending", key)
            await asyncio.to_thread(ctx.scope.delete_task, int(task.id))
            await asyncio.to_thread(ctx.scope.log, "event_workflow_action", "ok",
                                    f"task={int(task.id)};workflow={int(settings.get('workflow_id') or 0)};connection={ctx.scope.connection_id}")
            completed += 1
        return completed
