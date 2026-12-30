"""Точка входа. Запуск: python main.py (переменные окружения — в .env, см. .env.example)."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import os
import sys

from pathlib import Path

# Всегда добавляем каталог проекта в sys.path. Это важно при запуске из
# Android/Pydroid, ярлыков и оболочек, меняющих текущую рабочую директорию.
PROJECT_ROOT = Path(__file__).resolve().parent
project_root_text = str(PROJECT_ROOT)
if project_root_text not in sys.path:
    sys.path.insert(0, project_root_text)
# Относительные .env/БД/секреты/бэкапы всегда разрешаются от каталога проекта,
# даже если ярлык/Pydroid/Termux сменил текущую директорию.
try:
    os.chdir(PROJECT_ROOT)
except OSError:
    pass

# Даём понятную причину, если проект обновили не полностью.
_REQUIRED_MODULES = (PROJECT_ROOT / "modules" / "excel.py",)
_missing_modules = [str(path) for path in _REQUIRED_MODULES if not path.is_file()]
if _missing_modules:
    missing_text = "\n".join(_missing_modules)
    raise SystemExit(
        "Не найдены обязательные файлы проекта:\n"
        f"{missing_text}\n"
        "Переустановите проект целиком: распакуйте папку pa из ZIP вместо старой папки pa. "
        "Не копируйте только main.py и bot/service.py."
    )

from core.instance_lock import acquire_instance_lock
from bootstrap_env import ensure_env, load_env_file
from telegram_bootstrap import create_validated_bot
from config import Config
from core.connections import ClientAuthError, ConnectionManager
from core.permissions import AccessDenied, Feature, PermissionService, UserContext
from core.secret_store import create_secret_store, storage_hardening_warnings
from core.subscriptions import LicenseService
from core.users import UserService
from database.engine import Database
from database.repository import Repository, iso
from playerok.client import ApiGate, PlayerokClientFactory
from modules.auto_delivery import AutoDelivery
from modules.auto_replies import AutoReplies
from modules.customer_delivery import CustomerDelivery
from modules.auto_confirm import AutoConfirm
from modules.item_sync import ItemSync
from modules.recreate import RecreateService
from modules.recreate_schedule import RecreateSchedule
from modules.listing_schedule import ListingScheduleService
from modules.digest import DigestService
from modules.deal_deadlines import build_deadline_snapshot, due_alert_stages
from modules.plugin_manager import PluginManager
from modules.pricing import PricingService
from modules.automation import AutomationRunner
from modules.event_workflows import EventWorkflowRunner
from core.scheduler import PeriodicScheduler
from core.bg_recovery import recover_connections
from modules.notifications import EventNotifier
from modules.relist import RelistService
from modules.recovery import RecoveryService
from playerok.listener import ListenerManager
from playerok.mock import MockPlayerokService
from bot.service import BOT_VERSION, BotService
from bot.miniapp.server import start_server as start_miniapp_server
from bot.miniapp.tunnel import CloudflareQuickTunnel
from core import logsafe
from core.backup import make_backup
from core.maintenance import run_retention
from core.ratelimit import RateLimiter

log = logging.getLogger("main")
SWEEP_INTERVAL_SECONDS = 300
_INSTANCE_LOCK_HANDLE = None


async def main() -> None:
    try:
        _INSTANCE_LOCK_HANDLE = acquire_instance_lock(PROJECT_ROOT)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    logsafe.install()
    logging.getLogger("httpx").setLevel(logging.WARNING)       # в URL-ах запросов не должно быть секретов
    env_path = Path(os.getenv("PA_ENV_FILE", ".env"))
    try:
        added = ensure_env(env_path, interactive=sys.stdin.isatty())
    except ValueError as error:
        sys.exit(str(error))
    if added:
        print("В .env добавлено: " + ", ".join(added) + "\nСДЕЛАЙТЕ резервную копию PA_SECRET_ENCRYPTION_KEY и LICENSE_PEPPER "
              "ОТДЕЛЬНО от базы: без них сохранённые доступы клиентов и выданные коды восстановить нельзя.")
    load_env_file(env_path)
    try:
        config = Config.from_env()
    except (KeyError, ValueError) as error:
        sys.exit(f"Ошибка конфигурации ({type(error).__name__}). Нужны OWNER_TELEGRAM_ID и LICENSE_PEPPER; см. .env.example")
    if not config.telegram_bot_token:
        sys.exit("TG_BOT_TOKEN не задан.")
    for warning in storage_hardening_warnings(config):
        log.warning("Секреты: %s", warning)
    try:
        secret_store = create_secret_store(config)
    except (RuntimeError, ValueError) as error:
        sys.exit(f"Хранилище секретов: {error}")

    from aiogram import Bot, Dispatcher           # импорт здесь: остальной код работает и без aiogram
    from aiogram.exceptions import TelegramUnauthorizedError
    from aiogram.utils.backoff import BackoffConfig
    from aiogram.utils.token import TokenValidationError
    from aiogram.types import (BotCommand, BotCommandScopeChat, BotCommandScopeDefault,
                               InlineKeyboardButton, InlineKeyboardMarkup)
    from bot.handlers import commands, fallback, menu
    from bot.middlewares import CommandCleanupMiddleware, RateLimitMiddleware

    try:
        bot = await create_validated_bot(
            config.telegram_bot_token,
            env_path=env_path,
            interactive=sys.stdin.isatty(),
            bot_factory=Bot,
            invalid_token_errors=(TelegramUnauthorizedError, TokenValidationError),
        )
    except RuntimeError as error:
        sys.exit(str(error))

    db = Database(config.db_path)
    applied = db.migrate()
    if applied:
        log.info("Применены миграции: %s", applied)
    repo = Repository(db)
    moved = repo.migrate_account_settings()      # legacy-настройки и автоматизации закрепляем за одним аккаунтом
    if moved:
        log.info("Старые настройки/задачи аккаунтов закреплены: %d", moved)
    perms = PermissionService(repo, config)
    users, licenses = UserService(repo, perms, config), LicenseService(repo, perms, config)
    # Фоновые owner-задачи запускаются до первого /start владельца. Создаём запись
    # владельца заранее; существующий status=blocked намеренно не разблокируем.
    users.register(config.owner_telegram_id)
    manager = ConnectionManager(
        repo, secret_store,
        PlayerokClientFactory(
            min_request_interval=config.playerok_min_request_interval,
            read_retry_attempts=4,
            gate=ApiGate(config.playerok_global_min_interval),
        ),
        config,
    )
    mock = MockPlayerokService(db, config.mock_mode, repo.now_iso)

    from bot.telegram_style import button_visuals, custom_emoji_entities
    from bot.keyboards.callbacks import BuyerActionCb

    async def notify(telegram_id: int, text: str, silent: bool = False) -> None:
        entities = custom_emoji_entities(text)
        await bot.send_message(telegram_id, text, entities=entities or None, disable_notification=silent)

    async def notify_actions(telegram_id: int, text: str, actions, silent: bool = False) -> None:
        rows = []
        for label, action, ref in actions:
            raw_ref = str(ref)
            if len(f"b:{action}:{raw_ref}".encode("utf-8")) > 64:
                continue
            callback = BuyerActionCb(action=action, ref=raw_ref).pack()
            low = str(label).casefold()
            style = "danger" if "возврат" in low else "success" if "подтвердить" in low else "primary"
            rows.append([InlineKeyboardButton(**button_visuals(str(label), style=style), callback_data=callback)])
        entities = custom_emoji_entities(text)
        markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
        await bot.send_message(telegram_id, text, entities=entities or None, reply_markup=markup,
                               disable_notification=silent)

    plugin_manager = PluginManager(repo, secret_store, notify=notify)

    async def notify_feedback(sender_telegram_id: int, feedback_id: int, kind: str, text: str) -> None:
        labels = {"complaint": "🚩 Жалоба", "suggestion": "💡 Предложение", "other": "✍️ Другое"}
        await bot.send_message(
            config.owner_telegram_id,
            f"💬 Новое обращение #{feedback_id}\n{labels.get(kind, '✍️ Другое')}\n"
            f"Пользователь Telegram: {sender_telegram_id}\n\n{text[:2000]}\n\n"
            "Посмотреть обращения: /start → 👑 Админ → 💬 Обратная связь",
        )

    delivery = AutoDelivery(repo, secret_store, config, notify=notify)
    auto_replies = AutoReplies()
    customer_delivery = CustomerDelivery(secret_store, repo, notify=notify)
    auto_confirm = AutoConfirm()
    relist = RelistService(repo)
    pricing = PricingService(repo)
    recreate = RecreateService()
    recovery = RecoveryService(repo, pricing=pricing, relist=relist, recreate=recreate,
                               customer_delivery=customer_delivery, auto_delivery=delivery)
    automation = AutomationRunner(relist, notify=notify)
    event_workflows = EventWorkflowRunner(notify=notify)
    recreate_schedule = RecreateSchedule(recreate, repo, notify=notify, busy=lambda telegram_id: service.recreate_running(telegram_id))
    listing_schedule = ListingScheduleService(repo, secret_store, notify=notify)
    digest = DigestService(repo, notify=notify)
    listeners = ListenerManager(repo, manager, perms, notify=notify, delivery=delivery,
                                notifier=EventNotifier(notify, send_actions=notify_actions), auto_replies=auto_replies,
                                customer_delivery=customer_delivery, auto_confirm=auto_confirm,
                                item_sync=ItemSync(), plugin_manager=plugin_manager,
                                event_workflows=event_workflows)
    service = BotService(repo, perms, users, licenses, manager, config, mock=mock,
                         listeners=listeners, delivery=delivery, relist=relist,
                         auto_replies=auto_replies, customer_delivery=customer_delivery,
                         auto_confirm=auto_confirm, automation=automation,
                         recreate=recreate, pricing=pricing,
                         recreate_schedule=recreate_schedule, digest=digest,
                         feedback_notify=notify_feedback, notify_user=notify,
                         listing_schedule=listing_schedule, plugin_manager=plugin_manager)
    dp = Dispatcher()
    dp["service"] = service
    limiter = RateLimiter(config.rate_limit_requests, config.rate_limit_window_seconds)
    dp.message.outer_middleware(RateLimitMiddleware(limiter, config.owner_telegram_id))
    dp.message.outer_middleware(CommandCleanupMiddleware())  # служебные команды не засоряют историю чата
    dp.callback_query.outer_middleware(RateLimitMiddleware(limiter, config.owner_telegram_id))
    dp.include_router(menu.router)          # порядок важен: меню → команды → fallback (последним)
    dp.include_router(commands.router)
    dp.include_router(fallback.router)

    async def sweep_once() -> None:
        closed = await manager.sweep(perms)
        await listeners.sweep()
        restarted = await listeners.start_all()
        await listeners.refresh_all()
        if closed:
            log.info("Закрыто подключений по окончании подписки: %d", len(closed))
        if restarted:
            log.info("Восстановлено слушателей после проверки подписок: %d", restarted)

    owner_delivery_access_error: str | None = None

    async def owner_delivery_once() -> None:
        nonlocal owner_delivery_access_error
        try:
            ctx = await asyncio.to_thread(perms.authorize_basic, config.owner_telegram_id)
        except AccessDenied as error:
            # Не превращаем ожидаемый отказ по статусу аккаунта в traceback scheduler.
            # Логируем только смену причины, а blocked по-прежнему запрещает задачу.
            if owner_delivery_access_error != error.code:
                log.warning("owner_delivery_retry пропущена: доступ владельца запрещён (%s)", error.code)
            owner_delivery_access_error = error.code
            return
        owner_delivery_access_error = None
        if ctx.scope.list_connections():
            await delivery.retry_due(ctx, await manager.get_client(ctx))

    def bg_ctx_sync(telegram_id: int, *features: Feature, connection_id: int | None = None) -> UserContext | None:
        """Синхронная часть фоновой проверки; в event loop вызывается через asyncio.to_thread."""
        ctx: UserContext | None = None
        for feature in features:
            try:
                c = perms.authorize(telegram_id, feature, audit=False)
            except AccessDenied:
                return None
            ctx = ctx or c
        return ctx.for_connection(connection_id) if ctx is not None and connection_id is not None else ctx

    async def bg_ctx(telegram_id: int, *features: Feature, connection_id: int | None = None) -> UserContext | None:
        """Фоновая проверка без блокировки event loop: отказ по тарифу — штатный пропуск."""
        return await asyncio.to_thread(bg_ctx_sync, telegram_id, *features, connection_id=connection_id)

    async def recovery_once(*, startup: bool = False, deadline_seconds: float | None = None) -> int:
        """Восстанавливает незавершённые операции отдельно в каждом доступном UserScope."""
        return await recover_connections(
            repo, perms, manager, recovery, startup=startup,
            concurrency=2, deadline_seconds=deadline_seconds,
        )

    async def automation_once() -> None:
        for connection_id, _user_id, telegram_id in repo.list_retryable_connections():
            try:
                ctx = await bg_ctx(telegram_id, Feature.AUTOMATION_REPEAT, Feature.RELIST_EXPIRED, connection_id=connection_id)
                if ctx is None:
                    continue
                client = await manager.get_client(ctx, connection_id)
                await automation.run_due(ctx, client)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                log.error("automation scheduler: %s", type(error).__name__)

    async def workflow_actions_once() -> None:
        for connection_id, _user_id, telegram_id in repo.list_retryable_connections():
            try:
                ctx = await bg_ctx(telegram_id, Feature.AUTOMATION_REPEAT, connection_id=connection_id)
                if ctx is not None:
                    await event_workflows.run_due_actions(ctx)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — следующий цикл повторит доставку
                log.warning("workflow delayed actions: %s", type(error).__name__)

    async def pricing_once() -> None:
        rows = await asyncio.to_thread(repo.list_retryable_connections)
        if not rows:
            return
        semaphore = asyncio.Semaphore(3)

        async def run(connection_id: int, telegram_id: int) -> None:
            async with semaphore:
                try:
                    ctx = await bg_ctx(telegram_id, Feature.EDIT_ITEMS, connection_id=connection_id)
                    if ctx is None:
                        return
                    await pricing.run_due(ctx, await manager.get_client(ctx, connection_id))
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001
                    log.error("pricing scheduler: %s", type(error).__name__)

        await asyncio.gather(*(run(row[0], row[2]) for row in rows), return_exceptions=True)

    async def recreate_auto_once() -> None:
        for connection_id, _user_id, telegram_id in repo.list_retryable_connections():
            try:
                ctx = await bg_ctx(telegram_id, Feature.RECREATE_ITEMS, Feature.AUTOMATION_REPEAT, connection_id=connection_id)
                if ctx is not None and await recreate_schedule.is_active(ctx):   # клиент Playerok создаём только при наличии задачи
                    await recreate_schedule.run_due(ctx, await manager.get_client(ctx, connection_id))
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                log.error("recreate schedule: %s", type(error).__name__)

    async def listing_rules_once() -> None:
        from modules.statistics import _timezone_for
        for connection_id, _user_id, telegram_id in repo.list_retryable_connections():
            try:
                ctx = await bg_ctx(telegram_id, Feature.EXCEL_IMPORT_LISTING, connection_id=connection_id)
                if ctx is None or not await listing_schedule.has_active(ctx, connection_id):
                    continue
                tz, _tz_name = _timezone_for(ctx.scope)
                client = await manager.get_client(ctx, connection_id)
                try:
                    await listing_schedule.run_due(ctx, client, connection_id, tz)
                except ClientAuthError:
                    await manager.on_auth_error(ctx, connection_id)
                    log.warning("listing rules: Playerok auth rejected; reconnect required user_id=%s connection_id=%s",
                                ctx.user_id, connection_id)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                log.error("listing rules scheduler: %s", type(error).__name__)

    async def competitor_prices_once() -> None:
        await service.competitor_prices_once()

    async def item_metrics_once() -> None:
        await service.item_metrics_once()

    async def deal_deadlines_once() -> None:
        """Remind the seller about paid orders approaching the 24-hour fulfilment deadline."""
        from datetime import timezone
        for connection_id, _user_id, telegram_id in repo.list_retryable_connections():
            try:
                ctx = await bg_ctx(telegram_id, Feature.NEW_SALES, connection_id=connection_id)
                if ctx is None:
                    continue
                settings = await asyncio.to_thread(ctx.scope.get_settings)
                if settings.get("notify_deadlines", True) is False or settings.get("notify_sales", True) is False:
                    continue
                rows = await asyncio.to_thread(ctx.scope.deadline_deals, 200)
                snapshot = build_deadline_snapshot(rows, now=repo.clock())
                for item in snapshot["items"]:
                    for stage in due_alert_stages(int(item["seconds_remaining"])):
                        key = f"{item['deal_id']}:{stage}"
                        claimed = await asyncio.to_thread(ctx.scope.claim_event, "deal_deadline", key)
                        if not claimed:
                            continue
                        remaining = int(item["seconds_remaining"])
                        if stage == "overdue":
                            timing = "Срок 24 часа уже истёк. Срочно проверьте заказ и выполните его в Playerok."
                        else:
                            hours, rest = divmod(max(0, remaining), 3600)
                            minutes = rest // 60
                            timing = f"До предельного срока примерно {hours} ч {minutes} мин."
                        text = ("⏳ Напоминание о заказе Playerok\n"
                                f"Заказ: {item['deal_id']}\n"
                                f"Товар: {item['item_name'] or 'без названия'}\n"
                                f"{timing}\n\n"
                                "Проверьте заказ в Playerok. Напоминание не подтверждает оплату или отправку товара.")
                        try:
                            await notify(telegram_id, text)
                        except asyncio.CancelledError:
                            await asyncio.to_thread(ctx.scope.release_event, "deal_deadline", key)
                            raise
                        except Exception:
                            await asyncio.to_thread(ctx.scope.release_event, "deal_deadline", key)
                            log.warning("deal deadline notification failed connection_id=%s", connection_id)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                log.warning("deal deadline scan failed connection_id=%s: %s", connection_id, type(error).__name__)

    async def buyer_reminders_once() -> None:
        """Одно напоминание покупателю после настроенного продавцом интервала ожидания."""
        for connection_id, _user_id, telegram_id in repo.list_retryable_connections():
            try:
                ctx = await bg_ctx(telegram_id, Feature.AUTOREPLY, connection_id=connection_id)
                if ctx is None:
                    continue
                settings = await asyncio.to_thread(ctx.scope.get_settings)
                if settings.get("buyer_reminder_enabled") is not True:
                    continue
                interval = settings.get("buyer_reminder_interval_minutes", 1440)
                if isinstance(interval, bool) or not isinstance(interval, int) or not 5 <= interval <= 10080:
                    interval = 1440
                cutoff = iso(repo.clock() - timedelta(minutes=interval))
                candidates = await asyncio.to_thread(ctx.scope.buyer_reminder_candidates, cutoff, 10)
                if not candidates:
                    continue
                client = await manager.get_client(ctx, connection_id)
                for deal in candidates:
                    try:
                        await auto_replies.send_buyer_reminder(ctx, client, deal)
                    except ClientAuthError:
                        await manager.on_auth_error(ctx, connection_id)
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        log.warning("buyer reminder connection_id=%s: %s", connection_id, type(error).__name__)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning("buyer reminder scan connection_id=%s: %s", connection_id, type(error).__name__)

    async def digest_once() -> None:
        for connection_id, _user_id, telegram_id in repo.list_retryable_connections():
            try:
                ctx = (await asyncio.to_thread(perms.authorize_basic, telegram_id)).for_connection(connection_id)
                await digest.send_if_due(ctx, lambda c=ctx, cid=connection_id: manager.get_client(c, cid))
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                log.error("digest: %s", type(error).__name__)

    async def backup_once() -> None:
        path = await asyncio.to_thread(make_backup, db, config.backup_dir, config.backup_keep)
        log.info("Резервная копия БД: %s", path.name)

    async def maintenance_once() -> None:
        try:
            await run_retention(repo, repo.clock())
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 — обслуживание не должно ронять бота
            log.warning("retention job failed: %s", type(error).__name__)

    try:   # минимальный список в BotFather; /admin виден только владельцу
        base = [BotCommand(command="start", description="Главное меню"), BotCommand(command="help", description="Справка"),
                ]
        await bot.set_my_commands(base, scope=BotCommandScopeDefault())
        await bot.set_my_commands(base + [BotCommand(command="admin", description="Панель владельца")],
                                  scope=BotCommandScopeChat(chat_id=config.owner_telegram_id))
    except Exception as error:   # noqa: BLE001
        log.warning("set_my_commands: %s", type(error).__name__)

    async def seller_radar_once() -> None:
        """Периодически сканирует локальные инциденты и отправляет только новые уведомления."""
        for connection_id, _user_id, telegram_id in repo.list_retryable_connections():
            try:
                ctx = await bg_ctx(telegram_id, Feature.OPERATIONS_HEALTH, connection_id=connection_id)
                if ctx is None:
                    continue
                from modules.operations_health import OperationsHealthService
                radar = OperationsHealthService(repo)
                snapshot = await radar.snapshot(ctx)
                await radar.refresh_radar(ctx, snapshot)
                radar_settings = await asyncio.to_thread(ctx.scope.get_settings)
                if radar_settings.get("notify_radar", True) is False:
                    continue
                pending = await asyncio.to_thread(ctx.scope.pending_seller_radar_notifications, 20)
                if not pending:
                    continue
                labels = {"critical": "🔴 Критично", "high": "🟠 Важно", "medium": "🟡 Внимание", "info": "ℹ️ Информация"}
                lines = ["🛡 Seller Radar: обнаружены проблемы", f"Аккаунт Playerok #{connection_id}", ""]
                for item in pending:
                    count = int(item.get("item_count") or 0)
                    lines.append(f"{labels.get(item.get('severity'), 'ℹ️')} — {str(item.get('title') or 'Проблема')[:100]}"
                                 + (f" · {count}" if count > 1 else ""))
                lines.append("\nОткройте «Состояние операций» в боте для проверки. Не повторяйте операции с неизвестным результатом до сверки на Playerok.")
                await notify(telegram_id, "\n".join(lines))
                await asyncio.to_thread(ctx.scope.mark_seller_radar_notified, [x["incident_key"] for x in pending])
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — следующий цикл повторит доставку
                log.warning("seller_radar user scan failed: %s", type(error).__name__)

    scheduler = PeriodicScheduler()
    scheduler.add("db_backup", 6 * 3600, backup_once, run_immediately=True)
    scheduler.add("retention", 6 * 3600, maintenance_once)
    scheduler.add("subscription_sweep", 300, sweep_once)
    scheduler.add("owner_delivery_retry", 60, owner_delivery_once)
    scheduler.add("automation", 60, automation_once)
    scheduler.add("workflow_actions", 30, workflow_actions_once, run_immediately=True)
    scheduler.add("pricing", 120, pricing_once)
    scheduler.add("operation_recovery", 180, recovery_once)
    scheduler.add("recreate_schedule", 120, recreate_auto_once)
    scheduler.add("listing_rules", 60, listing_rules_once)
    scheduler.add("competitor_prices", 900, competitor_prices_once)
    scheduler.add("item_metrics", 6 * 3600, item_metrics_once)
    scheduler.add("digest", 60, digest_once)
    scheduler.add("deal_deadlines", 300, deal_deadlines_once, run_immediately=True)
    scheduler.add("buyer_silence_reminders", 60, buyer_reminders_once)
    scheduler.add("seller_radar", 180, seller_radar_once, run_immediately=True)
    # Восстановление после старта идёт в фоне: медленный/недоступный Playerok
    # не должен задерживать polling и ответы Telegram/Mini App.
    startup_recovery_task: asyncio.Task | None = asyncio.create_task(
        recovery_once(startup=True, deadline_seconds=60.0), name="startup-recovery",
    )
    log.info("Слушателей запущено: %d", await listeners.start_all())
    scheduler.start()
    log.info("Старт. Версия: %s; владелец: %s; демо-режим: %s", BOT_VERSION, config.owner_telegram_id, config.mock_mode)
    miniapp_runner = None
    cloudflare_tunnel = None
    miniapp_ready_task: asyncio.Task | None = None
    tunnel_watch_task: asyncio.Task | None = None

    async def watch_cloudflare_tunnel(tunnel: CloudflareQuickTunnel) -> None:
        """Сбрасывает устаревший URL, если cloudflared завершился после старта."""
        process = tunnel.process
        if process is None:
            return
        try:
            code = await process.wait()
        except asyncio.CancelledError:
            raise
        if tunnel.process is not process:
            return
        service.mini_app_url = ""
        log.error("Mini App Cloudflare Tunnel завершился (код %s); адрес Mini App сброшен", code)
        try:
            await bot.send_message(
                config.owner_telegram_id,
                "⚠️ Туннель Mini App остановился. Перезапустите бота и отправьте /start, "
                "чтобы получить новый адрес приложения.",
            )
        except Exception as error:  # noqa: BLE001
            log.warning("Mini App tunnel exit notify failed: %s", type(error).__name__)

    async def announce_mini_app_ready(tunnel: CloudflareQuickTunnel, url: str) -> None:
        """Кнопка Mini App доступна сразу; в фоне дожидаемся DNS и сообщаем владельцу, что адрес готов."""
        service.mini_app_url = url
        ready = await tunnel.wait_until_ready()
        if not ready:
            log.warning(
                "Mini App: адрес %s ещё не резолвится после ожидания; если окно не открылось — нажмите «Обновить» позже",
                url.removeprefix("https://"),
            )
            return
        try:
            await bot.send_message(
                config.owner_telegram_id,
                "✅ Адрес Mini App уже доступен в DNS. Отправьте /start и нажмите «Открыть приложение». "
                "Если окно было открыто раньше и показало ошибку загрузки — нажмите «Обновить».",
            )
        except Exception as error:  # noqa: BLE001 — уведомление не должно ронять бота
            log.warning("Mini App ready notify failed: %s", type(error).__name__)

    try:
        use_quick_tunnel = config.mini_app_cloudflare and not config.mini_app_url
        if config.mini_app_url or config.mini_app_cloudflare:
            try:
                miniapp_runner = await start_miniapp_server(config, service, force=use_quick_tunnel)
            except OSError as error:
                # Занятый порт Mini App не должен ронять Telegram-бота.
                log.error("Mini App API не запущен (host=%s port=%s): %s",
                          config.mini_app_host, config.mini_app_port, error)
                miniapp_runner = None
            if miniapp_runner is None:
                log.warning("Mini App отключён из-за ошибки локального сервера; Telegram-бот продолжает работу")
                use_quick_tunnel = False
            elif use_quick_tunnel:
                cloudflare_tunnel = CloudflareQuickTunnel()
                try:
                    tunnel_url = await cloudflare_tunnel.start(
                        f"http://127.0.0.1:{config.mini_app_port}"
                    )
                except Exception as error:  # noqa: BLE001 — бот должен запуститься и без туннеля
                    log.error("Mini App Cloudflare Tunnel не запущен: %s: %s", type(error).__name__, str(error)[:220])
                    service.mini_app_url = ""
                    await cloudflare_tunnel.stop()
                    cloudflare_tunnel = None
                    if miniapp_runner is not None:
                        await miniapp_runner.cleanup()
                        miniapp_runner = None
                else:
                    # Адрес Quick Tunnel появляется в DNS Cloudflare с задержкой (минуты).
                    # Кнопку показываем сразу, а в фоне ждём готовности DNS и пишем владельцу.
                    miniapp_ready_task = asyncio.create_task(
                        announce_mini_app_ready(cloudflare_tunnel, tunnel_url),
                        name="miniapp-ready-announce",
                    )
                    tunnel_watch_task = asyncio.create_task(
                        watch_cloudflare_tunnel(cloudflare_tunnel), name="cloudflare-tunnel-watch",
                    )
            else:
                service.mini_app_url = config.mini_app_url
        else:
            log.info("Mini App отключён: задайте PA_MINI_APP_URL или PA_MINI_APP_CLOUDFLARE=true")
        # Telegram DNS/transport errors are intermittent on some mobile networks.
        # Exponential backoff limits retry noise and polling resumes automatically.
        await dp.start_polling(
            bot,
            backoff_config=BackoffConfig(
                min_delay=1.0, max_delay=30.0, factor=1.6, jitter=0.2
            ),
        )
    finally:
        if tunnel_watch_task is not None and not tunnel_watch_task.done():
            tunnel_watch_task.cancel()
            await asyncio.gather(tunnel_watch_task, return_exceptions=True)
        if startup_recovery_task is not None and not startup_recovery_task.done():
            startup_recovery_task.cancel()
            await asyncio.gather(startup_recovery_task, return_exceptions=True)
        if miniapp_ready_task is not None:
            miniapp_ready_task.cancel()
            await asyncio.gather(miniapp_ready_task, return_exceptions=True)
        service.mini_app_url = ""
        if cloudflare_tunnel is not None:
            try:
                await cloudflare_tunnel.stop()
            except Exception as error:  # noqa: BLE001
                log.warning("Cloudflare Tunnel cleanup failed: %s", type(error).__name__)
        if miniapp_runner is not None:
            await miniapp_runner.cleanup()
        await scheduler.stop()
        await listeners.stop_all()
        await manager.shutdown()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
