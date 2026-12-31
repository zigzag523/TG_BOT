"""Уведомления, автоматизации, дайджест и обратная связь владельцу (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Решения о доступе принимает `PermissionService.authorize()`; уведомления не содержат
секретов, а режимы (`со звуком`/`без звука`/`выключено`) хранятся в настройках пользователя.
"""
from __future__ import annotations

import asyncio
import logging
import re

from bot.dialog_state import DIALOG_TTL, DialogState as _Dialog
from bot.replies import GENERIC_ERROR, Reply
from core.connections import ConnectionNotFound
from core.permissions import AccessDenied, Feature
from core.notification_targets import NotificationTarget, credential_binding, notification_url, valid_ref
from database.repository import account_label
from modules.automation import AutomationInputError, describe_task
from modules.event_workflows import validate_workflow
from modules.workflow_preview import preview_workflow
from sales_stats import DEFAULT_STATS_TZ_NAME

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


class NotificationOpsMixin:
    """Уведомления, автоматизации и обратная связь."""

    NOTIFY_KINDS = {"sales": ("notify_sales", "notify_sales_silent", Feature.NEW_SALES, "💰 Новые продажи"),
                    "messages": ("notify_messages", "notify_messages_silent", Feature.NEW_MESSAGES, "✉️ Сообщения"),
                    "competitors": ("notify_competitors", "notify_competitors_silent", Feature.COMPETITOR_PRICES, "📉 Цены конкурентов")}

    NOTIFY_LABELS = {"sound": "🔔 со звуком", "silent": "🤫 без звука", "off": "⚪ выключено"}

    NOTIFY_NEXT = {"sound": "silent", "silent": "off", "off": "sound"}

    async def smoke_notice_target(self, telegram_id: int) -> tuple[str, str] | None:
        """The test-only manager explicitly exposes this capability."""
        allowed = getattr(self.connections, "smoke_notice_allowed", None)
        if not callable(allowed) or allowed(telegram_id) is not True:
            return None
        ctx = await asyncio.to_thread(self.perms.authorize_basic, telegram_id)
        ref = await self.issue_notification_deal_ref(ctx, "smoke-local-0-1")
        return (self.mini_app_url, ref) if ref else None

    def _notification_deal_context(self, telegram_id: int, connection_id: int):
        ctx = self.perms.authorize(telegram_id, Feature.NEW_SALES, audit=False)
        if ctx.team_role is not None or ctx.telegram_id != telegram_id:
            raise PermissionError()
        ctx = ctx.for_connection(connection_id)
        shop = ctx.scope.get_connection(connection_id)
        if (ctx.scope.user_id != ctx.user_id or ctx.scope.connection_id != connection_id
                or not shop or shop.user_id != ctx.user_id or shop.id != connection_id
                or shop.status != "active" or not shop.playerok_account_id
                or shop.playerok_account_id != shop.playerok_account_id.strip()
                or not shop.credentials_ref or not shop.credentials_ref.strip()):
            raise PermissionError()
        return ctx, shop

    async def issue_notification_deal_ref(self, origin, deal_id: str) -> str | None:
        """Only for an existing owner notification; never create a new message."""
        if (not self.config.mini_app_notification_links or origin.scope.connection_id is None
                or origin.team_role is not None or not isinstance(deal_id, str)
                or not deal_id or deal_id != deal_id.strip() or len(deal_id) > 128):
            return None
        if notification_url(self.mini_app_url, "A" * 24) is None:
            return None

        def issue():
            try:
                ctx, shop = self._notification_deal_context(origin.telegram_id, origin.scope.connection_id)
                if ctx.user_id != origin.user_id:
                    return None
                if ctx.scope.get_deal_by_playerok_id(deal_id) is None:
                    return None
                latest, current = self._notification_deal_context(origin.telegram_id, shop.id)
                if latest.user_id != ctx.user_id or current != shop:
                    return None
                target = NotificationTarget(ctx.user_id, ctx.telegram_id, shop.id, shop.playerok_account_id,
                                            credential_binding(shop.credentials_ref), deal_id)
                return self.notification_targets.issue(target)
            except (AccessDenied, PermissionError):
                return None
        return await asyncio.to_thread(issue)

    async def miniapp_notification_target(self, telegram_id: int, ref: str) -> dict:
        """Read-only exact-store local view; never changes the selected account."""
        unavailable = {"available": False}
        if not self.config.mini_app_notification_links or not valid_ref(ref):
            return unavailable

        def read():
            target = self.notification_targets.get(ref, telegram_id)
            if target is None:
                return unavailable
            try:
                ctx, shop = self._notification_deal_context(telegram_id, target.connection_id)
                if (ctx.user_id != target.user_id or shop.playerok_account_id != target.account_id
                        or credential_binding(shop.credentials_ref) != target.binding):
                    return unavailable
                deal = ctx.scope.get_deal_by_playerok_id(target.deal_id)
                if deal is None or deal.user_id != ctx.user_id or deal.playerok_deal_id != target.deal_id:
                    return unavailable
                store_label = ctx.scope.account_tag() or account_label(shop, 1)
                latest, current = self._notification_deal_context(telegram_id, target.connection_id)
                if (latest.user_id != ctx.user_id or current != shop
                        or self.notification_targets.get(ref, telegram_id) != target):
                    return unavailable
                return {"available": True, "kind": "deal", "connection_id": shop.id,
                        "store_label": store_label,
                        "deal_id": deal.playerok_deal_id, "item_name": deal.item_name[:180],
                        "status": deal.status}
            except (AccessDenied, PermissionError):
                return unavailable
        return await asyncio.to_thread(read)

    async def miniapp_automations(self, telegram_id: int) -> dict:
        ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
        if self.automation is None:
            return {"items": [], "available": False}
        tasks = await self.automation.list_tasks(ctx)
        items = []
        for task in tasks:
            requirements = self._miniapp_task_requirements(str(task.task_type))
            if requirements is None:
                continue
            connection_id = task.settings.get("connection_id")
            if connection_id is not None and (ctx.scope.connection_id is None
                    or str(connection_id) != str(ctx.scope.connection_id)):
                continue
            try:
                for feature in requirements:
                    self.perms.authorize(telegram_id, feature)
            except AccessDenied:
                continue
            settings = task.settings
            item = {
                "id": int(task.id), "type": str(task.task_type), "enabled": bool(task.enabled),
                "interval_minutes": settings.get("interval_minutes"),
                "limit": settings.get("limit") or settings.get("per_run"),
                "per_day": settings.get("per_day"), "next_run_at": settings.get("next_run_at"),
                "quarantine_until": settings.get("quarantine_until"),
            }
            if str(task.task_type) == "auto_discount":
                item.update({
                    "item_id": str(settings.get("item_id", ""))[:128],
                    "percent": int(settings.get("percent", 0) or 0),
                    "interval_hours": int(settings.get("interval_hours", 0) or 0),
                    "min_price": int(settings.get("min_price", 0) or 0),
                    "min_profit": settings.get("min_profit"),
                    "last_result": str(settings.get("last_result", ""))[:80],
                })
            elif str(task.task_type) == "event_workflow":
                item.update({
                    "trigger": str(settings.get("trigger", ""))[:32],
                    "item_id": str(settings.get("item_id", ""))[:128],
                    "min_price": int(settings.get("min_price", 0) or 0),
                    "message": str(settings.get("message", ""))[:240],
                    "buyer_id": str(settings.get("buyer_id", ""))[:128],
                    "max_price": settings.get("max_price"),
                    "actions": [
                        {"type": str(action.get("type") or "notify_owner"),
                         "delay_minutes": int(action.get("delay_minutes") or 0),
                         "message": str(action.get("message") or "")[:240]}
                        for action in (settings.get("actions") or [])[:5] if isinstance(action, dict)
                    ],
                    "pending_steps": sum(1 for candidate in tasks if candidate.task_type == "workflow_action"
                                          and int((candidate.settings or {}).get("workflow_id") or 0) == int(task.id)),
                })
            items.append(item)
        return {"items": items, "available": True}
    async def miniapp_automation_history(self, telegram_id: int) -> dict:
        ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
        rows = await asyncio.to_thread(ctx.scope.list_logs, 100)
        connection_marker = f"connection={ctx.scope.connection_id}"
        events = [
            {"operation": row.get("operation", ""), "result": row.get("result", ""),
             "created_at": row.get("created_at", "")}
            for row in rows
            if str(row.get("operation", "")).startswith("event_workflow")
            and (connection_marker in str(row.get("details", "")) or "connection=" not in str(row.get("details", "")))
        ][:20]
        return {"items": events}
    async def miniapp_workflow_preview(self, telegram_id: int, connection_id: int,
                                       settings: dict, sample: dict) -> dict:
        """Synthetic draft preview only. No saved tasks, event history or API client."""
        def binding():
            ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT, audit=False)
            if (type(connection_id) is not int or connection_id <= 0
                    or ctx.scope.user_id != ctx.user_id or ctx.scope.connection_id != connection_id):
                raise ValueError("stale_preview")
            shop = ctx.scope.get_connection(connection_id)
            account = shop.playerok_account_id if shop else None
            if (shop is None or shop.status != "active" or not account or account.strip() != account):
                raise ValueError("stale_preview")
            return ctx.user_id, ctx.telegram_id, ctx.team_role, ctx.plan, ctx.is_owner, account

        def evaluate():
            before = binding()
            result = preview_workflow(settings, sample)
            if binding() != before:
                raise ValueError("stale_preview")
            return {"connection_id": connection_id, **result}

        return await asyncio.to_thread(evaluate)

    async def miniapp_create_automation(self, telegram_id: int, task_type: str, settings: dict) -> dict:
        if not isinstance(settings, dict):
            raise ValueError("invalid_settings")
        if task_type == "relist_expired":
            ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            self.perms.authorize(telegram_id, Feature.RELIST_EXPIRED)
            if self.automation is None:
                raise ValueError("automation_unavailable")
            task = await self.automation.create_relist_task(
                ctx, int(settings.get("interval_minutes", 60)), int(settings.get("limit", 5)))
        elif task_type == "recreate_auto":
            ctx = self.perms.authorize(telegram_id, Feature.RECREATE_ITEMS)
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            task = await self.recreate_schedule.create(
                ctx, settings.get("interval_minutes", 360), settings.get("per_run", 1),
                settings.get("per_day", 3), settings.get("quarantine_hours", 24))
        elif task_type == "auto_discount":
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            ctx, _connection_id, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
            task = await self.pricing.add_discount(
                ctx, client, settings.get("item_id"), settings.get("percent"),
                settings.get("interval_hours"), settings.get("min_price"),
                min_profit=settings.get("min_profit"),
            )
        elif task_type == "event_workflow":
            ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            clean = validate_workflow(settings)
            if clean["item_id"]:
                known = await asyncio.to_thread(ctx.scope.items_cache_known)
                if clean["item_id"] not in known:
                    raise ValueError("Сначала обновите каталог: можно привязать сценарий только к своей карточке.")
            if ctx.scope.connection_id is None:
                raise ConnectionNotFound("Выберите активный аккаунт Playerok.")
            saved_settings = {**clean, "connection_id": int(ctx.scope.connection_id),
                              "action": "notify_owner"}
            task = await asyncio.to_thread(ctx.scope.create_task, "event_workflow", saved_settings, True)
            await asyncio.to_thread(ctx.scope.log, "event_workflow_create", "ok",
                                    f"task={task.id};trigger={clean['trigger']};connection={ctx.scope.connection_id}")
        else:
            raise ValueError("unsupported_automation_type")
        message = (
            "Сценарий события создан. Действия выполняются по порядку; отложенные шаги сохраняются и восстанавливаются после перезапуска."
            if task_type == "event_workflow" else
            "Правило автоматического изменения цены создано. Скидка будет рассчитываться с защитой минимальной цены и применяться через проверяемую очередь."
            if task_type == "auto_discount" else "Расписание создано."
        )
        return {"id": int(task.id), "type": str(task.task_type), "enabled": bool(task.enabled), "message": message}
    async def miniapp_change_automation(self, telegram_id: int, task_id: int, *, enabled: bool | None = None,
                                        delete: bool = False) -> dict:
        if isinstance(task_id, bool) or int(task_id) <= 0:
            raise ValueError("invalid_task_id")
        ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
        task = await asyncio.to_thread(ctx.scope.get_task, int(task_id))
        if task is None:
            return {"changed": False, "message": "Задача не найдена."}
        requirements = self._miniapp_task_requirements(str(task.task_type))
        if requirements is None:
            raise ValueError("unsupported_automation_type")
        connection_id = task.settings.get("connection_id")
        if connection_id is not None and (ctx.scope.connection_id is None
                or str(connection_id) != str(ctx.scope.connection_id)):
            raise ValueError("task_connection_mismatch")
        for feature in requirements:
            self.perms.authorize(telegram_id, feature)
        if delete:
            changed = await self.automation.delete(ctx, int(task_id))
            message = "Задача удалена." if changed else "Задача не найдена."
        else:
            if enabled is None:
                raise ValueError("enabled_required")
            changed = await self.automation.set_enabled(ctx, int(task_id), bool(enabled))
            message = "Задача обновлена." if changed else "Задача не найдена."
        return {"changed": bool(changed), "message": message}
    async def miniapp_notification_settings(self, telegram_id: int) -> dict:
        """Настройки уведомлений текущего пользователя и активного аккаунта."""
        ctx = await asyncio.to_thread(self._ctx, telegram_id)
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        mode_specs = {
            "sales": (Feature.NEW_SALES, "notify_sales", "notify_sales_silent"),
            "refunds": (Feature.NEW_SALES, "notify_refunds", "notify_refunds_silent"),
            "messages": (Feature.NEW_MESSAGES, "notify_messages", "notify_messages_silent"),
            "competitors": (Feature.COMPETITOR_PRICES, "notify_competitors", "notify_competitors_silent"),
        }
        modes: dict[str, str] = {}
        for name, (feature, enabled_key, silent_key) in mode_specs.items():
            try:
                await asyncio.to_thread(self.perms.authorize, telegram_id, feature, audit=False)
            except AccessDenied:
                continue
            enabled = settings.get(enabled_key, True) is not False
            modes[name] = "off" if not enabled else "silent" if settings.get(silent_key) is True else "sound"

        radar_available = False
        try:
            await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.OPERATIONS_HEALTH, audit=False)
            radar_available = True
        except AccessDenied:
            pass

        digest_features = (
            Feature.SALES_STATS, Feature.RELIST_EXPIRED, Feature.AUTOMATION_REPEAT,
            Feature.EDIT_ITEMS, Feature.RECREATE_ITEMS, Feature.AUTO_DELIVERY,
            Feature.OPERATIONS_HEALTH,
        )
        digest_available = False
        for feature in digest_features:
            try:
                await asyncio.to_thread(self.perms.authorize, telegram_id, feature, audit=False)
                digest_available = True
                break
            except AccessDenied:
                continue

        hour = settings.get("digest_hour", 9)
        minute = settings.get("digest_minute", 0)
        if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
            hour = 9
        if isinstance(minute, bool) or not isinstance(minute, int) or not 0 <= minute <= 59:
            minute = 0
        deadlines_available = False
        try:
            await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.NEW_SALES, audit=False)
            deadlines_available = True
        except AccessDenied:
            pass
        return {
            "modes": modes,
            "deadlines_available": deadlines_available,
            "deadlines_enabled": settings.get("notify_deadlines", True) is not False,
            "radar_available": radar_available,
            "radar_enabled": settings.get("notify_radar", True) is not False,
            "digest_available": digest_available,
            "digest_enabled": settings.get("digest_enabled") is True,
            "digest_hour": hour,
            "digest_minute": minute,
            "timezone": str(settings.get("stats_timezone") or DEFAULT_STATS_TZ_NAME)[:64],
            "active_connection_id": ctx.scope.connection_id,
        }
    async def miniapp_update_notification_settings(self, telegram_id: int, payload: dict) -> dict:
        """Строго валидирует и сохраняет только настройки уведомлений самого пользователя."""
        if not isinstance(payload, dict) or not payload or len(payload) > 12:
            raise ValueError("invalid_notification_settings")
        allowed = {"sales", "refunds", "messages", "competitors", "radar", "deadlines", "digest_enabled",
                   "digest_hour", "digest_minute", "timezone"}
        if not set(payload).issubset(allowed):
            raise ValueError("invalid_notification_settings")
        ctx = await asyncio.to_thread(self._team_operator_ctx, telegram_id)
        patch: dict = {}
        mode_specs = {
            "sales": (Feature.NEW_SALES, "notify_sales", "notify_sales_silent"),
            "refunds": (Feature.NEW_SALES, "notify_refunds", "notify_refunds_silent"),
            "messages": (Feature.NEW_MESSAGES, "notify_messages", "notify_messages_silent"),
            "competitors": (Feature.COMPETITOR_PRICES, "notify_competitors", "notify_competitors_silent"),
        }
        for name, (feature, enabled_key, silent_key) in mode_specs.items():
            if name not in payload:
                continue
            mode = payload[name]
            if mode not in {"sound", "silent", "off"}:
                raise ValueError("invalid_notification_mode")
            await asyncio.to_thread(self.perms.authorize, telegram_id, feature)
            patch[enabled_key] = mode != "off"
            patch[silent_key] = mode == "silent"

        if "radar" in payload:
            if not isinstance(payload["radar"], bool):
                raise ValueError("invalid_radar_setting")
            await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.OPERATIONS_HEALTH)
            patch["notify_radar"] = payload["radar"]

        if "deadlines" in payload:
            if not isinstance(payload["deadlines"], bool):
                raise ValueError("invalid_deadline_setting")
            await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.NEW_SALES)
            patch["notify_deadlines"] = payload["deadlines"]

        digest_keys = {"digest_enabled", "digest_hour", "digest_minute"}
        if digest_keys.intersection(payload):
            digest_features = (
                Feature.SALES_STATS, Feature.RELIST_EXPIRED, Feature.AUTOMATION_REPEAT,
                Feature.EDIT_ITEMS, Feature.RECREATE_ITEMS, Feature.AUTO_DELIVERY,
                Feature.OPERATIONS_HEALTH,
            )
            authorized = False
            for feature in digest_features:
                try:
                    await asyncio.to_thread(self.perms.authorize, telegram_id, feature, audit=False)
                    authorized = True
                    break
                except AccessDenied:
                    continue
            if not authorized:
                raise AccessDenied("digest_unavailable", "Дайджест недоступен на текущем тарифе.")
            if "digest_enabled" in payload:
                if not isinstance(payload["digest_enabled"], bool):
                    raise ValueError("invalid_digest_setting")
                patch["digest_enabled"] = payload["digest_enabled"]
            for key, minimum, maximum in (("digest_hour", 0, 23), ("digest_minute", 0, 59)):
                if key in payload:
                    value = payload[key]
                    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                        raise ValueError("invalid_digest_schedule")
                    patch[key] = value

        if "timezone" in payload:
            value = payload["timezone"]
            if not isinstance(value, str) or value not in self.TZ_CHOICES:
                raise ValueError("invalid_timezone")
            await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.SALES_STATS)
            patch["stats_timezone"] = value

        if not patch:
            raise ValueError("empty_notification_settings")
        await asyncio.to_thread(ctx.scope.update_settings, patch)
        await asyncio.to_thread(ctx.scope.log, "miniapp_notification_settings", "ok", ",".join(sorted(patch)))
        return await self.miniapp_notification_settings(telegram_id)
    async def miniapp_send_test_notification(self, telegram_id: int) -> dict:
        """Отправляет тест только в чат владельца авторизованной Mini App-сессии."""
        ctx = await asyncio.to_thread(self._ctx, telegram_id)
        if self.notify_user is None:
            return {"sent": False, "message": "Отправка уведомлений не настроена."}
        await self.notify_user(ctx.telegram_id, "✅ Playerok Assistant: тестовое уведомление доставлено.")
        await asyncio.to_thread(ctx.scope.log, "miniapp_test_notification", "ok")
        return {"sent": True, "message": "Тестовое уведомление отправлено в этот Telegram-чат."}
    def set_notify(self, telegram_id: int, kind: str, state: str) -> Reply:
        """/notify sales|messages on|off — только для себя; доступ проверяется по тарифу."""
        keys = {"sales": ("notify_sales", Feature.NEW_SALES, "о новых продажах"),
                "messages": ("notify_messages", Feature.NEW_MESSAGES, "о новых сообщениях")}
        if kind not in keys or state not in ("on", "off"):
            return Reply("Формат: /notify sales on|off  или  /notify messages on|off")
        key, feature, label = keys[kind]
        try:
            self._ctx(telegram_id)
            ctx = self.perms.authorize(telegram_id, feature)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        ctx.scope.update_settings({key: state == "on"})
        return Reply(f"Уведомления {label}: {'включены' if state == 'on' else 'выключены'}.")
    @staticmethod
    def _notify_mode(settings: dict, kind: str) -> str:
        on_key, silent_key = NotificationOpsMixin.NOTIFY_KINDS[kind][:2]
        if settings.get(on_key, True) is False:
            return "off"
        return "silent" if settings.get(silent_key) is True else "sound"
    def notify_screen(self, telegram_id: int, kind: str = "") -> Reply:
        """Режим по каждому событию: со звуком → без звука → выключено. Решение о доступе — authorize()."""
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if kind:
            spec = self.NOTIFY_KINDS.get(kind)
            if spec is None:
                return Reply(GENERIC_ERROR)
            try:
                ctx = self.perms.authorize(telegram_id, spec[2])
            except AccessDenied as error:
                return Reply(f"🚫 {error}")
            new = self.NOTIFY_NEXT[self._notify_mode(ctx.scope.get_settings(), kind)]
            ctx.scope.update_settings({spec[0]: new != "off", spec[1]: new == "silent"})
            self.repo.log(ctx.user_id, "notify_mode", "ok", f"{kind}={new}")
        settings = ctx.scope.get_settings()
        lines, menu = ["🔔 Уведомления", "Нажмите событие, чтобы сменить режим.", ""], []
        for key, (_on, _silent, feature, title) in self.NOTIFY_KINDS.items():
            if not self.perms.allows(ctx, feature):
                continue
            state = self.NOTIFY_LABELS[self._notify_mode(settings, key)]
            lines.append(f"{title}: {state}")
            menu.append((f"{title} · {state}", f"m:settings:nt:{key}"))
        if not menu:
            lines.append("В вашем тарифе уведомлений нет.")
        return Reply("\n".join(lines), tuple(menu))
    async def automation_add(self, telegram_id: int, interval: str, limit: str = "5") -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            self.perms.authorize(telegram_id, Feature.RELIST_EXPIRED)
            if self.automation is None:
                return Reply("Планировщик автоматизаций недоступен.")
            task = await self.automation.create_relist_task(ctx, int(interval), int(limit))
            return Reply(f"✅ Задача #{task.id} создана: автоподнятие истёкших карточек каждые {task.settings['interval_minutes']} мин.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (ValueError, TypeError, AutomationInputError) as error:
            return Reply(f"⚠️ {error}" if isinstance(error, AutomationInputError) else "Формат: /automation_add MINUTES [LIMIT]")
        except Exception as error:
            log.error("automation_add: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
    async def automation_list(self, telegram_id: int, note: str = "") -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            tasks = await self.automation.list_tasks(ctx)
            intro = ("🤖 Автоматизации — действия, которые бот выполняет сам по расписанию.\n"
                     "• ♻️ Автоподнятие истёкших — возвращает в продажу карточки с истёкшим сроком публикации.\n"
                     "• 🔄 Пересоздание — заменяет одобренные карточки, которым осталось не больше заданного срока.\n")
            can_create_relist = self.perms.allows(ctx, Feature.RELIST_EXPIRED)
            menu: list[tuple[str, str]] = []
            if can_create_relist:
                menu.append(("➕ Создать автоподнятие истёкших", "m:auto:dlg:autotask"))
            if not tasks:
                empty_note = "Задач пока нет. Для автоподнятия нужен доступ к разделу «Истёкшие»." if not can_create_relist else "Задач пока нет."
                return Reply((note + "\n\n" if note else "") + intro + "\n" + empty_note, tuple(menu))
            connections = ctx.scope.list_connections(include_disabled=True)
            positions = {row.id: index for index, row in enumerate(connections, 1)}
            descriptions = []
            for task in tasks:
                description = describe_task(task)
                connection_id = task.settings.get("connection_id")
                account = next((row for row in connections if row.id == connection_id), None)
                if account is not None and len(connections) > 1:
                    label = account_label(account, positions[account.id])
                    status = " · отключён" if account.status == "disabled" else ""
                    description += f"\n🏪 {label}{status}"
                descriptions.append(description)
                task_id = str(task.id)
                if len(task_id) <= 10:
                    menu.append((("⏸ Выключить" if task.enabled else "▶️ Включить") + f" #{task_id}",
                                 f"m:auto:task_{'off' if task.enabled else 'on'}:{task_id}"))
                    menu.append((f"🗑 Удалить задачу #{task_id}", f"m:auto:task_del:{task_id}"))
            return Reply((note + "\n\n" if note else "") + intro + "\n" + "\n\n".join(descriptions), tuple(menu))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
    async def automation_toggle(self, telegram_id: int, task_id: str, enabled: bool) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            changed = await self.automation.set_enabled(ctx, int(task_id), enabled)
            return Reply("✅ Задача обновлена." if changed else "Задача не найдена.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (ValueError, TypeError):
            return Reply("Формат: /automation_on|off ID")
    async def automation_delete(self, telegram_id: int, task_id: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            deleted = await self.automation.delete(ctx, int(task_id))
            return Reply("✅ Задача удалена." if deleted else "Задача не найдена.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (ValueError, TypeError):
            return Reply("Формат: /automation_del ID")
    async def digest_set(self, telegram_id: int, arg: str = "") -> Reply:
        """/digest [on [HH:MM]|off|now]. Время — локальное из /timezone."""
        try:
            ctx = await asyncio.to_thread(self._team_operator_ctx, telegram_id)
            await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.SALES_STATS)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        parts = (arg or "").lower().split()
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        enabled, hour, minute = self.digest.config(settings)
        scheduled = f"{hour:02d}:{minute:02d}"
        buttons = (
            ("🔕 Выключить" if enabled else "🔔 Включить", "m:settings:digest_set:" + ("off" if enabled else f"on{hour:02d}-{minute:02d}")),
            ("🕗 08:00", "m:settings:digest_set:on08-00"),
            ("🕘 09:00", "m:settings:digest_set:on09-00"),
            ("🕥 10:30", "m:settings:digest_set:on10-30"),
            ("🕛 12:00", "m:settings:digest_set:on12-00"),
            ("📨 Показать сейчас", "m:settings:digest_set:now"),
        )
        if not parts:
            state = f"включён, ежедневно в {scheduled}" if enabled else f"выключен (последнее время: {scheduled})"
            return Reply(f"☀️ Дайджест: {state} по часовому поясу {settings.get('stats_timezone', DEFAULT_STATS_TZ_NAME)}.\n"
                         "Своё время: /digest on 09:45 (часы и минуты). Изменить часовой пояс: /timezone Asia/Bishkek.", buttons)
        cmd = parts[0]
        if cmd == "now":
            try:
                client = None
                try:
                    _ctx, _cid, client = await self._api(telegram_id, Feature.ITEMS_LIST)
                except Exception:   # noqa: BLE001 — без подключения раздел EXPIRED будет «н/д»
                    client = None
                return Reply(await self.digest.build(ctx, client), buttons)
            except Exception as error:   # noqa: BLE001
                log.error("digest_now: %s", type(error).__name__)
                return Reply(GENERIC_ERROR)
        if cmd == "off":
            await asyncio.to_thread(ctx.scope.update_settings, {"digest_enabled": False})
            return Reply("🔕 Дайджест выключен.", buttons)
        if cmd.startswith("on"):
            raw = cmd[2:] or (parts[1] if len(parts) > 1 else scheduled)
            raw = raw.replace("-", ":")
            match = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?", raw)
            if not match:
                return Reply("⚠️ Формат времени: /digest on ЧЧ:ММ (например /digest on 09:45). Часы 0–23, минуты 00–59.", buttons)
            target_hour = int(match.group(1))
            target_minute = int(match.group(2) or 0)
            if not 0 <= target_hour <= 23 or not 0 <= target_minute <= 59:
                return Reply("⚠️ Время должно быть от 00:00 до 23:59. Пример: /digest on 09:45.", buttons)
            await asyncio.to_thread(ctx.scope.update_settings, {
                "digest_enabled": True, "digest_hour": target_hour, "digest_minute": target_minute,
            })
            return Reply(f"✅ Дайджест включён: ежедневно в {target_hour:02d}:{target_minute:02d} по вашему часовому поясу.", buttons)
        return Reply("Формат: /digest on ЧЧ:ММ | /digest off | /digest now", buttons)
    def feedback_start(self, telegram_id: int, kind: str = "other") -> Reply:
        """Начинает доступный всем активным пользователям диалог обратной связи."""
        kind = str(kind or "other").strip().lower()
        labels = {"complaint": "жалобу", "suggestion": "предложение", "other": "сообщение"}
        if kind not in labels:
            return Reply("Тип обращения не распознан. Откройте раздел обратной связи заново.")
        try:
            self.perms.authorize_basic(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if self.awaiting_input(telegram_id):
            return Reply("Сначала завершите подключение Playerok или отправьте /cancel.")
        tid = int(telegram_id)
        self._dialog[tid] = _Dialog("feedback", "text", self.repo.clock() + DIALOG_TTL, {"kind": kind})
        return self._dialog_reply(
            f"💬 Напишите {labels[kind]} одним сообщением (до 2000 символов).\n"
            "Не отправляйте пароли, коды подтверждения и данные доступа. Распознаваемые секреты будут замаскированы; сообщение с ними удалится из чата."
        )
    def owner_feedback_list(self, telegram_id: int) -> Reply:
        """Последние обращения; выборка доступна только владельцу сервиса."""
        try:
            self.perms.require_owner(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        rows = self.repo.list_feedback(10)
        if not rows:
            return Reply("💬 Обращений пока нет.")
        self.repo.mark_feedback_read([row["id"] for row in rows])
        labels = {"complaint": "🚩 Жалоба", "suggestion": "💡 Предложение", "other": "✍️ Другое"}
        lines = ["💬 ПОСЛЕДНИЕ ОБРАЩЕНИЯ"]
        for row in rows:
            text = " ".join(str(row["message"]).split())[:450]
            lines.append(
                f"\n#{row['id']} · {labels.get(row['kind'], '✍️ Сообщение')} · "
                f"TG {row['telegram_id']} · {row['created_at'][:16].replace('T', ' ')}\n{text}"
            )
        return Reply("\n".join(lines)[:3900])
