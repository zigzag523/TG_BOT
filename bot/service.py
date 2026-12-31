"""Логика Telegram-бота без привязки к aiogram (поэтому полностью покрыта тестами).

Правила безопасности:
- Пользователь определяется ТОЛЬКО по telegram_id из события Telegram, переданному обработчиком;
  идентификаторы из текста сообщений для доступа к данным не используются.
- Любое действие проверяется в PermissionService.authorize() на сервере; видимость кнопок — только удобство.
- Пользователю никогда не показывается текст внутренних исключений.
- Ответы на неверный/использованный/отозванный код одинаковы (нельзя перебором узнать, какие коды существуют).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import json
import logging
import math
import re
import secrets
import time
from dataclasses import asdict, dataclass
from typing import Any
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import Config
from core.event_calendar import calendar_brief
from core.listing_safety import QUANTITY_ITEM_NOTICE, is_quantity_item, QuantityItemError
from core.connections import (ClientAuthError, ClientForbidden, ClientItemNotFound, ClientItemNotOwned,
                              ClientNotSent, ClientRateLimited, ClientTransientError, ClientValidationError,
                              ConnectionManager, ConnectionNotFound)
from core.secret_store import SecretStoreError
from core.permissions import AccessDenied, FEATURE_MIN_PLAN, Feature, PermissionService, UserContext
from core.subscriptions import ActivationLocked, LicenseService
from core.users import UserService
from database.models import Plan
from database.repository import account_label
from modules.statistics import build_report
from modules.review_quality import observed_quality
from modules.profit import COMMISSION_RATES, build_costing_sales_list, build_profit_report
from modules.provider_comparison import compare_cached_provider_catalogs
from modules.excel import (ExcelInputError, MAX_ROWS as EXCEL_MAX_ROWS, build_import_template_workbook,
                           parse_creation_workbook, parse_recreation_workbook, parse_items_workbook,
                           read_items_export_status, reconcile_items, extract_playerok_item_ref,
                           ITEM_STATUSES, STATUS_LABELS)
from modules.listing_rules import (RulesValidationError, build_rules_log_workbook,
                                   build_rules_template_workbook, build_visual_rule, expand_rule,
                                   parse_rules_workbook)
from modules.listing_schedule import ListingScheduleService, STATE_LABELS as LISTING_RULE_STATE_LABELS
from modules.auto_replies import AutoReplies, AutoReplyInputError
from modules.customer_delivery import NAME_PREFIX, CustomerDelivery, CustomerDeliveryError, norm_name
from modules.auto_confirm import AutoConfirm
from modules.recreate import (RecreateService, OLD_ITEM_AGE_DAYS, MAX_OLD_ITEMS_PER_RUN, MIN_AGE_DAYS, MAX_AGE_DAYS,
                              RecreateInputError, age_days_from_settings, expiry_days_from_settings,
                              normalize_age_days)
from modules.recreate_schedule import RecreateSchedule
from modules.digest import DigestService
from modules.operations_health import OperationsHealthService, OperationsHealthSnapshot
from modules.pricing import PricingService, PricingInputError
from modules.competitor_pricing import recommend_price, cap_automatic_drop
from modules.card_advisor import review_card, build_description_draft
from modules.duplicates import fetch_details, find_duplicates, match_by_login
from modules.playerok_compliance import review_text as review_playerok_text
from modules.premium_economics import estimate as estimate_premium_economics
from modules.sales_heatmap import build_heatmap as build_sales_heatmap
from modules.deal_deadlines import build_deadline_snapshot
from modules.automation import AutomationRunner, AutomationInputError, describe_task
from modules.event_workflows import validate_workflow
from modules.listing import ListingDraftManager
from sales_stats import DEFAULT_STATS_TZ_NAME
from database.repository import (ConnectionConflictError, ConnectionLimitError, DealCostScopeChanged, LicenseAlreadyUsed, LicenseNotFound,
                                 LicenseRevoked, Repository, UserBlockedError, iso)

from bot.dialog_state import DIALOG_TTL, DialogState
from bot.formatting import fmt_money as _fmt_money, fmt_time as _fmt_time   # noqa: F401 — прежние имена
from bot.version import BOT_VERSION   # noqa: F401 — прежнее имя, используется в /status
from bot.login_flow import LoginState as _Login
from bot.safe_errors import (connect_error_reply as _connect_error_reply,  # noqa: F401 — прежние имена
                             log_connect_failure as _log_connect_failure,
                             safe_error_detail as _safe_error_detail,
                             safe_traceback as _safe_traceback)
from bot.safe_value import (exact_positive_price as _exact_positive_price,  # noqa: F401
                             safe_metric_int as _safe_metric_int)
from bot.replies import (CANCEL_BUTTONS, DENIED_OWNER, GENERIC_ERROR,  # noqa: F401 — реэкспорт
                         Reply)
from bot.services.account_ops import AccountOpsMixin
from bot.services.analytics_ops import AnalyticsOpsMixin
from bot.services.catalog_ops import CatalogOpsMixin
from bot.services.competitor_ops import CompetitorOpsMixin
from bot.services.delivery_ops import DeliveryOpsMixin
from bot.services.listing_dialog_ops import ListingDialogMixin
from bot.services.item_ops import (BULK_DESC_HELP, BULK_DESC_MAX, ITEMS_MAX_PAGE,  # noqa: F401
                                  ITEMS_PAGE, ITEM_STATUS_RE, _DESC_MODES, ItemOpsMixin)
from bot.services.listing_ops import ListingOpsMixin
from bot.services.notification_ops import NotificationOpsMixin
from bot.services.plugin_ops import PluginOpsMixin
from bot.services.buyer_ops import BuyerOpsMixin
from bot.services.excel_ops import ExcelOpsMixin

log = logging.getLogger(__name__)
_COST_SCOPE_CHANGED = "Магазин, права доступа или продажа изменились. Выберите магазин в /accounts и откройте «Продажи и себестоимость» заново."

EXCEL_DUPLICATE_DETAILS_LIMIT = 10  # один стандартный пакет; полный поиск — отдельная кнопка «Дубли»
BAD_CODE = "❌ Код недействителен или уже использован."
FEEDBACK_SECRET_LABEL_RE = re.compile(
    r"(?i)\b(password|пароль|token|токен|api[_ -]?key|secret|секрет|license|лицензия|"
    r"код(?:\s+(?:активации|подтверждения))?)\s*([:=#])\s*([^\s,;]+)"
)
FEEDBACK_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
FEEDBACK_TELEGRAM_TOKEN_RE = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b")


def sanitize_feedback_message(value: str) -> str:
    """Не сохраняет распространённые форматы паролей, кодов и API-токенов."""
    text = str(value or "").strip()
    text = FEEDBACK_SECRET_LABEL_RE.sub(r"\1\2[скрыто]", text)
    text = FEEDBACK_BEARER_RE.sub("Bearer [скрыто]", text)
    return FEEDBACK_TELEGRAM_TOKEN_RE.sub("[токен скрыт]", text)

FEATURE_LABELS: dict[Feature, str] = {
    Feature.ITEMS_LIST: "Список товаров",
    Feature.RELIST_EXPIRED: "Перевыставление EXPIRED",
    Feature.SALES_STATS: "Статистика продаж",
    Feature.NEW_SALES: "Уведомления о новых продажах",
    Feature.NEW_MESSAGES: "Уведомления о новых сообщениях",
    Feature.COMPETITOR_PRICES: "Уведомления об изменении цен конкурентов",
    Feature.AUTOREPLY: "Автоответы",
    Feature.EXCEL_EXPORT: "Экспорт Excel",
    Feature.EXCEL_IMPORT_LISTING: "Импорт товаров из Excel",
    Feature.EDIT_ITEMS: "Редактирование товаров",
    Feature.RECONCILE: "Сверка товаров",
    Feature.PROFIT: "Учёт прибыли",
    Feature.AUTO_CONFIRM: "Проверка статуса сделок (автоподтверждение приостановлено)",
    Feature.BULK_MANAGE: "Массовое управление",
    Feature.AUTOMATION_REPEAT: "Повторные автоматизации",
    Feature.AUTO_DELIVERY: "Автовыдача покупателям",
    Feature.RECREATE_ITEMS: "Пересоздание товаров",
    Feature.COMPETITOR_PRICES: "Мониторинг цен конкурентов",
    Feature.OPERATIONS_HEALTH: "Центр состояния операций",
    Feature.PLUGINS: "Внешние плагины",
}
assert set(FEATURE_LABELS) == set(Feature), "для каждой функции должна быть подпись в панели владельца"

# раздел меню -> (подпись, нужная возможность)
SECTIONS: dict[str, tuple[str, Feature]] = {
    "stats": ("📊 Статистика", Feature.SALES_STATS),
    "products": ("📦 Товары", Feature.ITEMS_LIST),
    "excel": ("📄 Excel", Feature.EXCEL_EXPORT),
    "reconcile": ("🔎 Сверка", Feature.RECONCILE),
    "edit_items": ("✏️ Редактирование товаров", Feature.EDIT_ITEMS),
    "bulk_manage": ("🧰 Массовое управление", Feature.BULK_MANAGE),
    "profit": ("💰 Прибыль", Feature.PROFIT),
    "automation": ("⚙️ Автоматизация", Feature.AUTOMATION_REPEAT),
    "relist": ("♻️ Перевыставление EXPIRED", Feature.RELIST_EXPIRED),
    "operations": ("🛡 Состояние операций", Feature.OPERATIONS_HEALTH),
}


@dataclass(frozen=True)
class UiState:
    """Только для отрисовки кнопок; решение о доступе принимает PermissionService.authorize()."""
    allowed: frozenset = frozenset()
    is_owner: bool = False
    plan: str | None = None
    blocked: bool = False

DIALOG_FEATURE: dict[str, Feature] = {"edit": Feature.EDIT_ITEMS, "price": Feature.EDIT_ITEMS,
                                      "cost": Feature.PROFIT, "age": Feature.RECREATE_ITEMS,
                                      "arule": Feature.AUTOREPLY, "ptext": Feature.AUTOREPLY,
                                      "cdadd": Feature.AUTO_DELIVERY, "cdall": Feature.AUTO_DELIVERY,
                                      "cdname": Feature.AUTO_DELIVERY, "cdlimit": Feature.AUTO_DELIVERY,
                                      "autotask": Feature.AUTOMATION_REPEAT, "bulk": Feature.BULK_MANAGE,
                                      "wdfee": Feature.PROFIT, "costdef": Feature.PROFIT, "price_sale": Feature.EDIT_ITEMS, "buyer_reply": Feature.NEW_MESSAGES,
                                      "recreate_ack": Feature.RECREATE_ITEMS,
                                      "listing": Feature.EXCEL_IMPORT_LISTING, "watch_add": Feature.COMPETITOR_PRICES}
EDIT_FIELDS = {"name": "Название", "price": "Цена", "description": "Описание"}
_CANCEL = CANCEL_BUTTONS


_Dialog = DialogState          # прежнее имя сохранено для обработчиков и тестов

class BotService(AccountOpsMixin, ExcelOpsMixin, BuyerOpsMixin, AnalyticsOpsMixin,
                 CatalogOpsMixin, ListingOpsMixin, ListingDialogMixin, PluginOpsMixin,
                 DeliveryOpsMixin, NotificationOpsMixin, ItemOpsMixin, CompetitorOpsMixin):
    def __init__(self, repo: Repository, perms: PermissionService, users: UserService,
                 licenses: LicenseService, connections: ConnectionManager, config: Config, mock=None,
                 listeners=None, delivery=None, relist=None, auto_replies=None, customer_delivery=None,
                 auto_confirm=None, automation=None, recreate=None, pricing=None,
                 recreate_schedule=None, digest=None, feedback_notify=None, notify_user=None,
                 listing_schedule=None, plugin_manager=None):
        self.repo, self.perms, self.users = repo, perms, users
        self.licenses, self.connections, self.config = licenses, connections, config
        # Runtime public URL may be filled by a Cloudflare Quick Tunnel at startup.
        self.mini_app_url = config.mini_app_url
        self.mock = mock   # MockPlayerokService | None
        self.listeners = listeners   # ListenerManager | None
        self.delivery = delivery     # AutoDelivery | None — выдача лицензий сервиса
        self.relist = relist         # RelistService | None
        self.auto_replies = auto_replies or AutoReplies()
        self.customer_delivery = customer_delivery
        self.auto_confirm = auto_confirm or AutoConfirm(customer_delivery)
        self.automation = automation
        self.recreate = recreate or RecreateService()
        self.pricing = pricing or PricingService(repo)
        self.recreate_schedule = recreate_schedule or RecreateSchedule(self.recreate, repo)
        self.digest = digest or DigestService(repo)
        self.operations_health = OperationsHealthService(repo)
        self.listing_schedule = listing_schedule or ListingScheduleService(
            repo, connections.secrets, notify=notify_user,
        )
        self.feedback_notify = feedback_notify
        self.notify_user = notify_user
        self.plugin_manager = plugin_manager
        self.listing_manager = ListingDraftManager()
        self._dialog: dict[int, _Dialog] = {}
        self._catalog_state: dict[int, dict] = {}  # короткоживущий навигатор каталога; данные схемы кешируются в SQLite
        self._listing_bulk_running: set[int] = set()  # защита от двойного нажатия «Запустить»
        self.api_pause = 1.0         # пауза между страницами списка товаров
        self._relist_running: set[int] = set()
        self._relist_stop: set[int] = set()
        self._miniapp_relist_pending: dict[int, dict] = {}  # одноразовый preview token, TTL 5 минут
        self._miniapp_recreate_pending: dict[int, dict] = {}  # одноразовое подтверждение Recreate
        self._miniapp_listing_pending: dict[int, dict] = {}  # одноразовое подтверждение правила публикации
        self._miniapp_card_pending: dict[str, dict] = {}  # краткоживущие предпросмотры описаний; после рестарта fail-closed
        self._login: dict[int, _Login] = {}   # telegram_id -> состояние входа (только в памяти)
        self._bulk_pending: dict[str, dict] = {}  # подтверждения массовых правок; только в памяти, fail-closed после перезапуска
        self._local_previews: dict[tuple, tuple] = {}
        self._miniapp_bulk_promotion_pending: dict[str, dict] = {}  # платное массовое продвижение: одноразовый preview, TTL 5 минут
        self._miniapp_promotion_pending: dict[str, dict] = {}  # одиночное платное продвижение: одноразовый preview, TTL 5 минут
        self._kosell_confirmation_pending: dict[str, dict] = {}  # платные действия KOSell: одноразовый preview, TTL 5 минут
        # Полезная нагрузка подтверждений хранится зашифрованно в SecretStore;
        # в памяти остаётся только краткоживущий lock от двойного callback.
        self._excel_running: set[str] = set()
        self._recreate_old_pending: dict[int, dict] = {}  # предпросмотр на пользователя, подтверждение без токена
        self._recreate_old_running: set[int] = set()
        self._recreate_old_stop: set[int] = set()

    # --- вспомогательное ---
    def _ctx(self, telegram_id: int) -> UserContext:
        self.users.register(telegram_id)         # первый контакт создаёт пользователя без каких-либо прав
        return self.perms.authorize_basic(telegram_id)

    def _team_operator_ctx(self, telegram_id: int) -> UserContext:
        """Контекст для операций, меняющих общие ресурсы магазина.

        Владелец и оператор могут управлять подключениями и общими настройками.
        Аналитик остаётся строго read-only, даже если знает callback/API endpoint.
        """
        ctx = self._ctx(telegram_id)
        if ctx.team_role not in (None, "operator"):
            raise AccessDenied(
                "team_role_restricted",
                "Это действие доступно только владельцу магазина и оператору.",
            )
        return ctx


    def miniapp_plugins(self, telegram_id: int) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        return {"plugins": self.plugin_manager.list_for_user(ctx)}


    def _optional_feature_context(self, telegram_id: int, feature: Feature) -> UserContext | None:
        """Контекст для необязательного блока UI только после серверной authorize-проверки."""
        try:
            return self.perms.authorize(telegram_id, feature)
        except AccessDenied:
            return None

    @staticmethod
    def _active_conn(ctx: UserContext):
        """Активный аккаунт Playerok пользователя (или None, если ничего не подключено)."""
        rows = ctx.scope.list_connections()
        return next((r for r in rows if r.id == ctx.scope.connection_id), rows[0] if rows else None)

    def _conn_limit(self, ctx: UserContext) -> int:
        return self.config.connection_limit(ctx.plan.value if ctx.plan else None, ctx.is_owner)

    _CONN_NAMES = {"pending": "ожидает подключения", "active": "подключён", "auth_failed": "доступ отклонён Playerok",
                   "error": "ошибка подключения"}


    def ui_state(self, telegram_id: int) -> UiState:
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied:
            return UiState(blocked=True)
        return UiState(frozenset(f for f in Feature if self.perms.allows(ctx, f)), ctx.is_owner,
                       ctx.plan.value if ctx.plan else None)

    # --- Mini App write operations: все права и UserScope формируются только здесь ---
    async def miniapp_set_price(self, telegram_id: int, item_id: str, price) -> dict:
        item_id = str(item_id or "").strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            raise ValueError("invalid_item_id")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
        change_id = await self.pricing.enqueue(ctx, client, item_id, price, reason="manual")
        return {"change_id": int(change_id), "status": "queued",
                "message": "Изменение добавлено в очередь. Цена применится после повторной проверки текущей цены."}

    def miniapp_price_queue(self, telegram_id: int) -> dict:
        ctx = self.perms.authorize(telegram_id, Feature.EDIT_ITEMS)
        rows = ctx.scope.price_list(20)
        return {"items": [{
            "id": int(row["id"]), "item_id": str(row["item_id"])[:128],
            "old_price": row.get("old_price"), "new_price": row.get("new_price"),
            "status": str(row.get("status") or "")[:24],
            "reason": str(row.get("reason") or "manual")[:40],
            "error": str(row.get("error") or "")[:100],
            "updated_at": row.get("updated_at"),
        } for row in rows]}


    async def miniapp_recreate_preview(self, telegram_id: int) -> dict:
        reply = await self.recreate_old_preview(telegram_id, 1)
        can_confirm = bool(reply.menu)
        token = secrets.token_urlsafe(24) if can_confirm else ""
        if can_confirm:
            pending = self._recreate_old_pending.get(int(telegram_id)) or {}
            self._miniapp_recreate_pending[int(telegram_id)] = {
                "token": token, "user_id": pending.get("user_id"),
                "connection_id": pending.get("connection_id"), "expires_at": time.monotonic() + 300,
            }
        else:
            self._miniapp_recreate_pending.pop(int(telegram_id), None)
        return {"message": reply.text, "can_confirm": can_confirm, "confirmation_token": token,
                "expires_in": 300, "limit": 1}

    async def miniapp_recreate_confirm(self, telegram_id: int, confirmation_token: str) -> dict:
        tid = int(telegram_id)
        pending = self._miniapp_recreate_pending.get(tid)
        if (not pending or not isinstance(confirmation_token, str)
                or not secrets.compare_digest(str(pending.get("token") or ""), confirmation_token)):
            raise ValueError("recreate_preview_missing")
        self._miniapp_recreate_pending.pop(tid, None)
        if time.monotonic() > float(pending.get("expires_at") or 0):
            self._recreate_old_pending.pop(tid, None)
            raise ValueError("recreate_preview_expired")
        source = self._recreate_old_pending.get(tid) or {}
        if source.get("user_id") != pending.get("user_id") or source.get("connection_id") != pending.get("connection_id"):
            raise ValueError("active_connection_changed")
        reply = await self.recreate_old_confirm(telegram_id)
        completed = reply.text.startswith("♻️ Пересоздание старых товаров завершено.")
        no_failures = "⚠️ Не завершено: 0." in reply.text
        no_skips = "⏭ Пропущено: 0." in reply.text
        return {"message": reply.text, "success": completed and no_failures and no_skips}

    def miniapp_recreate_cancel(self, telegram_id: int) -> dict:
        self._miniapp_recreate_pending.pop(int(telegram_id), None)
        reply = self.recreate_old_cancel(telegram_id)
        return {"message": reply.text}

    @staticmethod
    def _miniapp_task_requirements(task_type: str) -> tuple[Feature, ...] | None:
        return {
            "relist_expired": (Feature.AUTOMATION_REPEAT, Feature.RELIST_EXPIRED),
            "recreate_auto": (Feature.AUTOMATION_REPEAT, Feature.RECREATE_ITEMS),
            "auto_discount": (Feature.AUTOMATION_REPEAT, Feature.EDIT_ITEMS),
            "event_workflow": (Feature.AUTOMATION_REPEAT,),
        }.get(task_type)

    async def miniapp_refresh_dashboard_balance(self, telegram_id: int) -> bool:
        """Refresh the active account balance for the next dashboard snapshot."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS, audit=False)
            active = self._active_conn(ctx)
            if active is None:
                return False
            if self.listeners is not None:
                # ListenerManager applies a 60-second per-connection TTL and keeps the
                # previous snapshot intact if Playerok returns an incomplete response.
                return bool(await self.listeners.refresh_balance(ctx, active.id))

            client = await self.connections.get_client(ctx, active.id)
            raw = await client.get_balance()
            if not isinstance(raw, dict) or raw.get("available") is None or raw.get("frozen") is None:
                return False
            snapshot: dict[str, str] = {}
            for key in ("value", "available", "frozen", "withdrawable", "pending_income"):
                value = raw.get(key)
                if value is None:
                    continue
                amount = Decimal(str(value))
                if not amount.is_finite() or amount < 0:
                    if key in {"available", "frozen"}:
                        return False
                    continue
                snapshot[key] = format(amount, "f")
            if not {"available", "frozen"}.issubset(snapshot):
                return False
            snapshot["at"] = self.repo.now_iso()
            await asyncio.to_thread(ctx.scope.update_settings, {"balance": snapshot})
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 — home must still render from the last good snapshot
            log.warning("Mini App balance refresh failed: %s", type(error).__name__)
            return False

    def miniapp_dashboard(self, telegram_id: int) -> dict:
        """Read-only dashboard data for Telegram Mini App; scope is always derived server-side."""
        ctx = self._ctx(telegram_id)
        is_read_only_team_member = getattr(ctx, "team_role", None) not in (None, "operator")
        subscription = ctx.scope.current_subscription()
        connections = ctx.scope.list_connections()
        active = self._active_conn(ctx)
        settings = ctx.scope.get_settings()
        now = self.repo.clock()

        sales = None
        sales_sync_state = "not_available"
        sales_ctx = self._optional_feature_context(telegram_id, Feature.SALES_STATS)
        if sales_ctx is not None and settings.get("stats_visible", True) is not False:
            # Главная панель показывает накопительные итоги, а не календарный месяц.
            # Same gross confirmed sales as Analytics: includes confirmed legacy rows
            # and previously confirmed sales that were later refunded.
            count, revenue, missing_price, unknown_date_count = sales_ctx.scope.all_time_sales_summary()
            waiting_count, waiting_total, _waiting_missing = sales_ctx.scope.active_summary()
            balance_snapshot = settings.get("balance") if isinstance(settings, dict) else None
            frozen_balance = None
            balance_at = None
            if isinstance(balance_snapshot, dict):
                raw_frozen = balance_snapshot.get("frozen")
                try:
                    parsed_frozen = Decimal(str(raw_frozen))
                    if parsed_frozen.is_finite() and parsed_frozen >= 0:
                        frozen_balance = float(parsed_frozen)
                        balance_at = str(balance_snapshot.get("at") or "")[:40] or None
                except (InvalidOperation, TypeError, ValueError, OverflowError):
                    pass
            sales = {
                "period_days": None,
                "period": "all_time",
                "confirmed_count": int(count),
                "revenue": round(float(revenue), 2),
                "missing_price_count": int(missing_price),
                "unknown_date_count": int(unknown_date_count),
                "waiting_count": int(waiting_count),
                "waiting_total": round(float(waiting_total), 2),
                "frozen_balance": round(frozen_balance, 2) if frozen_balance is not None else None,
                "balance_at": balance_at,
            }
            sync = settings.get("sales_sync")
            if isinstance(sync, dict):
                sales_sync_state = str(sync.get("state") or "loading")[:24]
            if settings.get("sales_sync_cursor"):
                sales_sync_state = "partial"

        connection_rows = []
        for index, row in enumerate(connections, 1):
            connection_rows.append({
                "id": row.id,
                "label": f"Аккаунт {index}",
                "status": row.status,
                "active": bool(active and active.id == row.id),
                "updated_at": row.updated_at,
            })

        return {
            "plan": None if is_read_only_team_member else ("OWNER" if ctx.is_owner else (ctx.plan.value if ctx.plan else None)),
            "subscription_expires_at": None if is_read_only_team_member else (subscription.expires_at if subscription else None),
            "trial_available": bool(not is_read_only_team_member and not ctx.is_owner and ctx.plan is None and self.config.trial_days > 0
                                     and ctx.scope.trial_eligible()),
            "features": sorted(feature.value for feature in Feature if self.perms.allows(ctx, feature)),
            "connections": [] if is_read_only_team_member else connection_rows,
            "relist_limit": settings.get("relist_limit", 20),
            "analytics_snapshot": self._dashboard_metrics(telegram_id, active)
                                  if active and active.status == "active" else None,
            "active_connection_status": "not_available" if is_read_only_team_member else (active.status if active else "not_connected"),
            "deal_worklist_available": bool(
                getattr(ctx, "team_role", None) is None and active and active.status == "active"
                and getattr(active, "credentials_ref", None) and str(getattr(active, "playerok_account_id", None) or "").strip()
                and self.perms.allows(ctx, Feature.SALES_STATS)
            ),
            "business_risks_available": bool(
                getattr(ctx, "team_role", None) is None and active and active.status == "active"
                and getattr(ctx.scope, "connection_id", None) == active.id
                and ((type(settings.get("active_connection_id")) is int and settings["active_connection_id"] == active.id)
                     or (settings.get("active_connection_id") is None and len(connections) == 1
                         and connections[0].id == active.id))
                and isinstance(getattr(active, "credentials_ref", None), str) and active.credentials_ref
                and active.credentials_ref == active.credentials_ref.strip()
                and isinstance(getattr(active, "playerok_account_id", None), str) and active.playerok_account_id
                and active.playerok_account_id == active.playerok_account_id.strip()
                and settings.get("stats_visible", True) is not False
                and self.perms.allows(ctx, Feature.SALES_STATS)
                and (self.perms.allows(ctx, Feature.PROFIT) or self.perms.allows(ctx, Feature.AUTO_DELIVERY))
            ),
            "multi_store_inbox_available": bool(
                getattr(ctx,"team_role",None) is None and self.perms.allows(ctx,Feature.NEW_MESSAGES)
                and sum(row.status=="active" for row in connections)>=2
            ),
            "portfolio_coverage_available": bool(
                getattr(ctx, "team_role", None) is None and self.perms.allows(ctx, Feature.SALES_STATS)
            ),
            "catalog_saved_views_available": bool(
                getattr(ctx, "team_role", None) is None and active and active.status == "active"
                and getattr(active, "credentials_ref", None) and str(getattr(active, "playerok_account_id", None) or "").strip()
                and self.perms.allows(ctx, Feature.ITEMS_LIST)
            ),
            "onboarding_readiness": self._miniapp_onboarding_readiness(telegram_id, ctx),
            "subscription_timeline": self._miniapp_subscription_timeline(telegram_id, ctx, subscription, now),
            "key_lifecycle_available": bool(
                getattr(ctx, "team_role", None) is None and active
                and getattr(ctx.scope, "connection_id", None) == active.id
                and getattr(active, "status", None) in ("active", "auth_failed", "error")
                and getattr(active, "credentials_ref", None)
                and str(getattr(active, "playerok_account_id", None) or "").strip()
                and self.perms.allows(ctx, Feature.ITEMS_LIST)
            ),
            "support_snapshot_available": bool(
                getattr(ctx, "team_role", None) is None and active
                and getattr(ctx.scope, "connection_id", None) == active.id
                and getattr(active, "credentials_ref", None)
                and str(getattr(active, "playerok_account_id", None) or "").strip()
                and self.perms.allows(ctx, Feature.ITEMS_LIST)
            ),
            "sales": sales,
            "data_coverage": self._dashboard_data_coverage(telegram_id, ctx, active, settings, now),
            "sales_sync_state": sales_sync_state,
            "stats_visible": settings.get("stats_visible", True) is not False,
            "stats_timezone": str(settings.get("stats_timezone") or DEFAULT_STATS_TZ_NAME)[:64],
            # Историю кошелька показываем только тем, кому сервер разрешит её читать.
            "wallet_history_available": bool(
                not is_read_only_team_member and sales_ctx is not None
            ),
        }

    async def miniapp_item_organization(self, telegram_id: int) -> dict:
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.ITEMS_LIST)
        folders = await asyncio.to_thread(ctx.scope.item_organization_folders)
        favorites = await asyncio.to_thread(ctx.scope.item_organization_list, favorites_only=True, limit=100)
        return {"folders": folders, "favorites": favorites, "favorites_count": len(favorites)}

    async def miniapp_item_organization_save(self, telegram_id: int, item_id: str, payload: dict) -> dict:
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.ITEMS_LIST)
        item_key = str(item_id or "").strip()
        if not item_key or len(item_key) > 128 or any(ch.isspace() for ch in item_key):
            raise ValueError("Некорректный ID карточки.")
        if not isinstance(payload, dict) or set(payload) != {"name", "folder", "tags", "note", "favorite"}:
            raise ValueError("Некорректные данные организации карточки.")
        if item_key not in await asyncio.to_thread(ctx.scope.items_cache_known):
            raise ValueError("Карточка не найдена в кэше выбранного аккаунта. Обновите каталог.")
        name, folder, note, favorite, tags = (payload.get("name"), payload.get("folder"),
                                               payload.get("note"), payload.get("favorite"), payload.get("tags"))
        if not isinstance(name, str) or len(name) > 140:
            raise ValueError("Некорректное название карточки.")
        if not isinstance(folder, str) or len(folder) > 40:
            raise ValueError("Название папки — до 40 символов.")
        if not isinstance(note, str) or len(note) > 300:
            raise ValueError("Заметка — до 300 символов.")
        if not isinstance(favorite, bool) or not isinstance(tags, list) or len(tags) > 12:
            raise ValueError("Проверьте избранное и список тегов.")
        if any(not isinstance(tag, str) or len(tag.strip()) > 32 for tag in tags):
            raise ValueError("Каждый тег должен быть текстом до 32 символов.")
        saved = await asyncio.to_thread(ctx.scope.item_organization_save, item_key, name, folder.strip(),
                                        [tag.strip() for tag in tags if tag.strip()], note.strip(), favorite)
        await asyncio.to_thread(ctx.scope.log, "item_organization_save", "ok", f"item_id={item_key}")
        return {"item": saved, "message": "Организация карточки сохранена."}


    async def miniapp_card_review(self, telegram_id: int, item_id: str) -> dict:
        item_id = str(item_id or "").strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            raise ValueError("invalid_item_id")
        _ctx, _connection_id, client = await self._api(telegram_id, Feature.ITEMS_LIST)
        item = await client.get_item(item_id)
        if str((item or {}).get("id") or "") != item_id:
            raise ValueError("Карточка не найдена в активном аккаунте.")
        return review_card(item)

    async def miniapp_card_draft_preview(self, telegram_id: int, item_id: str, seller_facts: str) -> dict:
        item_id = str(item_id or "").strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            raise ValueError("invalid_item_id")
        ctx, connection_id, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
        item = await client.get_item(item_id)
        if str((item or {}).get("id") or "") != item_id:
            raise ValueError("Карточка не найдена в активном аккаунте.")
        draft = build_description_draft(str(item.get("description") or ""), seller_facts)
        compliance = review_playerok_text(draft, kind="listing")
        token = secrets.token_hex(12)
        now = self.repo.clock()
        self._miniapp_card_pending[token] = {
            "telegram_id": int(telegram_id), "user_id": int(ctx.user_id),
            "connection_id": int(connection_id), "item_id": item_id,
            "before": str(item.get("description") or ""), "draft": draft,
            "created_at": now.isoformat(),
        }
        # Keep a small bounded cache; expired previews are discarded, never resumed after restart.
        for old_token, pending in list(self._miniapp_card_pending.items()):
            try:
                if now - datetime.fromisoformat(pending["created_at"]) > timedelta(minutes=5):
                    self._miniapp_card_pending.pop(old_token, None)
            except (KeyError, TypeError, ValueError):
                self._miniapp_card_pending.pop(old_token, None)
        while len(self._miniapp_card_pending) > 100:
            self._miniapp_card_pending.pop(next(iter(self._miniapp_card_pending)))
        return {"confirmation_token": token, "item_id": item_id,
                "before_length": len(str(item.get("description") or "")),
                "draft": draft, "compliance": compliance, "expires_in_seconds": 300,
                "note": "Черновик собран только из текущего описания и фактов, введённых продавцом. Никакие характеристики не придуманы."}

    async def miniapp_card_draft_confirm(self, telegram_id: int, token: str) -> dict:
        token = str(token or "")
        if not re.fullmatch(r"[a-f0-9]{24}", token):
            raise ValueError("invalid_confirmation")
        pending = self._miniapp_card_pending.get(token)
        if not pending or int(pending.get("telegram_id", 0)) != int(telegram_id):
            raise ValueError("Предпросмотр истёк. Создайте его заново.")
        try:
            created = datetime.fromisoformat(pending["created_at"])
            if self.repo.clock() - created > timedelta(minutes=5):
                self._miniapp_card_pending.pop(token, None)
                raise ValueError("Предпросмотр истёк. Создайте его заново.")
            ctx, connection_id, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
            if ctx.user_id != pending["user_id"] or int(connection_id) != int(pending["connection_id"]):
                raise ValueError("Активный аккаунт изменился. Создайте предпросмотр заново.")
            item = await client.get_item(pending["item_id"])
            if str((item or {}).get("id") or "") != pending["item_id"]:
                raise ValueError("Карточка больше недоступна в активном аккаунте.")
            if str(item.get("description") or "") != pending["before"]:
                raise ValueError("Описание изменилось после предпросмотра. Сформируйте предпросмотр заново.")
            compliance = review_playerok_text(pending["draft"], kind="listing")
            if compliance["blocking"]:
                raise ValueError("Описание содержит сторонние контакты, ссылки или реквизиты. Удалите их перед подтверждением.")
            claimed = await asyncio.to_thread(ctx.scope.claim_event, "miniapp_card_draft", token)
            if not claimed:
                self._miniapp_card_pending.pop(token, None)
                return {"status": "duplicate", "message": "Подтверждение уже использовано."}
            try:
                await client.edit_item(pending["item_id"], {"description": pending["draft"]})
                verified = await client.get_item(pending["item_id"])
                if str((verified or {}).get("description") or "") != pending["draft"]:
                    await asyncio.to_thread(ctx.scope.log, "card_draft", "unknown", f"item={pending['item_id'][:64]}")
                    return {"status": "unknown", "message": "Playerok не подтвердил итоговое описание. Проверьте карточку перед повтором."}
            except asyncio.CancelledError:
                await asyncio.to_thread(ctx.scope.log, "card_draft", "unknown", f"item={pending['item_id'][:64]};cancelled")
                raise
            except Exception as error:
                await asyncio.to_thread(ctx.scope.log, "card_draft", "unknown", f"item={pending['item_id'][:64]};{type(error).__name__}")
                return {"status": "unknown", "message": "Исход изменения неизвестен. Проверьте карточку в Playerok; повторная отправка заблокирована."}
            await asyncio.to_thread(ctx.scope.log, "card_draft", "ok", f"item={pending['item_id'][:64]}")
            return {"status": "updated", "message": "Описание обновлено и проверено чтением Playerok."}
        finally:
            self._miniapp_card_pending.pop(token, None)

    async def miniapp_auto_reply_config(self, telegram_id: int) -> dict:
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.AUTOREPLY)
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        rules = await self.auto_replies.list_rules(ctx)
        return {"enabled": settings.get("auto_reply_enabled") is True,
                "buyer_reminder_enabled": settings.get("buyer_reminder_enabled") is True,
                "buyer_reminder_interval_minutes": settings.get("buyer_reminder_interval_minutes", 1440),
                "buyer_reminder_text": str(settings.get("buyer_reminder_text") or "")[:1500],
                "rules": [{"index": index, "contains": row["contains"], "reply": row["reply"],
                           "match_type": row.get("match_type", "contains"), "enabled": row.get("enabled") is not False}
                          for index, row in enumerate(rules, 1)],
                "paid_reply_enabled": settings.get("paid_reply_enabled") is True,
                "paid_reply_text": str(settings.get("paid_reply_text") or "")[:1500],
                "event_replies": settings.get("deal_event_replies") if isinstance(settings.get("deal_event_replies"), dict) else {}}

    async def miniapp_auto_reply_add(self, telegram_id: int, contains: str, reply: str, match_type: str = "contains") -> dict:
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.AUTOREPLY)
        index = await self.auto_replies.add_rule(ctx, contains, reply, match_type)
        return {"success": True, "index": index}

    async def miniapp_auto_reply_toggle(self, telegram_id: int, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            raise ValueError("invalid_enabled")
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.AUTOREPLY)
        await self.auto_replies.set_enabled(ctx, enabled)
        return {"enabled": enabled}

    async def miniapp_auto_reply_rule_toggle(self, telegram_id: int, index: int, enabled: bool) -> dict:
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.AUTOREPLY)
        changed = await self.auto_replies.set_rule_enabled(ctx, index, enabled)
        if not changed:
            raise ValueError("Правило не найдено.")
        return {"success": True, "index": index, "enabled": enabled}

    async def miniapp_auto_reply_remove(self, telegram_id: int, index: int) -> dict:
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.AUTOREPLY)
        changed = await self.auto_replies.remove_rule(ctx, index)
        if not changed:
            raise ValueError("Правило не найдено.")
        return {"success": True, "index": index}

    async def miniapp_auto_reply_settings(self, telegram_id: int, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) - {"paid_reply_text", "paid_reply_enabled", "event_replies",
                                                               "buyer_reminder_enabled", "buyer_reminder_interval_minutes",
                                                               "buyer_reminder_text"}:
            raise ValueError("invalid_auto_reply_settings")
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.AUTOREPLY)
        if "paid_reply_text" in payload:
            await self.auto_replies.set_paid_reply(ctx, payload["paid_reply_text"])
        if "paid_reply_enabled" in payload:
            if not isinstance(payload["paid_reply_enabled"], bool):
                raise ValueError("invalid_paid_reply_enabled")
            await self.auto_replies.set_paid_reply_enabled(ctx, payload["paid_reply_enabled"])
        reminder_patch = {}
        if "buyer_reminder_enabled" in payload:
            if not isinstance(payload["buyer_reminder_enabled"], bool):
                raise ValueError("invalid_buyer_reminder_enabled")
            reminder_patch["buyer_reminder_enabled"] = payload["buyer_reminder_enabled"]
        if "buyer_reminder_interval_minutes" in payload:
            interval = payload["buyer_reminder_interval_minutes"]
            if isinstance(interval, bool) or not isinstance(interval, int) or not 5 <= interval <= 10080:
                raise ValueError("Интервал напоминания должен быть от 5 минут до 7 дней.")
            reminder_patch["buyer_reminder_interval_minutes"] = interval
        if "buyer_reminder_text" in payload:
            reminder_text = str(payload["buyer_reminder_text"] or "").strip()
            if len(reminder_text) > 1500:
                raise ValueError("Текст напоминания не должен превышать 1500 символов.")
            reminder_patch["buyer_reminder_text"] = reminder_text
        if reminder_patch:
            await asyncio.to_thread(ctx.scope.update_settings, reminder_patch)
            await asyncio.to_thread(ctx.scope.log, "buyer_reminder_settings", "ok",
                                    f"enabled={reminder_patch.get('buyer_reminder_enabled', 'unchanged')};"
                                    f"interval={reminder_patch.get('buyer_reminder_interval_minutes', 'unchanged')}")
        if "event_replies" in payload:
            event_replies = payload["event_replies"]
            if not isinstance(event_replies, dict) or set(event_replies) - {"sent", "confirmed", "refund", "failed", "review_1", "review_2", "review_3", "review_4", "review_5"}:
                raise ValueError("invalid_event_replies")
            for event, config in event_replies.items():
                if not isinstance(config, dict) or set(config) - {"text", "enabled"}:
                    raise ValueError("invalid_event_reply")
                await self.auto_replies.set_event_reply(ctx, event, config.get("text", ""), config.get("enabled", False))
        return {"success": True}


    async def miniapp_compliance_review(self, telegram_id: int, *, kind: str, text: str) -> dict:
        if kind not in {"listing", "message"} or not isinstance(text, str) or len(text) > 12000:
            raise ValueError("invalid_compliance_review")
        feature = Feature.ITEMS_LIST if kind == "listing" else Feature.NEW_MESSAGES
        await asyncio.to_thread(self.perms.authorize, telegram_id, feature)
        return review_playerok_text(text, kind=kind)

    async def miniapp_premium_estimate(self, telegram_id: int, payload: dict) -> dict:
        await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.SALES_STATS)
        allowed = {"price", "commission_percent", "cost_price", "premium_enabled",
                   "keep_in_sale_sales", "boost_count", "withdrawal_fee_percent"}
        if not isinstance(payload, dict) or set(payload) - allowed or not {"price", "commission_percent", "cost_price"} <= set(payload):
            raise ValueError("invalid_premium_estimate")
        for key in ("price", "commission_percent", "cost_price", "keep_in_sale_sales", "boost_count"):
            if key in payload and (isinstance(payload[key], bool) or not isinstance(payload[key], int)):
                raise ValueError("invalid_premium_estimate")
        if "premium_enabled" in payload and not isinstance(payload["premium_enabled"], bool):
            raise ValueError("invalid_premium_estimate")
        if "withdrawal_fee_percent" in payload and (
                isinstance(payload["withdrawal_fee_percent"], bool) or
                not isinstance(payload["withdrawal_fee_percent"], (int, float))):
            raise ValueError("invalid_premium_estimate")
        return estimate_premium_economics(
            price=payload["price"], commission_percent=payload["commission_percent"],
            cost_price=payload["cost_price"], premium_enabled=payload.get("premium_enabled", True),
            keep_in_sale_sales=payload.get("keep_in_sale_sales", 1),
            boost_count=payload.get("boost_count", 0),
            withdrawal_fee_percent=payload.get("withdrawal_fee_percent", 0),
        )

    async def miniapp_sales_heatmap(self, telegram_id: int, days: int | None = 30) -> dict:
        if days is not None and days not in {7, 30, 90}:
            raise ValueError("invalid_period")
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.SALES_STATS)
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        timezone_name = str(settings.get("stats_timezone") or DEFAULT_STATS_TZ_NAME)[:64]
        if settings.get("stats_visible", True) is False:
            return {"available": False, "days": days, "sales_count": None, "hours": [], "weekdays": [],
                    "timezone": timezone_name, "note": "Статистика продаж скрыта в настройках аккаунта."}
        now = self.repo.clock()
        start = "0001-01-01T00:00:00Z" if days is None else iso(now - timedelta(days=days))
        end = iso(now + timedelta(seconds=1))
        # Для графика нужны только даты подтверждённых продаж, не полные строки сделок.
        time_reader = getattr(ctx.scope, "confirmed_sale_times", None)
        if callable(time_reader):
            times = await asyncio.to_thread(time_reader, start, end)
            confirmed = [{"success_at": row["success_at"] if isinstance(row, dict) else row}
                         for row in times]
        else:  # совместимость с тестовыми/старыми Scope
            rows = await asyncio.to_thread(ctx.scope.list_deal_financial_rows, start, end)
            confirmed = [row for row in rows if row.get("success_at")]
        return {**build_sales_heatmap(confirmed, now=now, days=days, timezone_name=timezone_name), "available": True}

    async def miniapp_business_risks(self, telegram_id: int, connection_id: int) -> dict:
        """Owner-only observed-evidence inbox; never changes operations or calls Playerok."""
        if type(connection_id) is not int or not 1 <= connection_id < 2**63:
            raise ValueError("invalid_connection_id")
        from modules.business_risk import observed_negative_sales
        from modules.sku_economics import MAX_SOURCE_ROWS

        def binding(feature):
            ctx = self.perms.authorize(telegram_id, feature, audit=False)
            if (ctx.team_role is not None or ctx.telegram_id != telegram_id
                    or ctx.scope.user_id != ctx.user_id or ctx.scope.connection_id != connection_id):
                raise AccessDenied("risk_scope_changed", "Выберите подтверждённый собственный магазин.")
            settings = ctx.scope.get_settings()
            selected = settings.get("active_connection_id")
            if selected is None:
                connections = ctx.scope.list_connections()
                if len(connections) != 1 or connections[0].id != connection_id:
                    raise AccessDenied("risk_scope_changed", "Выберите подтверждённый собственный магазин.")
            elif type(selected) is not int or selected != connection_id:
                raise AccessDenied("risk_scope_changed", "Выберите подтверждённый собственный магазин.")
            shop = ctx.scope.get_connection(connection_id)
            if (shop is None or shop.id != connection_id or shop.user_id != ctx.user_id
                    or shop.status != "active" or not isinstance(shop.credentials_ref, str)
                    or not shop.credentials_ref.strip() or shop.credentials_ref != shop.credentials_ref.strip()
                    or not isinstance(shop.playerok_account_id, str) or not shop.playerok_account_id
                    or shop.playerok_account_id != shop.playerok_account_id.strip()
                    or settings.get("stats_visible", True) is False):
                raise AccessDenied("risk_scope_changed", "Выберите подтверждённый собственный магазин.")
            return ctx, shop, (ctx.user_id, ctx.telegram_id, ctx.team_role, ctx.plan, ctx.enabled_features,
                              connection_id, shop.playerok_account_id, shop.credentials_ref)

        def read():
            base, shop, original = binding(Feature.SALES_STATS)

            def current():
                _, _, latest = binding(Feature.SALES_STATS)
                if latest != original:
                    raise AccessDenied("risk_scope_changed", "Магазин или права изменились. Повторите запрос.")

            def grant(feature):
                current()
                try:
                    ctx, _, latest = binding(feature)
                except AccessDenied as error:
                    if error.code not in {"no_subscription", "plan_too_low", "feature_disabled", "feature_not_enabled"}:
                        raise
                    return None
                if latest != original:
                    raise AccessDenied("risk_scope_changed", "Магазин или права изменились. Повторите запрос.")
                return ctx

            now = self.repo.clock()
            start, end = iso(now - timedelta(days=30)), iso(now)
            financial_ctx = grant(Feature.PROFIT)
            stock_ctx = grant(Feature.AUTO_DELIVERY)
            financial = {"status": "not_available"}
            if financial_ctx is not None:
                granted = grant(Feature.PROFIT)
                if granted is None:
                    raise AccessDenied("risk_scope_changed", "Магазин или права изменились. Повторите запрос.")
                try:
                    rows = granted.scope.sku_period_rows(start, end, MAX_SOURCE_ROWS + 1)
                    financial = observed_negative_sales(rows, start, end)
                except Exception as error:  # never present a read error as absence of loss
                    log.warning("business risk financial read: %s", type(error).__name__)
                    financial = {"status": "unavailable"}
                current()
            stock = {"status": "not_available"}
            if stock_ctx is not None:
                # Recheck before reading inventory (features may have changed after the financial read).
                granted = grant(Feature.AUTO_DELIVERY)
                if granted is None:
                    raise AccessDenied("risk_scope_changed", "Магазин или права изменились. Повторите запрос.")
                try:
                    stock = granted.scope.business_risk_paid_pools(shop.playerok_account_id)
                except Exception as error:
                    log.warning("business risk stock read: %s", type(error).__name__)
                    stock = {"status": "unavailable"}
                current()
            if ((grant(Feature.PROFIT) is not None) != (financial_ctx is not None)
                    or (grant(Feature.AUTO_DELIVERY) is not None) != (stock_ctx is not None)):
                raise AccessDenied("risk_scope_changed", "Магазин или права изменились. Повторите запрос.")
            current()
            return {"version": 1, "connection_id": connection_id, "read_only": True,
                    "coverage": "local_observations_only", "as_of": end, "period_start": start,
                    "period_end": end, "currency": "RUB", "financial": financial, "inventory": stock}

        return await asyncio.to_thread(read)

    async def miniapp_observed_deal_worklist(self, telegram_id: int, connection_id: int) -> dict:
        """Owner-only read of this store's saved active statuses, not an SLA calculator."""
        if type(connection_id) is not int or not 1 <= connection_id < 2**63:
            raise ValueError("invalid_connection_id")

        def scope():
            ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS, audit=False)
            if ctx.team_role is not None:
                raise AccessDenied("team_store_grant_required", "Очередь пока доступна только владельцу магазина.")
            ctx = ctx.for_connection(connection_id)
            connection = ctx.scope.get_connection(connection_id)
            if (connection is None or connection.user_id != ctx.user_id or connection.status != "active"
                    or not connection.credentials_ref or not str(connection.playerok_account_id or "").strip()):
                raise AccessDenied("store_unverified", "Требуется проверенный магазин.")
            return ctx, connection

        ctx, connection = await asyncio.to_thread(scope)
        data = await asyncio.to_thread(ctx.scope.observed_deal_worklist)
        current, current_connection = await asyncio.to_thread(scope)
        if ((current.user_id, current.telegram_id, current.team_role, current.scope.connection_id)
                != (ctx.user_id, ctx.telegram_id, ctx.team_role, connection_id)
                or current_connection.playerok_account_id != connection.playerok_account_id
                or current_connection.credentials_ref != connection.credentials_ref):
            raise AccessDenied("store_changed", "Магазин изменился. Повторите запрос.")
        return {"version": 1, "connection_id": connection_id, "read_only": True, **data}

    async def miniapp_deal_evidence(self, telegram_id: int, connection_id: int, deal_id: str) -> dict:
        """Owner chooses exact local record and manually reviews copyable observations."""
        from modules.deal_evidence import STATUSES, local_deal_evidence, valid_deal_reference
        if type(connection_id) is not int or not 1 <= connection_id < 2**63 or not valid_deal_reference(deal_id):
            raise ValueError("invalid_deal_evidence")

        def binding():
            ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS, audit=False)
            store = ctx.scope.get_connection(connection_id)
            if (ctx.team_role is not None or ctx.telegram_id != telegram_id
                    or ctx.scope.user_id != ctx.user_id or ctx.scope.connection_id != connection_id
                    or store is None or store.id != connection_id or store.user_id != ctx.user_id
                    or store.status != "active" or not store.credentials_ref or not store.credentials_ref.strip()
                    or not store.playerok_account_id or store.playerok_account_id != store.playerok_account_id.strip()):
                raise AccessDenied("evidence_scope_changed", "Выберите подтверждённый собственный магазин.")
            return ctx, (ctx.user_id, ctx.telegram_id, ctx.plan, ctx.team_role, connection_id,
                         store.playerok_account_id, store.credentials_ref)

        def read():
            ctx, original = binding()
            row = ctx.scope.observed_deal_evidence(deal_id)
            _, latest = binding()
            if original != latest or row is None:
                raise AccessDenied("evidence_unavailable", "Запись не найдена в выбранном магазине или доступ изменился.")
            status = row.get("status")
            observed_status = status if isinstance(status, str) and status in STATUSES else "UNKNOWN"
            return {"version": 1, "connection_id": connection_id, "deal_id": deal_id, "read_only": True,
                    "observed_status": observed_status, "text": local_deal_evidence(deal_id, row, self.repo.clock())}
        return await asyncio.to_thread(read)

    async def miniapp_deal_deadlines(self, telegram_id: int) -> dict:
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.SALES_STATS)
        rows = await asyncio.to_thread(ctx.scope.deadline_deals, 200)
        return build_deadline_snapshot(rows, now=self.repo.clock())


    async def miniapp_review_quality(self, telegram_id: int, connection_id: int) -> dict:
        """Owner-only, exact current shop, local review metadata only."""
        if type(connection_id) is not int or not 1 <= connection_id < 2**63:
            raise ValueError("invalid_connection_id")

        def current():
            ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS, audit=False)
            if (ctx.team_role is not None or ctx.telegram_id != telegram_id
                    or ctx.scope.user_id != ctx.user_id or ctx.scope.connection_id != connection_id):
                raise PermissionError()
            shop = ctx.scope.get_connection(connection_id)
            if (not shop or shop.id != connection_id or shop.user_id != ctx.user_id
                    or shop.status != "active" or not shop.credentials_ref or not shop.credentials_ref.strip()
                    or not shop.playerok_account_id or shop.playerok_account_id != shop.playerok_account_id.strip()
                    or ctx.scope.get_settings().get("stats_visible", True) is False):
                raise PermissionError()
            return ctx, shop

        def snapshot():
            ctx, shop = current()
            # Two equal calendar windows, excluding the incomplete current UTC day.
            end = self.repo.clock().astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            rows = ctx.scope.seller_review_quality_rows(shop.playerok_account_id)
            data = observed_quality(rows, iso(end - timedelta(days=60)), iso(end - timedelta(days=30)), iso(end))
            latest, current_shop = current()
            if (latest.user_id, latest.telegram_id, latest.team_role, latest.scope.connection_id,
                    current_shop.playerok_account_id, current_shop.credentials_ref) != (
                    ctx.user_id, ctx.telegram_id, ctx.team_role, ctx.scope.connection_id,
                    shop.playerok_account_id, shop.credentials_ref):
                raise PermissionError()
            return {"connection_id": connection_id, "read_only": True, **data}

        return await asyncio.to_thread(snapshot)

    def _calendar_context(self, telegram_id: int, connection_id: int):
        if type(connection_id) is not int or not 1 <= connection_id < 2**63:
            raise ValueError("invalid_connection_id")
        ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS, audit=False)
        shop = ctx.scope.get_connection(connection_id)
        if (ctx.team_role is not None or ctx.telegram_id != telegram_id or ctx.scope.user_id != ctx.user_id
                or ctx.scope.connection_id != connection_id or not shop or shop.id != connection_id
                or shop.user_id != ctx.user_id or shop.status != "active"
                or not shop.credentials_ref or not shop.credentials_ref.strip()
                or not shop.playerok_account_id or shop.playerok_account_id != shop.playerok_account_id.strip()):
            raise PermissionError()
        return ctx, {"user_id": ctx.user_id, "actor": ctx.telegram_id, "connection_id": connection_id,
                     "account_id": shop.playerok_account_id, "credentials_ref": shop.credentials_ref,
                     "plan": ctx.plan.value if ctx.plan else None, "service_owner": ctx.is_owner}

    def _calendar_snapshot_stamp(self, binding: dict) -> str:
        # An opaque equality stamp only. It grants no access; both admission
        # and the write transaction reauthorize the current context.
        payload = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
        key = hmac.new(self.config.license_pepper.encode(), b"tg-bot-calendar-snapshot-v1", hashlib.sha256).digest()
        return hmac.new(key, payload, hashlib.sha256).hexdigest()

    async def miniapp_seller_calendar(self, telegram_id: int, connection_id: int) -> dict:
        def snapshot():
            ctx, binding = self._calendar_context(telegram_id, connection_id)
            rows = ctx.scope.seller_calendar_rows(binding)
            _, current = self._calendar_context(telegram_id, connection_id)
            if current != binding:
                raise PermissionError()
            ctx.scope.seller_calendar_validate_binding(binding)
            return {"connection_id": connection_id, "snapshot_stamp": self._calendar_snapshot_stamp(binding), **calendar_brief(
                rows, self.repo.clock().astimezone(timezone.utc).date())}
        return await asyncio.to_thread(snapshot)

    async def miniapp_seller_calendar_set(self, telegram_id: int, connection_id: int, payload: dict) -> dict:
        if (not isinstance(payload, dict) or set(payload) != {"slot", "revision", "event", "snapshot_stamp"}
                or not isinstance(payload["snapshot_stamp"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", payload["snapshot_stamp"])):
            raise ValueError("invalid_calendar_entry")

        def save():
            ctx, binding = self._calendar_context(telegram_id, connection_id)
            stamp = self._calendar_snapshot_stamp(binding)
            if not hmac.compare_digest(stamp, payload["snapshot_stamp"]):
                raise PermissionError()
            # The repository rechecks exact store/account/ref, selection, owner
            # and grant inside the transaction before committing local data.
            rows = ctx.scope.seller_calendar_set(binding, payload["slot"], payload["revision"], payload["event"])
            _, current = self._calendar_context(telegram_id, connection_id)
            if current != binding:
                raise PermissionError()
            ctx.scope.seller_calendar_validate_binding(binding)
            return {"connection_id": connection_id, "snapshot_stamp": stamp, **calendar_brief(
                rows, self.repo.clock().astimezone(timezone.utc).date())}
        return await asyncio.to_thread(save)

    def _sku_journal_context(self, telegram_id: int, connection_id: int):
        ctx, binding = self._calendar_context(telegram_id, connection_id)
        catalog = self.perms.authorize(telegram_id, Feature.ITEMS_LIST, audit=False)
        if (catalog.user_id, catalog.telegram_id, catalog.team_role, catalog.scope.user_id,
                catalog.scope.connection_id, catalog.plan, catalog.is_owner) != (
                ctx.user_id, ctx.telegram_id, ctx.team_role, ctx.scope.user_id,
                ctx.scope.connection_id, ctx.plan, ctx.is_owner):
            raise PermissionError()
        shop = ctx.scope.get_connection(connection_id)
        if (shop is None or shop.status != "active" or shop.playerok_account_id != binding["account_id"]
                or shop.credentials_ref != binding["credentials_ref"]):
            raise PermissionError()
        binding["connection_updated_at"] = shop.updated_at
        return ctx, binding

    def _sku_journal_stamp(self, binding):
        payload = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
        key = hmac.new(self.config.license_pepper.encode(), b"tg-bot-sku-review-journal-v1", hashlib.sha256).digest()
        return hmac.new(key, payload, hashlib.sha256).hexdigest()

    async def miniapp_sku_journal(self, telegram_id: int, connection_id: int) -> dict:
        def snapshot():
            ctx, binding = self._sku_journal_context(telegram_id, connection_id)
            rows = ctx.scope.sku_journal_rows(binding)
            _, current = self._sku_journal_context(telegram_id, connection_id)
            if current != binding:
                raise PermissionError()
            ctx.scope.sku_journal_validate_binding(binding)
            return {"connection_id":connection_id,"snapshot_stamp":self._sku_journal_stamp(binding),
                    "today_utc":self.repo.clock().astimezone(timezone.utc).date().isoformat(),
                    "coverage":"local_observations_unknown","slots":rows}
        return await asyncio.to_thread(snapshot)

    async def miniapp_sku_journal_set(self, telegram_id: int, connection_id: int, payload: dict) -> dict:
        if (not isinstance(payload, dict) or set(payload)!={"slot","revision","operation","entry","snapshot_stamp"}
                or not isinstance(payload["snapshot_stamp"],str)
                or not re.fullmatch(r"[0-9a-f]{64}",payload["snapshot_stamp"])):
            raise ValueError("invalid_sku_review_entry")
        def save():
            ctx,binding=self._sku_journal_context(telegram_id,connection_id)
            stamp=self._sku_journal_stamp(binding)
            if not hmac.compare_digest(stamp,payload["snapshot_stamp"]):
                raise PermissionError()
            rows=ctx.scope.sku_journal_set(binding,payload["slot"],payload["revision"],payload["operation"],payload["entry"])
            _,current=self._sku_journal_context(telegram_id,connection_id)
            if current!=binding:
                raise PermissionError()
            ctx.scope.sku_journal_validate_binding(binding)
            return {"connection_id":connection_id,"snapshot_stamp":stamp,
                    "today_utc":self.repo.clock().astimezone(timezone.utc).date().isoformat(),
                    "coverage":"local_observations_unknown","slots":rows}
        return await asyncio.to_thread(save)

    async def miniapp_seller_reviews(self, telegram_id: int, cursor: str | None = None) -> dict:
        if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 512):
            raise ValueError("invalid_review_cursor")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.SALES_STATS)

        async def local_page(offset: int, warning: str) -> dict:
            list_stored = getattr(ctx.scope, "list_seller_reviews", None)
            count_reader = getattr(ctx.scope, "seller_review_count", None)
            stored_total = await asyncio.to_thread(count_reader) if callable(count_reader) else 0
            stored = await asyncio.to_thread(list_stored, 24, offset) if callable(list_stored) else []
            settings_reader = getattr(ctx.scope, "get_settings", None)
            settings = await asyncio.to_thread(settings_reader) if callable(settings_reader) else {}
            cache_only = False
            cached_total = None
            if not stored and offset == 0 and isinstance(settings, dict):
                cached = settings.get("seller_reviews_cache")
                if isinstance(cached, dict) and isinstance(cached.get("items"), list):
                    stored = cached["items"][:24]
                    # A settings snapshot contains only one page; never advertise
                    # another local page unless the SQLite review table has it.
                    stored_total = len(stored)
                    cached_total = cached.get("total")
                    cache_only = True
            if not stored:
                raise ClientTransientError("Нет сохранённых отзывов для показа.")
            page_size = len(stored)
            stored = [row for row in stored if row.get("status", "APPROVED") == "APPROVED"]
            ratings: list[float] = []
            for row in stored:
                try:
                    rating = float(row.get("rating"))
                    if 1 <= rating <= 5:
                        ratings.append(rating)
                except (TypeError, ValueError):
                    pass
            next_offset = offset + page_size
            total = (int(cached_total) if cache_only and cached_total is not None
                     else max(int(stored_total or 0), next_offset))
            more = (not cache_only) and next_offset < total
            sync_reader = getattr(ctx.scope, "seller_review_sync_status", None)
            sync = await asyncio.to_thread(sync_reader) if callable(sync_reader) else None
            return {
                "items": stored, "has_next": more,
                "end_cursor": f"local-cache:{next_offset}" if more else None,
                "total": total,
                "average_rating_page": round(sum(ratings) / len(ratings), 2) if ratings else None,
                "rating_count_page": len(ratings), "invalid_rating_count": 0,
                "stale": True, "sync_status": sync, "warning": warning,
            }

        if cursor and cursor.startswith("local-cache:"):
            raw_offset = cursor.partition(":")[2]
            if not raw_offset.isdigit() or int(raw_offset) > 1_000_000:
                raise ValueError("invalid_review_cursor")
            return await local_page(int(raw_offset), "Playerok временно недоступен. Показаны сохранённые отзывы.")

        try:
            page = await client.list_my_reviews(cursor=cursor, first=24)
        except (ClientAuthError, ClientForbidden, ClientRateLimited):
            raise
        except Exception:
            if cursor is None:
                try:
                    return await local_page(0, "Playerok временно недоступен. Показаны сохранённые отзывы.")
                except ClientTransientError:
                    pass
                settings_reader = getattr(ctx.scope, "get_settings", None)
                settings = await asyncio.to_thread(settings_reader) if callable(settings_reader) else {}
                cached = settings.get("seller_reviews_cache") if isinstance(settings, dict) else None
                if isinstance(cached, dict) and isinstance(cached.get("items"), list):
                    return {**cached, "stale": True,
                            "warning": "Playerok временно недоступен. Показаны последние успешно загруженные отзывы."}
            raise
        page_data = page if isinstance(page, dict) else {}
        raw_items = page_data.get("items")
        safe_items: list[dict[str, Any]] = []
        ratings: list[float] = []
        invalid_ratings = 0
        for raw in raw_items if isinstance(raw_items, (list, tuple)) else ():
            if not isinstance(raw, dict):
                continue
            row = dict(raw)
            rating_raw = row.get("rating") if row.get("status", "APPROVED") == "APPROVED" else None
            if rating_raw is not None:
                try:
                    rating_value = Decimal(str(rating_raw))
                except (InvalidOperation, TypeError, ValueError):
                    rating_value = Decimal("NaN")
                if rating_value.is_finite() and Decimal("1") <= rating_value <= Decimal("5"):
                    row["rating"] = float(rating_value)
                    ratings.append(float(rating_value))
                else:
                    row["rating"] = None
                    invalid_ratings += 1
            safe_items.append(row)
        review_writer = getattr(ctx.scope, "upsert_seller_reviews", None)
        if callable(review_writer):
            await asyncio.to_thread(review_writer, safe_items)
        page_size = len(safe_items)
        safe_items = [row for row in safe_items if row.get("status", "APPROVED") == "APPROVED"]
        count_reader = getattr(ctx.scope, "seller_review_count", None)
        stored_count = await asyncio.to_thread(count_reader) if callable(count_reader) else len(safe_items)
        raw_total = page_data.get("total")
        try:
            total_count = max(0, int(raw_total)) if raw_total is not None else None
        except (TypeError, ValueError, OverflowError):
            total_count = None
        end_cursor = page_data.get("end_cursor")
        cursor_returned = isinstance(end_cursor, str) and bool(end_cursor) and len(end_cursor) <= 512
        cursor_is_usable = cursor_returned and end_cursor != cursor
        if cursor_returned and end_cursor == cursor and page_size >= 24:
            raise ClientTransientError("Playerok не продвинул курсор отзывов.")
        reported_more = bool(total_count is not None and stored_count < total_count and cursor_is_usable)
        # Full page + a new cursor is evidence of continuation even when an API
        # version omits totalCount and incorrectly clears hasNextPage.
        full_page_with_cursor = page_size >= 24 and cursor_is_usable
        has_next = (bool(page_data.get("has_next") and cursor_is_usable)
                    or reported_more or full_page_with_cursor)

        if cursor is None:
            sync_reader = getattr(ctx.scope, "seller_review_sync_status", None)
            sync_state = await asyncio.to_thread(sync_reader) if callable(sync_reader) else None
            # A completed local sync is the complete history we have already
            # collected. Prefer it when the upstream first page stops early.
            if (isinstance(sync_state, dict) and sync_state.get("synced_at")
                    and sync_state.get("partial") is not True
                    and int(stored_count or 0) > page_size
                    and not has_next):
                return await local_page(
                    0, "Playerok завершил пагинацию раньше полной истории. Показаны все сохранённые отзывы."
                )
            if total_count is not None and stored_count < total_count and not cursor_is_usable:
                try:
                    return await local_page(
                        0, "Playerok сообщил о дополнительных отзывах, но не вернул следующий курсор. Показаны сохранённые записи."
                    )
                except ClientTransientError:
                    raise ClientTransientError(
                        "Playerok сообщил о дополнительных отзывах, но не вернул следующий курсор."
                    )
        # Не помечаем синхронизацию завершённой, если API сообщил о следующих
        # страницах (в том числе по totalCount, даже при hasNextPage=False).
        # Финальный timestamp ставится только когда подтверждено, что все отзывы
        # уже сохранены; иначе следующий цикл должен продолжить догрузку.
        if not has_next and (total_count is None or int(stored_count or 0) >= total_count):
            repo_now = getattr(getattr(self, "repo", None), "now_iso", None)
            synced_at = repo_now() if callable(repo_now) else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            update_settings = getattr(ctx.scope, "update_settings", None)
            if callable(update_settings):
                await asyncio.to_thread(update_settings, {
                    "seller_review_sync_at": synced_at,
                    "seller_review_sync_cursor": None,
                    "seller_review_sync_partial": False,
                    "seller_review_sync_error": None,
                })
        elif total_count is not None and stored_count < total_count and not cursor_is_usable:
            raise ClientTransientError("Playerok сообщил о дополнительных отзывах, но не продвинул курсор.")
        sync_reader = getattr(ctx.scope, "seller_review_sync_status", None)
        sync = await asyncio.to_thread(sync_reader) if callable(sync_reader) else None
        result = {"items": safe_items, "has_next": has_next,
                  "end_cursor": end_cursor if has_next else None, "total": total_count,
                  "average_rating_page": round(sum(ratings) / len(ratings), 2) if ratings else None,
                  "rating_count_page": len(ratings), "invalid_rating_count": invalid_ratings,
                  "stale": False, "sync_status": sync}
        # SQLite already holds full review text. Duplicating it in settings
        # can exceed the shared settings size limit on a single page.
        if cursor is None and not callable(review_writer):
            await asyncio.to_thread(ctx.scope.update_settings, {"seller_reviews_cache": result})
        return result


    async def miniapp_promotion_options(self, telegram_id: int, item_id: str) -> dict:
        item_id = str(item_id or "").strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            raise ValueError("invalid_item_id")
        _ctx, _connection_id, client = await self._api(telegram_id, Feature.ITEMS_LIST)
        return await client.get_promotion_options(item_id)


    async def miniapp_deal_problem_templates(self, telegram_id: int, deal_id: str) -> dict:
        deal_id = str(deal_id or "").strip()
        if not deal_id or len(deal_id) > 128 or any(ch.isspace() for ch in deal_id):
            raise ValueError("invalid_deal_id")
        _ctx, _connection_id, client = await self._api(telegram_id, Feature.RECONCILE)
        return await client.list_deal_problem_templates(deal_id)

    async def miniapp_report_deal_problem(
        self, telegram_id: int, deal_id: str, description: str, problem_type_id: str, request_id: str,
    ) -> dict:
        deal_id = str(deal_id or "").strip()
        description = str(description or "").strip()
        problem_type_id = str(problem_type_id or "").strip()
        request_id = str(request_id or "").strip()
        if (not deal_id or len(deal_id) > 128 or any(ch.isspace() for ch in deal_id)
                or not problem_type_id or len(problem_type_id) > 128
                or not 10 <= len(description) <= 2000
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", request_id)):
            raise ValueError("invalid_deal_problem")
        ctx, connection_id, client = await self._api(telegram_id, Feature.RECONCILE)
        # Повторно валидируем сделку и актуальный шаблон до резервирования request_id.
        page = await client.list_deal_problem_templates(deal_id)
        if not any(row.get("id") == problem_type_id for row in page.get("items", [])):
            raise ValueError("Выбранный тип обращения устарел. Обновите список.")
        claimed = await asyncio.to_thread(ctx.scope.claim_event, "miniapp_deal_problem", request_id)
        if not claimed:
            return {"status": "duplicate", "message": "Этот запрос уже отправлялся. Проверьте историю сделки перед повтором."}
        try:
            result = await client.report_deal_problem(deal_id, description, problem_type_id)
        except ClientNotSent as error:
            await asyncio.to_thread(ctx.scope.log, "miniapp_deal_problem", "not_sent",
                                    f"connection={connection_id};deal={deal_id};{type(error).__name__}")
            raise
        except ClientValidationError as error:
            await asyncio.to_thread(ctx.scope.log, "miniapp_deal_problem", "rejected",
                                    f"connection={connection_id};deal={deal_id};{type(error).__name__}")
            raise
        except Exception as error:  # noqa: BLE001 — обращение могло быть принято; повторять нельзя
            await asyncio.to_thread(ctx.scope.log, "miniapp_deal_problem", "unknown",
                                    f"connection={connection_id};deal={deal_id};{type(error).__name__}")
            return {"status": "unknown", "message": "Исход обращения не подтверждён. Проверьте сделку в Playerok; автоматического повтора нет."}
        status = str(result.get("status") or "unknown")
        await asyncio.to_thread(ctx.scope.log, "miniapp_deal_problem", status,
                                f"connection={connection_id};deal={deal_id}")
        if status == "submitted":
            return {"status": status, "message": "Обращение отправлено в Playerok."}
        return {"status": "unknown", "message": "Playerok не подтвердил создание обращения. Проверьте сделку перед повтором."}

    async def miniapp_promotion_preview(
        self, telegram_id: int, item_id: str, priority_status_id: str,
    ) -> dict:
        """One-shot server preview for a paid single-card promotion (no charge yet)."""
        item_id = str(item_id or "").strip()
        priority_status_id = str(priority_status_id or "").strip()
        if (not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id)
                or not priority_status_id or len(priority_status_id) > 128
                or any(ch.isspace() for ch in priority_status_id)):
            raise ValueError("invalid_promotion_preview")
        ctx, connection_id, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
        item = await client.get_item(item_id)
        if str(item.get("status") or "").upper() != "APPROVED":
            raise ValueError("Продвигать можно только опубликованную карточку.")
        page = await client.get_promotion_options(item_id)
        option = next((row for row in page.get("options", []) if row.get("id") == priority_status_id), None)
        if option is None:
            raise ValueError("Тариф изменился. Обновите варианты продвижения.")
        try:
            price = Decimal(str(option.get("price") or "0"))
            balance = await client.get_balance()
            available = Decimal(str(balance.get("available") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("Не удалось проверить стоимость и доступный баланс.") from None
        if option.get("is_free") or not price.is_finite() or price <= 0 or price > Decimal("1000000000000"):
            raise ValueError("Этот статус бесплатный и не требует покупки.")
        if not available.is_finite() or available < price:
            raise ValueError("Недостаточно доступного баланса Playerok.")
        now = time.monotonic()
        for old_token, old in list(self._miniapp_promotion_pending.items()):
            if old.get("expires", 0) <= now or old.get("telegram_id") == int(telegram_id):
                self._miniapp_promotion_pending.pop(old_token, None)
        token = secrets.token_hex(16)
        self._miniapp_promotion_pending[token] = {
            "telegram_id": int(telegram_id), "user_id": int(ctx.user_id),
            "connection_id": int(connection_id), "item_id": item_id,
            "priority_status_id": priority_status_id, "price": format(price, "f"),
            "expires": now + 300,
        }
        while len(self._miniapp_promotion_pending) > 100:
            self._miniapp_promotion_pending.pop(next(iter(self._miniapp_promotion_pending)))
        return {
            "ready": True,
            "item_id": item_id,
            "item_name": str(item.get("name") or item_id)[:140],
            "priority_status_id": priority_status_id,
            "name": str(option.get("name") or option.get("type") or "Продвижение")[:120],
            "period_days": option.get("period_days"),
            "price": format(price, "f"),
            "available_balance": format(available, "f"),
            "confirmation_token": token,
            "expires_in": 300,
            "message": "Проверьте сумму и срок. Средства спишутся только после подтверждения.",
        }

    async def miniapp_promotion_purchase(
        self, telegram_id: int, item_id: str, confirmation_token: str, request_id: str,
    ) -> dict:
        """Однократная покупка статуса продвижения по серверному preview-токену."""
        item_id = str(item_id or "").strip()
        confirmation_token = str(confirmation_token or "").strip()
        request_id = str(request_id or "").strip()
        if (not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id)
                or not re.fullmatch(r"[a-f0-9]{32}", confirmation_token)
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", request_id)):
            raise ValueError("invalid_promotion_purchase")
        pending = self._miniapp_promotion_pending.get(confirmation_token)
        if not pending or pending.get("telegram_id") != int(telegram_id):
            raise ValueError("promotion_preview_missing")
        self._miniapp_promotion_pending.pop(confirmation_token, None)  # consume before first await
        if time.monotonic() > float(pending.get("expires") or 0):
            raise ValueError("promotion_preview_expired")
        if str(pending.get("item_id")) != item_id:
            raise ValueError("promotion_preview_mismatch")
        priority_status_id = str(pending.get("priority_status_id") or "")
        ctx, connection_id, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
        if (int(ctx.user_id) != int(pending.get("user_id", -1))
                or int(connection_id) != int(pending.get("connection_id", -1))):
            raise ValueError("promotion_preview_stale")
        item = await client.get_item(item_id)
        if str(item.get("status") or "").upper() != "APPROVED":
            raise ValueError("Продвигать можно только опубликованную карточку.")
        page = await client.get_promotion_options(item_id)
        option = next((row for row in page.get("options", []) if row.get("id") == priority_status_id), None)
        if option is None:
            raise ValueError("Тариф изменился. Обновите варианты продвижения.")
        try:
            price = Decimal(str(option.get("price") or "0"))
            expected = Decimal(str(pending.get("price") or "-1"))
            balance = await client.get_balance()
            available = Decimal(str(balance.get("available") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("Не удалось проверить стоимость и доступный баланс.") from None
        if option.get("is_free") or not price.is_finite() or price <= 0:
            raise ValueError("Этот статус бесплатный и не требует покупки.")
        if price != expected:
            raise ValueError("promotion_price_changed: цена изменилась после предпросмотра. Ничего не списано; создайте предпросмотр заново.")
        if not available.is_finite() or available < price:
            raise ValueError("Недостаточно доступного баланса Playerok.")
        claimed = await asyncio.to_thread(ctx.scope.claim_event, "miniapp_promotion_purchase", request_id)
        if not claimed:
            return {"status": "duplicate", "message": "Этот запрос уже обрабатывался. Проверьте статус карточки и кошелёк."}
        try:
            result = await client.purchase_promotion(item_id, priority_status_id)
        except ClientNotSent as error:
            await asyncio.to_thread(ctx.scope.log, "miniapp_promotion_purchase", "not_sent",
                                    f"connection={connection_id};item={item_id};{type(error).__name__}")
            raise
        except Exception as error:  # noqa: BLE001 — после начала операции нельзя повторять списание
            await asyncio.to_thread(ctx.scope.log, "miniapp_promotion_purchase", "unknown",
                                    f"connection={connection_id};item={item_id};{type(error).__name__}")
            return {"status": "unknown", "message": "Исход покупки не подтверждён. Проверьте статус карточки и историю кошелька; повторного списания не будет."}
        status = str(result.get("status") or "unknown")
        await asyncio.to_thread(ctx.scope.log, "miniapp_promotion_purchase", status,
                                f"connection={connection_id};item={item_id};price={price}")
        if status == "confirmed":
            return {"status": status, "message": f"Продвижение подтверждено: {result.get('item_name') or item_id}. Списано {price} ₽."}
        return {"status": "unknown", "message": "Запрос принят, но новый статус карточки не подтвердился. Проверьте Playerok и историю кошелька; повторять запрос нельзя."}


    async def miniapp_operations(self, telegram_id: int) -> dict:
        """Control Center: собственный снимок очередей, Seller Radar и безопасная история."""
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.OPERATIONS_HEALTH)
        warnings: list[str] = []
        snapshot_available = True
        try:
            snapshot = await self.operations_health.snapshot(ctx)
        except Exception as error:  # noqa: BLE001 — a local diagnostics failure must not blank the whole Mini App
            snapshot_available = False
            log.warning("miniapp_operations_snapshot: %s", type(error).__name__)
            snapshot = OperationsHealthSnapshot(connection_label="", connection_status="не удалось прочитать")
            warnings.append("Не удалось прочитать основную сводку операций. История и остальные разделы доступны отдельно.")
        # Radar and history are supplementary panels. A transient SQLite lock or
        # malformed legacy row must not turn the whole local Control Center into
        # an HTTP 5xx response and hide the main health snapshot.
        try:
            incidents = await self.operations_health.refresh_radar(ctx, snapshot) if snapshot_available else ()
        except Exception as error:  # noqa: BLE001 — expose no DB details to the Mini App
            log.warning("miniapp_operations_radar: %s", type(error).__name__)
            incidents = ()
            warnings.append("Не удалось обновить список предупреждений. Основная сводка доступна; нажмите «Обновить» позже.")
        try:
            history = await self.operations_health.recent_history(ctx, 20)
        except Exception as error:  # noqa: BLE001 — history must not break the whole page
            log.warning("miniapp_operations_history: %s", type(error).__name__)
            history = ()
            warnings.append("История операций временно недоступна. Остальные показатели загружены.")
        return {
            "generated_at": iso(self.repo.clock()),
            "snapshot_available": snapshot_available,
            "snapshot": asdict(snapshot),
            "incidents": [asdict(item) for item in incidents[:30]],
            # recent_history отдаёт только operation/result/created_at; details никогда не читаются.
            "history": [asdict(item) for item in history],
            "source": "local_database",
            "warnings": warnings,
            "note": "Снимок локальных очередей. Фактический статус карточек и сообщений сверяйте на Playerok.",
        }


    async def miniapp_diagnostics(self, telegram_id: int) -> dict:
        """Локальные проверки Control Center; не меняют данные и не запускают торговые операции."""
        base_ctx = await asyncio.to_thread(
            self.perms.authorize, telegram_id, Feature.OPERATIONS_HEALTH
        )
        snapshot_model = await self.operations_health.snapshot(base_ctx)
        snapshot = asdict(snapshot_model)
        generated_at = iso(self.repo.clock())
        checks = []
        connection_status = str(snapshot.get("connection_status") or "")
        checks.append({
            "key": "connection",
            "title": "Подключение Playerok",
            "status": "ok" if connection_status.startswith("🟢") else "attention",
            "message": connection_status or "Подключение не настроено.",
            "action": "Проверить подключение" if connection_status.startswith("🟢") else "Переподключите аккаунт через Telegram-бота.",
        })
        for key, title, count_key, message in (
            ("pricing", "Очередь цен", "price_failed", "Есть изменения цены с ошибкой."),
            ("automation", "Автоматизации", "task_errors", "Есть задачи с последним ошибочным результатом."),
            ("delivery", "Автовыдача", "delivery_attention", "Есть выдачи, требующие ручной сверки."),
            ("recovery", "Recovery", "recovery_interrupted", "Есть прерванные попытки восстановления."),
        ):
            count = int(snapshot.get(count_key) or 0)
            if key == "recovery":
                count += int(snapshot.get("recovery_unknown") or 0) + int(snapshot.get("recovery_failed") or 0)
            checks.append({
                "key": key, "title": title,
                "status": "attention" if count else "ok",
                "count": count,
                "message": message if count else "Проблем не обнаружено.",
                "action": "Откройте Control Center и проверьте затронутые операции." if count else "—",
            })
        return {
            "generated_at": generated_at,
            "source": "local_database",
            "checks": checks,
            "note": "Локальная диагностика не заменяет проверку фактического статуса на Playerok. Для сетевой проверки используйте отдельную кнопку.",
        }


    def miniapp_team(self, telegram_id: int) -> dict:
        ctx = self.perms.authorize_basic(telegram_id)
        if ctx.team_role is not None:
            raise AccessDenied("team_owner_only", "Управлять командой может только владелец магазина.")
        return {"members": ctx.scope.team_members_list()}

    def team_pending_invites(self, telegram_id: int) -> list[dict]:
        """Invitations addressed to this Telegram account (content is server-derived)."""
        return self.repo.pending_team_invites(int(telegram_id))

    def team_invite_respond(self, telegram_id: int, invite_token: str, accept: bool) -> Reply:
        """Accept/decline only the current invitation token addressed to this Telegram ID."""
        token = str(invite_token or "").strip()
        if len(token) != 32 or any(ch not in "0123456789abcdef" for ch in token):
            return Reply("🚫 Приглашение устарело или уже обработано. Откройте меню заново.")
        try:
            result = self.repo.respond_team_invite(int(telegram_id), token, bool(accept))
        except (TypeError, ValueError) as error:
            return Reply(f"🚫 {error}" if str(error) else "🚫 Некорректное приглашение.")
        if result is None:
            return Reply("🚫 Приглашение устарело: владелец или роль изменились, либо оно уже обработано. Откройте меню заново.")
        if accept:
            try:
                self.repo.log(result["owner_user_id"], "team_invite_accept", "ok",
                              f"member={int(telegram_id)};role={result['role']};version={result.get('invite_version')}")
            except Exception as error:  # noqa: BLE001 — аудит не должен отменять согласие
                log.warning("team_invite_accept_log: %s", type(error).__name__)
            return Reply("✅ Приглашение принято. Откройте меню заново, чтобы войти в магазин команды.")
        return Reply("Приглашение отклонено. Доступ не выдан.")

    def miniapp_team_invites(self, telegram_id: int) -> dict:
        """Pending invitations for the signed Mini App user (with one-time tokens)."""
        self.users.register(int(telegram_id))
        return {"invites": self.team_pending_invites(telegram_id)}

    def miniapp_team_invite_respond(self, telegram_id: int, invite_token: str, accept: bool) -> dict:
        reply = self.team_invite_respond(telegram_id, invite_token, accept)
        if reply.text.startswith("🚫"):
            raise ValueError(reply.text.lstrip("🚫 ").strip() or "invalid_invite")
        return {"accepted": bool(accept), "message": reply.text}

    def miniapp_team_add(self, telegram_id: int, member_telegram_id: int, role: str) -> dict:
        ctx = self.perms.authorize_basic(telegram_id)
        if ctx.team_role is not None:
            raise AccessDenied("team_owner_only", "Управлять командой может только владелец магазина.")
        if role not in {"operator", "analyst"}:
            raise ValueError("Недопустимая роль сотрудника.")
        member = ctx.scope.team_member_add(member_telegram_id, role)
        if member is None:
            raise ValueError("Этот Telegram ID уже привязан к другой команде или не удалось добавить сотрудника.")
        ctx.scope.log("team_member_invite", "ok", f"member={int(member_telegram_id)};role={role}")
        return {"member": member,
                "message": "Приглашение отправлено. Сотрудник получит доступ только после подтверждения в своём Telegram-аккаунте."}

    def miniapp_team_remove(self, telegram_id: int, member_id: int) -> dict:
        ctx = self.perms.authorize_basic(telegram_id)
        if ctx.team_role is not None:
            raise AccessDenied("team_owner_only", "Управлять командой может только владелец магазина.")
        removed = ctx.scope.team_member_remove(member_id)
        if not removed:
            raise ValueError("Сотрудник не найден в вашей команде.")
        ctx.scope.log("team_member_remove", "ok", f"member_row={int(member_id)}")
        return {"removed": True}


    def get_menu_panel(self, telegram_id: int) -> tuple[int, int] | None:
        """Возвращает последний экран меню пользователя, чтобы /start редактировал его на месте."""
        try:
            ctx = self._ctx(telegram_id)
            settings = ctx.scope.get_settings()
            chat_id = int(settings.get("ui_panel_chat_id", 0))
            message_id = int(settings.get("ui_panel_message_id", 0))
            return (chat_id, message_id) if chat_id > 0 and message_id > 0 else None
        except (AccessDenied, TypeError, ValueError):
            return None

    def save_menu_panel(self, telegram_id: int, chat_id: int, message_id: int) -> None:
        """Сохраняет только идентификаторы Telegram-сообщения, без текста и содержимого чата."""
        ctx = self._ctx(telegram_id)
        ctx.scope.update_settings({"ui_panel_chat_id": int(chat_id), "ui_panel_message_id": int(message_id)})

    def _menu(self, ctx: UserContext) -> tuple[tuple[str, str], ...]:
        if ctx.is_owner:
            items = [("🎫 Создать коды", "owner_generate"), ("👥 Пользователи", "owner_users")]
        elif ctx.plan is None:
            return (("🔑 Активировать подписку", "activate"), ("❓ Помощь", "help"))
        else:
            items = [("🔗 Подключение", "connections")]
        items += [(label, key) for key, (label, feature) in SECTIONS.items() if self.perms.allows(ctx, feature)]
        items.append(("❓ Помощь", "help"))
        return tuple(items)

    # --- команды пользователя ---
    def start(self, telegram_id: int) -> Reply:
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if ctx.is_owner:
            text = ("👑 Вы владелец сервиса.\n/generate ТАРИФ ДНЕЙ КОЛИЧЕСТВО — создать коды\n"
                    "/block ID и /unblock ID — управление доступом")
        elif ctx.plan is None:
            text = "🤖 Добро пожаловать в Playerok Assistant!\nУ вас нет активной подписки. Активируйте код: /activate КОД"
        else:
            text = f"🤖 Playerok Assistant. Ваш тариф: {ctx.plan.value}."
        menu = list(self._menu(ctx))
        invites = self.team_pending_invites(telegram_id) if not ctx.is_owner and ctx.team_role is None else []
        if invites:
            lines = ["", "✉️ Входящие приглашения в команду:"]
            for invite in invites[:5]:
                lines.append(f"• магазин TG {invite['owner_telegram_id']} · роль {invite['role']}")
                menu.append((f"✅ Принять приглашение #{invite['id']}", f"m:team:accept:{invite['invite_token']}"))
                menu.append((f"❌ Отклонить #{invite['id']}", f"m:team:decline:{invite['invite_token']}"))
            lines.append("Доступ появится только после вашего согласия.")
            text += "\n".join(lines)
        return Reply(text, tuple(menu))

    def help_text(self) -> Reply:
        return Reply("📖 Команды:\n/start — меню\n/health — состояние операций\n/operation_log — журнал событий\n/activate КОД — активировать подписку\n"
                     "/notify sales|messages on|off — уведомления о сделках и сообщениях покупателя\n"
                     "Новые сообщения и продажи содержат кнопки ответа; сделки можно подтвердить или запросить возврат.\n"
                     "/digest on ЧЧ:ММ — время ежедневного дайджеста (например 09:45); /timezone [IANA_ЗОНА] — часовой пояс\n"
                     "/profit [day|week|month] — финансовый отчёт (PRO)\n/sales — последние продажи для учёта себестоимости\n"
                     "/cost ID_СДЕЛКИ СУММА — указать/изменить себестоимость (PRO)\n"
                     "/excel — меню Excel с выбором статуса и операций\n"
                     "/reconcile — включить сверку загруженного Excel с Playerok (PRO)\n"
                     "/excel_export [STATUS] — выгрузить ALL, APPROVED, SOLD, EXPIRED, DRAFT и другие статусы\n"
                     "/excel_import — шаблон и импорт новых карточек в черновики (PRO)\n"
                     "/recreate_items — шаблон пересоздания карточек из Excel (ULTRA)\n"
                     "/recreate [1-15] — найти карточки, близкие к окончанию срока, и пересоздать после подтверждения (ULTRA)\n"
                     "/recreate_age [1-29] — за сколько дней до окончания начинать пересоздание (по умолчанию 15)\n"
                     "/autoreply_on|off, /autoreply_add УСЛОВИЕ => ОТВЕТ, /autoreply_list, /autoreply_del N (PRO)\n"
                     
                     "/client_delivery_add ID ТЕКСТ, /client_delivery_list, /client_delivery_on|off ID, /client_delivery_del ID (ULTRA)\n"
                     "/automation_add MINUTES [LIMIT], /automation_list, /automation_on|off ID, /automation_del ID (ULTRA)\n"
                     "/excel_import_confirm TOKEN, /recreate_confirm TOKEN — выполнить предпросмотр\n"
                     "/recreate_old_confirm, /recreate_old_stop — подтвердить/остановить пересоздание старых товаров\n"
                     "/price_set ID ЦЕНА, /price_queue, /price_cancel №, /discount_add ID % ЧАСОВ МИН, /discount_list, /discount_del № — цены и скидки (PRO/ULTRA)\n"
                     "/duplicates — поиск дублей карточек (PRO), /recreate_retry — повтор неудачных публикаций (ULTRA)\n"
                     "/auto_confirm_on|off — проверка статуса; автоматические переходы приостановлены (PRO)\n"
                     "/edit_item ID name|price|description ЗНАЧЕНИЕ — изменить одну карточку (PRO)\n"
                     "/bulk_edit ID1,ID2 FIELD VALUE — массовое изменение (ULTRA, до 50 товаров)\n"
                     "/bulk_desc РЕЖИМ ВЫБОР | ТЕКСТ — массово изменить описание (ULTRA)\n"
                     "/status — состояние подписки\n/profile — профиль\n/connect — подключить аккаунт Playerok\n/disconnect — отключить аккаунт")

    def set_timezone(self, telegram_id: int, name: str | None = None) -> Reply:
        """Персональный часовой пояс отчётов; по умолчанию Asia/Bishkek."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.SALES_STATS)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        current = ctx.scope.get_settings().get("stats_timezone", DEFAULT_STATS_TZ_NAME)
        if not name:
            return Reply(f"🕒 Часовой пояс отчётов: {current}.\nИзменить: /timezone Europe/Moscow")
        if ctx.team_role not in (None, "operator"):
            return Reply("🚫 Часовой пояс магазина может менять только владелец или оператор.")
        name = name.strip()
        if len(name) > 64 or not all(part and part.replace("_", "").replace("-", "").isalnum()
                                     for part in name.split("/")):
            return Reply("Формат: /timezone Asia/Bishkek или /timezone Europe/Moscow")
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return Reply("Неизвестный часовой пояс. Пример: /timezone Asia/Bishkek")
        ctx.scope.update_settings({"stats_timezone": name})
        return Reply(f"✅ Часовой пояс отчётов установлен: {name}.")

    def license_activation_start(self, telegram_id: int) -> Reply:
        """Открывает ввод лицензии для пользователя без подписки; сам код не записывается."""
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if ctx.is_owner:
            return Reply("👑 Для владельца подписка не требуется.")
        current = self.licenses.status_for(ctx)
        if current.get("plan"):
            return Reply(
                f"✅ У вас уже активна подписка {current['plan']}.\n"
                f"Действует до: {_fmt_time(current['expires_at'])}.\n"
                "Повторно вводить ключ не нужно. Проверить тариф: /status"
            )
        if self.awaiting_input(telegram_id):
            return Reply("Сначала завершите подключение Playerok или отправьте /cancel.")
        tid = int(telegram_id)
        self._dialog[tid] = _Dialog("license", "code", self.repo.clock() + DIALOG_TTL, {})
        since = self.repo.clock() - timedelta(minutes=10)
        if self.repo.count_recent(ctx.user_id, "activation_prompt", "ok", since) == 0:
            ctx.scope.log("activation_prompt", "ok", "activation_screen_opened")
        return self._dialog_reply(
            "🔑 Отправьте ключ подписки следующим сообщением.\n"
            "Ключ проверится автоматически и будет удалён из чата. Если передумали — нажмите «Отмена»."
        )

    def owner_activation_funnel(self, telegram_id: int) -> Reply:
        """Показывает владельцу путь пользователей от первого входа до активации."""
        try:
            self.perms.require_owner(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        summary, rows = self.repo.owner_activation_funnel(telegram_id, 20)
        lines = [
            "🚪 ВОРОНКА ВХОДА И АКТИВАЦИИ",
            f"Новых пользователей: {summary['total_users']}",
            f"Сейчас без активной подписки: {summary['without_plan']}",
            f"Открывали экран ввода ключа: {summary['opened_activation']}",
            f"Пробовали ввести ключ: {summary['tried_activation']}",
            f"Успешно активировали: {summary['activated']}",
            "", "ПОСЛЕДНИЕ ПОЛЬЗОВАТЕЛИ",
        ]
        if not rows:
            lines.append("Пользователей пока нет.")
        for row in rows:
            opened = "открывал ввод" if row["prompt_at"] else "не открывал ввод"
            result = ("ключ принят" if row["attempt_result"] == "ok" else
                      "ключ не подошёл" if row["attempt_result"] == "fail" else "ключ не вводил")
            plan = "подписка активна" if row["has_plan"] else "без подписки"
            lines.append(
                f"\nTG {row['telegram_id']} · {row['created_at'][:16].replace('T', ' ')}\n"
                f"{opened} · {result} · {plan}"
            )
        lines.append("\nСами ключи не сохраняются и в отчёте не отображаются.")
        return Reply("\n".join(lines)[:3900])

    def activate(self, telegram_id: int, code: str) -> Reply:
        """Сообщение с кодом просим удалить из чата в любом случае."""
        try:
            sub, bonus = self.licenses.activate_with_bonus(telegram_id, code)
        except (LicenseNotFound, LicenseAlreadyUsed, LicenseRevoked):
            return Reply(BAD_CODE, delete_source=True)
        except ActivationLocked:
            return Reply("🔒 Слишком много неудачных попыток. Повторите позже.", delete_source=True)
        except UserBlockedError:
            return Reply("🚫 Доступ заблокирован.", delete_source=True)
        except Exception as error:   # noqa: BLE001 — наружу только нейтральный текст
            log.error("activate: %s", type(error).__name__)
            return Reply(GENERIC_ERROR, delete_source=True)
        self._dialog.pop(int(telegram_id), None)
        bonus_line = f"\n🎁 Бонус к первой покупке: +{bonus} дн." if bonus else ""
        # Принятие ключа и доступ к Playerok API — разные уровни: тариф сразу
        # перечитывается из БД, а API 403 не должен заставлять пользователя вводить ключ повторно.
        try:
            refreshed = self._ctx(telegram_id)
            current = self.licenses.status_for(refreshed)
            active_plan = current.get("plan") or sub.plan.value
        except Exception:
            active_plan = sub.plan.value
        return Reply(
            f"✅ Подписка активирована.\nТариф: {active_plan}\nДействует до: {_fmt_time(sub.expires_at)}{bonus_line}\n\n"
            "Ключ уже привязан к вашему Telegram-аккаунту. Повторный ввод не требуется. "
            "Ошибки доступа 403 от Playerok относятся к конкретному API-методу, а не к активации тарифа.",
            delete_source=True,
        )

    PLAN_BLURBS = (("START", "статистика, список товаров, EXPIRED, уведомления"),
                   ("PRO", "+ автоответы, Excel, правка карточек, прибыль, проверка статуса сделок"),
                   ("ULTRA", "+ массовое управление, автовыдача, пересоздание, мониторинг цен"))

    def status(self, telegram_id: int) -> Reply:
        """Экран подписки: срок, состав тарифов и кнопка ввода ключа (ключ = промокод активации)."""
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        st = self.licenses.status_for(ctx)
        if st["plan"] == "OWNER":
            return Reply("👑 Владелец: ограничений по тарифу нет.")
        key_btn = (("🔑 Ввести ключ", "m:main:activate:"),)
        if st["plan"] is None:
            return Reply("📭 У вас нет активной подписки.\nАктивируйте ключ, чтобы открыть функции.", key_btn)
        lines = [f"📊 Тариф: {st['plan']}", f"Действует до: {_fmt_time(st['expires_at'])}",
                 f"Осталось дней: {st['days_left']}", "", "Состав тарифов:"]
        lines += [f"{'✅' if name == st['plan'] else '▫️'} {name} — {blurb}" for name, blurb in self.PLAN_BLURBS]
        return Reply("\n".join(lines), key_btn)

    async def operations_status(self, telegram_id: int) -> Reply:
        """Безопасная сводка очередей и незавершённых операций текущего аккаунта."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.OPERATIONS_HEALTH)
            snapshot = await self.operations_health.snapshot(ctx)
            incidents = await self.operations_health.refresh_radar(ctx, snapshot)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:  # noqa: BLE001 — экран диагностики не раскрывает внутренности
            log.error("operations_status: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

        lines = ["🛡 Центр состояния операций", "━━━━━━━━━━━━━━━━━━"]
        if snapshot.connection_label:
            lines.append(f"🔗 Аккаунт: {snapshot.connection_label}")
            lines.append(f"Подключение: {snapshot.connection_status}")
        else:
            lines.append("🔗 Playerok: аккаунт не подключён")
        lines.append("")

        if Feature.AUTOMATION_REPEAT in ctx.enabled_features:
            lines.append(f"⚙️ Задачи: включено {snapshot.enabled_tasks}, выключено {snapshot.paused_tasks}")
            if snapshot.task_errors:
                lines.append(f"   ⚠️ Последний запуск с ошибкой: {snapshot.task_errors}")
        if Feature.EDIT_ITEMS in ctx.enabled_features:
            lines.append(f"💲 Очередь цен: ожидают {snapshot.price_pending}, ошибок за 24 ч: {snapshot.price_failed}")
        if Feature.RELIST_EXPIRED in ctx.enabled_features:
            lines.append(f"♻️ EXPIRED: запущенных/неясных операций {snapshot.relist_attention}")
        if Feature.RECREATE_ITEMS in ctx.enabled_features:
            lines.append(f"🔁 Пересоздание: незавершённых операций {snapshot.recreate_attention}")
        if Feature.AUTO_DELIVERY in ctx.enabled_features:
            lines.append(f"📦 Автовыдача: операций требуют ручной проверки {snapshot.delivery_attention}")
        if Feature.EXCEL_IMPORT_LISTING in ctx.enabled_features:
            lines.append(f"📝 Выставление: неизвестный результат {snapshot.listing_attention}")
        if Feature.COMPETITOR_PRICES in ctx.enabled_features:
            lines.append(f"📉 Мониторинг конкурентов: активных наблюдений {snapshot.competitor_watches}")
        lines.append(f"📜 Неуспешных записей в журнале за 24 ч: {snapshot.failures_24h}")
        if snapshot.failure_breakdown:
            lines.append("   Это журнал попыток, а не число активных поломок. По типам:")
            lines.extend(f"   • {operation}: {count}" for operation, count in snapshot.failure_breakdown[:5])
        recovery_issues = snapshot.recovery_failed + snapshot.recovery_unknown + snapshot.recovery_interrupted
        if recovery_issues:
            lines.append(
                f"🧰 Recovery: ошибки {snapshot.recovery_failed}, неизвестно {snapshot.recovery_unknown}, "
                f"прервано {snapshot.recovery_interrupted}"
            )

        severity_labels = {
            "critical": "🔴 КРИТИЧНО", "high": "🟠 ВАЖНО",
            "medium": "🟡 ПРОВЕРИТЬ", "info": "🔵 ИНФО",
        }
        active_incidents = [item for item in incidents if item.status == "active"]
        resolved_incidents = [item for item in incidents if item.status == "resolved"]
        lines.extend(["", f"📡 SELLER RADAR · активных проблем: {len(active_incidents)}"])
        if active_incidents:
            for item in active_incidents[:8]:
                count = f" · {item.item_count}" if item.item_count > 1 else ""
                lines.append(f"{severity_labels.get(item.severity, '⚪')} · {item.title}{count}")
                lines.append(f"   {item.description}")
        else:
            lines.append("✅ Активных проблем не обнаружено.")
        if resolved_incidents:
            lines.append(f"\nИстория: устранено проблем — {len(resolved_incidents)}. Повторно обнаруженные проблемы снова появятся в активных.")
        lines.append("\nSeller Radar сохраняет историю обнаружений. Снимок основан на локальной базе, не выполняет запрос к Playerok и не подтверждает актуальный статус карточек на площадке.")

        menu = [("🔄 Обновить", "m:operations:open:"), ("📜 Журнал событий", "m:operations:logs:")]
        for item in active_incidents[:8]:
            menu.append((f"🔎 Разобрать: {item.title[:28]}", f"m:operations:diagnose:{item.incident_key}"))
        if Feature.EDIT_ITEMS in ctx.enabled_features:
            menu.append(("💲 Очередь цен", "m:price:queue:"))
        if Feature.AUTOMATION_REPEAT in ctx.enabled_features:
            menu.append(("⚙️ Автоматизация", "m:auto:open:"))
        if Feature.RECREATE_ITEMS in ctx.enabled_features:
            menu.append(("🔁 Пересоздание", "m:recreate:open:"))
        return Reply("\n".join(lines)[:3900], tuple(menu))

    async def operations_diagnose(self, telegram_id: int, incident_key: str) -> Reply:
        """Подробная read-only диагностика инцидента текущего UserScope."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.OPERATIONS_HEALTH)
            snapshot = await self.operations_health.snapshot(ctx)
            incidents = await self.operations_health.refresh_radar(ctx, snapshot)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:  # noqa: BLE001
            log.error("operations_diagnose: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

        key = str(incident_key or "")[:80]
        item = next((row for row in incidents if row.incident_key == key and row.status == "active"), None)
        if item is None:
            return Reply(
                "✅ При повторном сканировании эта проблема больше не обнаружена в локальных данных "
                "или относится к другому аккаунту. Это не подтверждает фактическое состояние Playerok. "
                "Если проблема на площадке сохраняется, сверьте её вручную.",
                (("🔄 Обновить Seller Radar", "m:operations:open:"),),
            )

        guides = {
            "playerok_connection": (
                "Вероятная причина: локальная запись подключения имеет статус ошибки или отказа авторизации.",
                "1. Откройте статус подключения.\n2. Проверьте, не истёк ли доступ Playerok.\n3. При необходимости переподключите аккаунт через штатный вход.",
                "conn", "status", "", "🔗 Проверить подключение"),
            "delivery_attention": (
                "Причина: в локальной очереди есть выдачи со статусом failed, unknown или abandoned.",
                "1. Откройте список автовыдачи.\n2. Сверьте сделку и фактическое сообщение покупателю в Playerok.\n3. Не повторяйте отправку, пока не исключена уже выполненная выдача.",
                "auto", "delivery", "", "📦 Открыть автовыдачу"),
            "listing_unknown": (
                "Причина: результат публикации сохранён как unknown; локальная база не знает, создалась ли карточка на площадке.",
                "1. Проверьте свои карточки на Playerok.\n2. Найдите черновик в разделе выставления.\n3. Если карточка уже появилась, не публикуйте её повторно.",
                "listing", "open", "", "📝 Открыть выставление"),
            "relist_attention": (
                "Причина: перевыставление EXPIRED не завершилось — операция ещё в работе (started) или результат неизвестен (unknown). "
                "Повторный запуск такой карточки заблокирован до проверки результата.",
                "1. Откройте «Мои товары → Истёкшие» и найдите карточку по ID.\n"
                "2. Проверьте на Playerok, не появилась ли новая версия той же карточки и не удалена ли старая.\n"
                "3. Если перевыставление уже прошло, закройте операцию/уберите карточку из очереди; если нет — дождитесь проверки результата, затем повторите.",
                "relist", "open", "", "♻️ Открыть EXPIRED"),
            "recreate_attention": (
                "Причина: пересоздание не дошло до однозначно завершённого состояния.",
                "1. Проверьте исходную и новую карточки на Playerok.\n2. Убедитесь, что новая карточка опубликована и доступна.\n3. Не запускайте повторное пересоздание до сверки.",
                "recreate", "open", "", "🔁 Открыть пересоздание"),
            "price_failed": (
                "Причина: одна или несколько задач изменения цены завершились ошибкой за последние 24 часа.",
                "1. Откройте очередь изменений цен.\n2. Сверьте текущую цену карточки на Playerok.\n3. Повторяйте изменение только после проверки фактической цены.",
                "price", "queue", "", "💲 Открыть очередь цен"),
            "automation_errors": (
                "Причина: включённая задача автоматизации сохранила ошибочный последний результат.",
                "1. Откройте список задач.\n2. Проверьте расписание и выбранный аккаунт.\n3. Убедитесь, что причина ошибки устранена, прежде чем включать задачу повторно.",
                "auto", "tasks", "", "⚙️ Открыть задачи"),
            "recovery_interrupted": (
                "Причина: процесс остановился до фиксации результата попытки восстановления.",
                "1. Обновите состояние операций.\n2. Сверьте фактические карточки и сделки на Playerok.\n3. Не повторяйте отправку или публикацию с неизвестным результатом.",
                "operations", "open", "", "🛡 К состоянию операций"),
            "recovery_unknown": (
                "Причина: восстановление не смогло подтвердить фактический исход операции.",
                "1. Проверьте карточку или чат на Playerok.\n2. Сверьте результат с локальной очередью.\n3. Повторяйте действие только после подтверждения, что оно не выполнилось.",
                "operations", "open", "", "🛡 К состоянию операций"),
            "recovery_failed": (
                "Причина: восстановление завершилось ошибкой; тип безопасно записан в журнал попыток.",
                "1. Проверьте подключение Playerok.\n2. Откройте локальный журнал операций.\n3. После устранения причины дождитесь следующей попытки восстановления.",
                "operations", "logs", "", "📜 Открыть журнал"),
        }
        cause, steps, section, action, arg, button = guides.get(key, (
            "Для этого типа проблемы нет отдельной инструкции.",
            "Откройте состояние операций и проверьте локальные очереди; фактическое состояние карточек сверяйте на Playerok.",
            "operations", "open", "", "🛡 К состоянию операций"))
        severity = {"critical": "🔴 КРИТИЧНО", "high": "🟠 ВАЖНО",
                    "medium": "🟡 ПРОВЕРИТЬ", "info": "🔵 ИНФО"}.get(item.severity, "⚪")
        text = (f"🔎 ДИАГНОСТИКА ПРОБЛЕМЫ\n━━━━━━━━━━━━━━━━━━\n{severity} · {item.title}\n"
                f"Затронуто: {item.item_count}\n"
                f"Впервые обнаружена: {item.first_seen_at}\n"
                f"Последний раз подтверждена локально: {item.last_seen_at}\n\n"
                f"{cause}\n\nЧто сделать:\n{steps}\n\n"
                "Диагностика только читает локальные данные. Она не обращается к Playerok и ничего не меняет. "
                "Перед повтором операции обязательно сверьте фактический статус на площадке.")
        return Reply(text[:3900], ((button, f"m:{section}:{action}:{arg}"),
                                   ("🔄 Перепроверить сейчас", f"m:operations:diagnose:{item.incident_key}"),
                                   ("🛡 К Seller Radar", "m:operations:open:")))

    async def operations_history(self, telegram_id: int) -> Reply:
        """Журнал только метаданных событий; details намеренно не показываются."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.OPERATIONS_HEALTH)
            entries = await self.operations_health.recent_history(ctx, 15)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:  # noqa: BLE001
            log.error("operations_history: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        labels = {
            "ok": "✅ выполнено",
            "fail": "❌ ошибка",
            "denied": "⛔ доступ отклонён",
        }
        names = {
            "price_change": "Изменение цены",
            "price_enqueue": "Добавление цены в очередь",
            "recreate": "Пересоздание",
            "relist": "Перевыставление EXPIRED",
            "auto_delivery": "Автовыдача",
            "auto_reply_send": "Автоответ",
            "listing_create": "Создание карточки",
            "listing_publish": "Публикация карточки",
            "account_switch": "Смена аккаунта",
            "eternal_online": "Вечный онлайн",
        }
        lines = ["📜 Последние события", "━━━━━━━━━━━━━━━━━━"]
        if not entries:
            lines.append("Событий пока нет.")
        else:
            for row in entries:
                operation = names.get(row.operation, row.operation.replace("_", " ")[:48])
                when = row.created_at.replace("T", " ").replace("Z", " UTC")
                lines.append(f"{when} · {operation} · {labels.get(row.result, 'ℹ️ ' + row.result)}")
        lines.append("\nПоказываются только тип операции и результат. Технические детали, тексты сообщений и секреты скрыты.")
        return Reply("\n".join(lines)[:3900], (("⬅️ К состоянию операций", "m:operations:open:"),))

    def profile(self, telegram_id: int) -> Reply:
        """Профиль: сводка и вход в уведомления, часовой пояс, дайджест, подписку."""
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        plan = "владелец" if ctx.is_owner else (ctx.plan.value if ctx.plan else "нет подписки")
        rows = ctx.scope.list_connections()
        current = self._active_conn(ctx)
        conn = (current.status + (f" (аккаунтов: {len(rows)}, /accounts)" if len(rows) > 1 else "")) if current else "не подключён"
        prefs = ctx.scope.get_settings()
        tz = prefs.get("stats_timezone", DEFAULT_STATS_TZ_NAME)
        online = prefs.get("eternal_online") is True
        text = (f"👤 Профиль\n━━━━━━━━━━━━━━━━━━\nTelegram ID: {ctx.telegram_id}\nТариф: {plan}\n"
                f"Playerok: {conn}\nЧасовой пояс: {tz}\nВечный онлайн: {'🟢 вкл' if online else '⚪ выкл'}")
        menu = [("🔔 Уведомления", "m:settings:nt:"), ("🕒 Часовой пояс", "m:settings:tz:"),
                ("☀️ Дайджест", "m:settings:digest:"), ("📜 Подписка", "m:settings:status:"),
                (f"🟢 Вечный онлайн: {'выключить' if online else 'включить'}", "m:settings:online:"),
                ("📨 Прочитать все сообщения", "m:settings:read_all:")]
        return Reply(text, tuple(menu))

    def online_toggle(self, telegram_id: int) -> Reply:
        """«Вечный онлайн»: флаг в настройках; сам пинг делает слушатель (ListenerManager) пока подключение живо."""
        try:
            self._ctx(telegram_id)
            ctx = self.perms.authorize(telegram_id, Feature.NEW_MESSAGES)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        new = ctx.scope.get_settings().get("eternal_online") is not True
        ctx.scope.update_settings({"eternal_online": new})
        self.repo.log(ctx.user_id, "eternal_online", "ok", "on" if new else "off")
        note = ("🟢 Вечный онлайн включён: бот раз в 2 минуты обращается к Playerok, пока аккаунт подключён."
                if new else "⚪ Вечный онлайн выключен.")
        base = self.profile(telegram_id)
        return Reply(f"{note}\n\n{base.text}", base.menu)

    def section(self, telegram_id: int, key: str) -> Reply:
        """Нажатие кнопки раздела: доступ проверяется на сервере для конкретной возможности."""
        entry = SECTIONS.get(key)
        if entry is None:
            return Reply(GENERIC_ERROR)
        label, feature = entry
        try:
            self._ctx(telegram_id)
            self.perms.authorize(telegram_id, feature)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if key == "stats":
            return self._stats(telegram_id, "day")
        if key == "profit":
            return self.profit_report(telegram_id, "month")
        if key == "edit_items":
            return Reply("✏️ Редактирование одной карточки\n/edit_item ID name|price|description ЗНАЧЕНИЕ\n"
                         "Пример: /edit_item abc123 price 250\nДоступно изменение названия, цены и описания.")
        if key == "bulk_manage":
            return Reply("🧰 Массовое управление (ULTRA)\n/bulk_edit ID1,ID2 FIELD VALUE\n"
                         "Пример: /bulk_edit abc123,def456 price 250\n"
                         "Описания: /bulk_desc replace|append|prepend ЧАСТЬ НАЗВАНИЯ | ТЕКСТ\n"
                         "До 50 собственных товаров за операцию. Поддерживаются name, price и description. "
                         "Сначала будет предпросмотр; изменения выполняются только после подтверждения.")
        return Reply(f"{label}: раздел в разработке.")


    def profit_report(self, telegram_id: int, kind: str = "month") -> Reply:
        """Персональный финансовый отчёт; доступ к PRO-функции проверяется при каждом запросе."""
        if kind not in ("day", "week", "month"):
            return Reply("Период: day, week или month. Пример: /profit month")
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        menu = tuple((title, f"profit_{period}") for title, period in
                     (("За 1 день", "day"), ("За 7 дней", "week"), ("За 30 дней", "month")) if period != kind)
        try:
            # Reporting is not a costing event: only previously saved cost records count.
            report = build_profit_report(ctx.scope, kind, self.repo.clock())
        except Exception as error:  # noqa: BLE001
            log.error("profit_report: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        return Reply(report, menu)

    def set_default_cost(self, telegram_id: int, raw: str) -> Reply:
        """Keep the legacy price floor separate from explicit shop sale costs."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        text = str(raw).strip().lower()
        parts = text.split(maxsplit=1)
        if parts and parts[0] == "sales":
            if ctx.team_role is not None or not ctx.scope.connection_id:
                return Reply("Только владелец может задать себестоимость продаж. Выберите магазин в /accounts.")
            arg = parts[1] if len(parts) == 2 else ""
            if arg != "off" and not re.fullmatch(r"[0-9]{1,10}([.,][0-9]{1,2})?", arg):
                return Reply("Для новых продаж выбранного магазина: /cost_default sales 150 или /cost_default sales off.")
            amount = None if arg == "off" else float(arg.replace(",", "."))
            if amount is not None and amount > 1e9:
                return Reply("Сумма не должна превышать 1 000 000 000 ₽.")
            shop = ctx.scope.get_connection(ctx.scope.connection_id)
            if not shop or shop.status != "active" or not (shop.playerok_account_id or "").strip():
                return Reply("Выберите активный магазин в /accounts.")
            try:
                ctx.scope.set_shop_sale_cost(telegram_id, shop.playerok_account_id, amount)
            except ValueError:
                return Reply("Сумма не сохранена. Выберите магазин здесь или в /accounts, затем повторите команду.",
                             ((f"Выбрать магазин …{shop.playerok_account_id[-4:]}", f"m:acc:switch:{shop.id}"),))
            state = "отключена" if amount is None else f"{_fmt_money(amount)} для новых продаж с подтверждённой датой"
            return Reply(f"✅ Магазин …{shop.playerok_account_id[-4:]}. Общая себестоимость {state}. "
                         "Настройки товара имеют приоритет. История и защитная цена не изменены.")
        if text in ("off", "нет", "-", "убрать"):
            ctx.scope.update_settings({"cost_default": None})
            ctx.scope.log("cost_default_set", "ok", "off")
            return Reply("✅ Общая себестоимость убрана из настроек защитной цены. "
                         "Записанная себестоимость продаж сохранена. Для отключения общей суммы новых продаж "
                         "выбранного магазина: /cost_default sales off.")
        try:
            value = Decimal(text.replace(",", ".").replace(" ", ""))
            if not value.is_finite() or value < 0 or value > Decimal("1000000000"):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return Reply("Общая себестоимость — неотрицательное число, например 150. Чтобы убрать: off.")
        ctx.scope.update_settings({"cost_default": float(value)})
        ctx.scope.log("cost_default_set", "ok", "preference_only")
        return Reply(f"✅ Общая себестоимость {_fmt_money(float(value))} сохранена для расчёта защитной цены.\n"
                     "История продаж не изменена. Для новых продаж выберите магазин в /accounts "
                     "и отдельно укажите сумму, например /cost_default sales 150.")

    def profit_sales(self, telegram_id: int) -> Reply:
        """Показывает только собственные подтверждённые сделки, чтобы пользователь мог указать себестоимость."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        try:
            rows = ctx.scope.list_recent_confirmed_sales_for_costing(15)
        except Exception as error:  # noqa: BLE001
            log.error("profit_sales: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        todo = [r for r in rows if r["cost_price"] is None and r["price"] is not None][:8]
        menu = tuple((f"💵 {' '.join(str(r['item_name'] or 'Без названия').split())[:22]} · {r['price']:g} ₽",
                      f"m:profit:cost_deal:{r['pk']}") for r in todo)
        return Reply(build_costing_sales_list(ctx.scope), menu)

    async def profit_sales_async(self, telegram_id: int) -> Reply:
        await self.ensure_sync(telegram_id)
        return await asyncio.to_thread(self.profit_sales, telegram_id)

    async def ensure_sync(self, telegram_id: int) -> None:
        """Если фоновая загрузка сделок не работает (упала/не стартовала) — запускаем при открытии статистики."""
        if self.listeners is None:
            return
        try:
            await self.listeners.ensure_running(self._ctx(telegram_id))
        except Exception as error:  # noqa: BLE001
            log.warning("ensure_sync: %s", type(error).__name__)

    def _cost_context(self, telegram_id: int):
        ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
        return ctx, ctx.scope.manual_cost_binding(ctx.telegram_id, ctx.team_role, ctx.plan.value, ctx.is_owner)

    @staticmethod
    def _cost_store_label(binding: dict) -> str:
        account = binding["account_id"]
        return f"Магазин: …{account[-4:]}" if account else "Локальная история без магазина"

    def _cost_display(self, ref: dict, binding: dict) -> str:
        name = " ".join(str(ref["item_name"] or "Без названия").split())[:60]
        return (f"💵 {name}\n{self._cost_store_label(binding)}\nЦена продажи: {_fmt_money(ref['price'])}"
                "\n\nСколько этот товар стоил вам? Пришлите число.")

    @staticmethod
    def _cost_ref_error(ref: dict | None) -> str | None:
        if ref is None:
            return "Сделка не найдена в ваших данных. Проверьте ID или дождитесь синхронизации истории."
        if ref["success_at"] is None:
            return "Себестоимость можно указать только для подтверждённой продажи (CONFIRMED)."
        if ref["price"] is None:
            return "У сделки неизвестна цена Playerok. Себестоимость пока нельзя связать с прибылью."
        return None

    def cost_deal_start(self, telegram_id: int, pk: str) -> Reply:
        tid = int(telegram_id)
        old = self._dialog.get(tid)
        if old is not None and old.kind == "cost":
            self._dialog.pop(tid, None)
        try:
            ctx, binding = self._cost_context(tid)
            ref = ctx.scope.manual_cost_ref(binding, pk=int(pk))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except DealCostScopeChanged:
            return Reply(_COST_SCOPE_CHANGED)
        except (ValueError, TypeError):
            return Reply("Кнопка устарела. Откройте «🧾 Продажи и себестоимость» заново.")
        if error := self._cost_ref_error(ref):
            return Reply(error)
        self._dialog[tid] = _Dialog("cost", "cost", self.repo.clock() + DIALOG_TTL,
                                    {"binding": binding, "ref": ref})
        return self._dialog_reply(self._cost_display(ref, binding))


    def commission_menu(self, telegram_id: int, note: str = "") -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        s = ctx.scope.get_settings()
        sale, wd = s.get("commission_default"), s.get("withdraw_fee_percent")
        text = ((note + "\n\n") if note else "") + (
            "🏦 Комиссии\n"
            f"• С продажи (Playerok берёт 10% или 20% — зависит от товара): {f'{sale}%' if sale in COMMISSION_RATES else 'не задана'}\n"
            f"• С вывода (зависит от вашей карты и страны): {f'{wd:g}%' if isinstance(wd, (int, float)) else 'не задана'}\n\n"
            "Ставка продажи ниже — по умолчанию для всех товаров. Для отдельного товара: /commission ID_ТОВАРА 10|20.")
        return Reply(text, (("Продажа: 10%", "m:profit:fee:sale_10"), ("Продажа: 20%", "m:profit:fee:sale_20"),
                            ("🏦 Вывод: ввести %", "m:profit:dlg:wdfee"), ("Вывод: без комиссии", "m:profit:fee:wd_0")))

    def fee_set(self, telegram_id: int, arg: str) -> Reply:
        kind, _, value = (arg or "").partition("_")
        if kind == "sale" and value.isdigit() and int(value) in COMMISSION_RATES:
            return self.set_commission(telegram_id, f"default {value}") and self.commission_menu(telegram_id, f"✅ Комиссия продажи {value}% сохранена.")
        if kind == "wd":
            reply = self.set_withdraw_fee(telegram_id, value)
            return self.commission_menu(telegram_id, reply.text)
        return Reply("Кнопка устарела.")

    def set_withdraw_fee(self, telegram_id: int, raw: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        try:
            value = Decimal(str(raw).strip().replace(",", ".").rstrip("%"))
            if not value.is_finite() or value < 0 or value > 30:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return Reply("Комиссия вывода — число от 0 до 30 (проценты), например 3 или 1.5.")
        ctx.scope.update_settings({"withdraw_fee_percent": float(value)})
        ctx.scope.log("withdraw_fee_set", "ok", f"percent={float(value):g}")
        return Reply(f"✅ Комиссия вывода {float(value):g}% сохранена.")

    # --- меню «Автоматизация»: включение кнопками вместо команд ---
    async def auto_hub(self, telegram_id: int, note: str = "") -> Reply:
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        s = await asyncio.to_thread(ctx.scope.get_settings)
        on = lambda v: "🟢 включено" if v is True else "⚪ выключено"
        ok = lambda f: self.perms.allows(ctx, f)
        lines = [(note + "\n") if note else "", "🤖 Автоматизация", "Работает, пока подключён аккаунт Playerok. Нажмите пункт, чтобы изменить.", ""]
        menu: list[tuple[str, str]] = []
        if ok(Feature.AUTOREPLY):
            lines += [f"💬 Автоответы на вопросы покупателей: {on(s.get('auto_reply_enabled'))}, правил: {len(s.get('auto_reply_rules') or [])}"]
            menu += [("💬 Автоответы вкл/выкл", "m:auto:tg_ar:"),
                     ("📋 Мои правила автоответов", "m:auto:replies:"),
                     ("➕ Добавить правило автоответа", "m:auto:dlg:arule")]
        if ok(Feature.AUTO_DELIVERY):
            n = 0
            if self.customer_delivery is not None:
                try:
                    n = len(await self.customer_delivery.list_items(ctx))
                except Exception:  # noqa: BLE001
                    n = 0
            lines.append(f"📦 Автовыдача товара после оплаты: шаблонов {n}")
            menu.append(("📦 Автовыдача: шаблоны", "m:auto:delivery:"))
        if ok(Feature.AUTO_CONFIRM):
            lines.append(f"✅ Проверка статуса сделок: {on(s.get('auto_confirm_enabled'))}. "
                         "Автоподтверждение приостановлено; завершение заказа вручную в Playerok.")
            menu.append(("✅ Проверка статуса вкл/выкл", "m:auto:tg_ac:"))
        if ok(Feature.AUTOMATION_REPEAT):
            menu.append(("⏱ Задачи по расписанию", "m:auto:tasks:"))
        if not menu:
            lines.append("В вашем тарифе автоматизаций пока нет.")
        return Reply("\n".join(lines).strip(), tuple(menu))

    async def auto_toggle(self, telegram_id: int, which: str) -> Reply:
        try:
            ctx = self._ctx(telegram_id)
            s = await asyncio.to_thread(ctx.scope.get_settings)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if which == "ar":
            reply = await self.auto_reply_toggle(telegram_id, s.get("auto_reply_enabled") is not True)
        elif which == "pr":
            reply = await self.paid_reply_toggle(telegram_id, s.get("paid_reply_enabled") is not True)
        elif which == "ac":
            if ctx.scope.connection_id is None:
                return Reply("⚠ Выберите подключённый аккаунт Playerok для изменения настройки.")
            reply = await self.auto_confirm_toggle(telegram_id, s.get("auto_confirm_enabled") is not True,
                                                   expected_connection_id=ctx.scope.connection_id)
        else:
            return await self.auto_hub(telegram_id)
        note = reply.text if reply.text[:1] in ("🚫", "⚠") else "✅ Готово."
        return await self.auto_hub(telegram_id, note)


    def set_deal_cost(self, telegram_id: int, playerok_deal_id: str, cost_raw: str) -> Reply:
        """An explicit /cost command targets the exact current selected shop."""
        return self._save_deal_cost(telegram_id, playerok_deal_id, cost_raw)

    def _save_deal_cost(self, telegram_id: int, playerok_deal_id: str, cost_raw: str,
                        *, binding: dict | None = None, ref: dict | None = None) -> Reply:
        try:
            # Reauthorize in this synchronous worker; never trust dialog-time grants.
            ctx, current = self._cost_context(telegram_id)
            if binding is not None and (current != binding or ref is None):
                raise DealCostScopeChanged
            deal_key = " ".join(str(playerok_deal_id or "").split())
            if not deal_key or len(deal_key) > 128:
                return Reply("Формат: /cost ID_СДЕЛКИ СЕБЕСТОИМОСТЬ")
            target = ctx.scope.manual_cost_ref(current, pk=ref["id"]) if ref else (
                ctx.scope.manual_cost_ref(current, deal_key=deal_key))
            if ref is not None and target != ref:
                raise DealCostScopeChanged
            if error := self._cost_ref_error(target):
                return Reply(error)
            raw = str(cost_raw).strip().replace(",", ".")
            amount = Decimal(raw)
            if not amount.is_finite() or amount < 0 or amount > Decimal("1000000000000"):
                raise InvalidOperation
            cost = float(amount)
            profit = ctx.scope.set_manual_deal_profit(current, target, cost)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except DealCostScopeChanged:
            return Reply(_COST_SCOPE_CHANGED)
        except (InvalidOperation, ValueError, TypeError):
            return Reply("Себестоимость должна быть числом от 0 до 1 000 000 000 000. Пример: /cost ID 250")
        except Exception as error:  # noqa: BLE001
            log.error("set_deal_cost: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        return Reply(f"✅ Себестоимость сохранена для сделки {deal_key}.\n"
                     f"Цена продажи: {_fmt_money(target['price'])}\nСебестоимость: {_fmt_money(cost)}\n"
                     f"Валовая прибыль: {_fmt_money(profit)}")

    def _cost_dialog_input(self, tid: int, state: _Dialog, value: str) -> Reply:
        # Run the whole cost dialog step in the worker, including reauthorization.
        if self._dialog.get(tid) is not state:
            return Reply(_COST_SCOPE_CHANGED)
        if state.data.get("binding") is None:
            self._dialog.pop(tid, None)
            return Reply(_COST_SCOPE_CHANGED)
        if state.step == "deal":
            if len(value) > 128 or any(ch.isspace() for ch in value):
                return self._dialog_reply("ID — одно слово без пробелов (до 128 символов). Пришлите ещё раз.")
            try:
                ctx, binding = self._cost_context(tid)
                if binding != state.data["binding"]:
                    raise DealCostScopeChanged
                ref = ctx.scope.manual_cost_ref(binding, deal_key=value)
            except AccessDenied as error:
                self._dialog.pop(tid, None)
                return Reply(f"🚫 {error}")
            except DealCostScopeChanged:
                self._dialog.pop(tid, None)
                return Reply(_COST_SCOPE_CHANGED)
            if error := self._cost_ref_error(ref):
                return self._dialog_reply(error)
            state.data["ref"], state.step = ref, "cost"
            return self._dialog_reply(self._cost_display(ref, binding))
        ref = state.data.get("ref")
        if state.step != "cost" or not ref:
            self._dialog.pop(tid, None)
            return Reply(_COST_SCOPE_CHANGED)
        reply = self._save_deal_cost(tid, ref["playerok_deal_id"], value,
                                     binding=state.data["binding"], ref=ref)
        if reply.text == _COST_SCOPE_CHANGED or reply.text.startswith("🚫"):
            self._dialog.pop(tid, None)
            return reply
        if reply.text.startswith("✅"):
            self._dialog.pop(tid, None)
            amount = value.replace(",", ".")
            if (state.data["binding"]["connection_id"] is not None and ref["item_id"]
                    and re.fullmatch(r"\d{1,12}(\.\d{1,6})?", amount)):
                return Reply(reply.text, (("📌 Для всех продаж этого товара", f"m:profit:cost_item:{ref['id']}_{amount}"),))
            return reply
        return self._dialog_reply(reply.text + "\n\nПришлите значение ещё раз или нажмите «Отмена».")

    def set_commission(self, telegram_id: int, args: str = "") -> Reply:
        """/commission — список; /commission ID 10|20; /commission default 10|20; /commission del ID."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        usage = "Формат: /commission ID_ТОВАРА 10|20, /commission default 10|20, /commission del ID_ТОВАРА"
        settings = ctx.scope.get_settings()
        by_item = dict(settings.get("commission_by_item") or {})
        parts = (args or "").split()
        if not parts:
            default = settings.get("commission_default")
            lines = ["💸 Комиссия Playerok (10% или 20% — зависит от товара)",
                     f"По умолчанию: {default}%" if default in COMMISSION_RATES else "По умолчанию: не задана"]
            lines += [f"• {k}: {v}%" for k, v in sorted(by_item.items())[:40]]
            return Reply("\n".join(lines) + "\n\n" + usage)
        if parts[0].lower() == "del" and len(parts) == 2:
            by_item.pop(parts[1], None)
            ctx.scope.update_settings({"commission_by_item": by_item})
            ctx.scope.log("commission_set", "ok", "del")
            return Reply("✅ Ставка товара удалена.")
        if len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) not in COMMISSION_RATES or len(parts[0]) > 128:
            return Reply(usage)
        rate = int(parts[1])
        if parts[0].lower() == "default":
            ctx.scope.update_settings({"commission_default": rate})
        else:
            if len(by_item) >= 500 and parts[0] not in by_item:
                return Reply("Слишком много товаров со своей ставкой. Используйте /commission default.")
            by_item[parts[0]] = rate
            ctx.scope.update_settings({"commission_by_item": by_item})
        ctx.scope.log("commission_set", "ok", f"rate={rate}")
        return Reply(f"✅ Комиссия {rate}% сохранена. Отчёт /profit теперь покажет чистую прибыль.")

    def callback(self, telegram_id: int, key: str) -> Reply:
        """Нажатие инлайн-кнопки. Доступ к разделам проверяется в section()."""
        if key == "help":
            return self.help_text()
        if key == "activate":
            return Reply("🔑 Отправьте команду: /activate КОД")
        if key == "connections":
            return self.connections_info(telegram_id)
        if key == "demo":
            return self.demo(telegram_id)
        if key in ("owner_generate", "owner_users"):
            try:
                self.perms.require_owner(telegram_id)
            except AccessDenied:
                return Reply("🚫 Команда доступна только владельцу.")
            return Reply("/generate ТАРИФ ДНЕЙ КОЛИЧЕСТВО — создать коды" if key == "owner_generate"
                         else "/block ID и /unblock ID — управление доступом")
        if key in ("stats_day", "stats_week", "stats_month"):
            try:
                return self._stats(telegram_id, key[6:])
            except AccessDenied as error:
                return Reply(f"🚫 {error}")
        if key in ("profit_day", "profit_week", "profit_month"):
            return self.profit_report(telegram_id, key[7:])
        return self.section(telegram_id, key)

    def demo(self, telegram_id: int, reset: bool = False) -> Reply:
        """Демо-режим: вымышленные данные в отдельных таблицах, реальный Playerok не используется."""
        if self.mock is None or not self.config.mock_mode:
            return Reply("Демо-режим отключён.")
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if ctx.plan is None:
            return Reply("🚫 Нет действующей подписки.")
        if reset:
            self.mock.reset(ctx)
        self.mock.seed_demo(ctx)
        d = self.mock.dashboard(ctx)
        return Reply(f"🧪 ДЕМО-данные (не настоящий Playerok)\nТоваров: {d.items_total} (активных {d.items_active})\n"
                     f"Сделок: {d.deals_total}, подтверждено: {d.deals_completed}\nВыручка: {d.revenue:g} ₽\n"
                     f"Непрочитанных сообщений: {d.messages_unread}")

    def not_waiting_hint(self, telegram_id: int, text: str) -> Reply | None:
        if not self.awaiting_input(telegram_id) and text.strip().startswith("plk_"):
            return Reply("Сначала откройте /connect или раздел Аккаунт в Mini App.")
        return None

    def awaiting_input(self, telegram_id: int) -> bool:
        state = self._login.get(telegram_id)
        if state is None:
            return False
        if self.repo.clock() >= state.expires:
            self._login.pop(telegram_id, None)
            return False
        return True


    async def cancel(self, telegram_id: int) -> Reply:
        self._dialog.pop(int(telegram_id), None)
        await self._end_login(telegram_id)
        return Reply("Отменено.")



    # --- панель владельца (доступ только по Telegram ID владельца; каждая команда проверяет это заново) ---
    def _owner(self, telegram_id: int):
        self.perms.require_owner(telegram_id)
        return self.repo.find_user_by_telegram_id(telegram_id)

    def _target(self, raw: str):
        try:
            return self.repo.find_user_by_telegram_id(int(raw))
        except (TypeError, ValueError):
            return None

    def owner_help(self, telegram_id: int) -> Reply:
        try:
            self._owner(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        return Reply("👑 Команды владельца:\n/generate ТАРИФ ДНЕЙ КОЛ-ВО — создать коды\n/licenses — коды и статусы\n"
                     "/revoke ID — отозвать код\n/user TG_ID — найти пользователя\n/extend TG_ID ДНЕЙ [ТАРИФ] — продлить\n"
                     "/setplan TG_ID ТАРИФ — сменить тариф и применить стандартный набор функций\n"
                     "/features TG_ID — показать функции подписки\n/feature TG_ID КОД on|off — включить или выключить функцию\n"
                     "/block ID, /unblock ID\n/owner_stats — сводка\n"
                     "Автовыдача: /delivery_add ID_ТОВАРА ТАРИФ [ДНЕЙ], /delivery_del ID_ТОВАРА, /delivery_list, "
                     "/delivery_on, /delivery_off, /deliver ID_СДЕЛКИ")

    def owner_licenses(self, telegram_id: int) -> Reply:
        try:
            self._owner(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        rows = self.repo.list_licenses()
        counts = {}
        for lic in rows:
            counts[lic.status] = counts.get(lic.status, 0) + 1
        lines = ["🎫 Коды: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) if counts else "🎫 Кодов нет"]
        for lic in rows[-20:]:                                   # сами коды не хранятся — только последние 4 символа
            who = ""
            if lic.activated_by:
                u = self.repo.get_user(lic.activated_by)
                who = f", активировал {u.telegram_id}" if u else ""
            lines.append(f"#{lic.id} {lic.plan.value} {lic.duration_days}д …{lic.code_hint} {lic.status}{who}")
        return Reply("\n".join(lines))

    def owner_revoke(self, telegram_id: int, license_id: str) -> Reply:
        try:
            self._owner(telegram_id)
            lic = self.licenses.revoke(telegram_id, int(license_id))
        except AccessDenied:
            return Reply(DENIED_OWNER)
        except ValueError:
            return Reply("Формат: /revoke ID")
        return Reply("✅ Код отозван (связанная подписка отменена)." if lic else "Код не найден.")

    def owner_user(self, telegram_id: int, target: str) -> Reply:
        try:
            self._owner(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        user = self._target(target)
        if user is None:
            return Reply("Пользователь не найден.")
        sub = self.repo.current_subscription(user.id)
        conns = self.repo.scope(user.id).list_connections()
        blocked = user.status != "active"
        buttons = (
            (("✅ Разблокировать", f"m:admin:unblock:{user.telegram_id}") if blocked
             else ("⛔ Заблокировать", f"m:admin:block:{user.telegram_id}")),
            ("🧩 Функции", f"m:admin:features:{user.telegram_id}"),
            ("📅 Продлить", f"m:admin:extend:{user.telegram_id}"),
            ("🔁 Сменить тариф", f"m:admin:setplan:{user.telegram_id}"),
        )
        return Reply(f"👤 {user.telegram_id}: {'заблокирован' if blocked else 'активен'}\n"
                     f"Тариф: {sub.plan.value + ' до ' + _fmt_time(sub.expires_at) if sub else 'нет подписки'}\n"
                     f"Playerok: {conns[0].status if conns else 'не подключён'}", buttons)

    async def owner_dialog_start(self, telegram_id: int, action: str, target: str = "") -> Reply:
        """Кнопочные диалоги владельца; все итоговые операции повторно проверяют owner-доступ."""
        try:
            await asyncio.to_thread(self.perms.require_owner, telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        if self.awaiting_input(telegram_id):
            return Reply("Сначала завершите подключение Playerok или отправьте /cancel.")
        action = str(action or "").strip().lower()
        if action in {"extend", "setplan"}:
            target = str(target or "").strip()
            if not re.fullmatch(r"[1-9]\d{0,19}", target):
                return Reply("Пользователь не найден.")
            if await asyncio.to_thread(self._target, target) is None:
                return Reply("Пользователь не найден.")
            kind = "owner_extend" if action == "extend" else "owner_setplan"
            prompt = ("📅 Продление подписки\nПришлите количество дней от 1 до 3660 и при необходимости тариф: 30 PRO.\n"
                      "Если тариф не указан, сохранится текущий.") if action == "extend" else (
                      "🔁 Смена тарифа\nПришлите START, PRO или ULTRA.")
            data = {"target": target}
            step = "value"
        elif action in {"generate", "user"}:
            kind = "owner_generate" if action == "generate" else "owner_user"
            prompt = ("🎫 Создание кодов\nПришлите тариф, срок в днях и количество через пробел.\n"
                      "Пример: PRO 30 5 (количество 1–100).") if action == "generate" else (
                      "👥 Найти пользователя\nПришлите Telegram ID пользователя.")
            data, step = {}, "value"
        else:
            return Reply("Действие владельца не распознано.")
        self._dialog[int(telegram_id)] = _Dialog(kind, step, self.repo.clock() + DIALOG_TTL, data)
        return self._dialog_reply(prompt)

    def owner_extend(self, telegram_id: int, target: str, days: str, plan: str = "") -> Reply:
        try:
            owner = self._owner(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        user = self._target(target)
        try:
            n = int(days)
            current = self.repo.current_subscription(user.id) if user else None
            chosen = Plan(plan.strip().upper()) if plan else (current.plan if current else None)
        except ValueError:
            return Reply("Формат: /extend TG_ID ДНЕЙ [ТАРИФ]")
        if user is None or not 1 <= n <= 3660:
            return Reply("Пользователь не найден или недопустимый срок (1–3660).")
        if chosen is None:
            return Reply("У пользователя нет подписки: укажите тариф — /extend TG_ID ДНЕЙ ТАРИФ")
        sub = self.repo.grant_subscription(user.id, chosen, n)
        self.repo.log(owner.id, "owner_extend", "ok", f"user_id={user.id} {chosen.value} +{n}")
        return Reply(f"✅ {chosen.value}: +{n} дн., действует до {_fmt_time(sub.expires_at)}")

    def owner_setplan(self, telegram_id: int, target: str, plan: str) -> Reply:
        try:
            owner = self._owner(telegram_id)
            new_plan = Plan(plan.strip().upper())
        except AccessDenied:
            return Reply(DENIED_OWNER)
        except ValueError:
            return Reply("Тариф: START, PRO или ULTRA.")
        user = self._target(target)
        if user is None or not self.repo.set_current_plan(user.id, new_plan):
            return Reply("Пользователь не найден или у него нет действующей подписки.")
        self.repo.log(owner.id, "owner_setplan", "ok", f"user_id={user.id} {new_plan.value}")
        return Reply(f"✅ Тариф пользователя изменён на {new_plan.value}. Функции синхронизированы со стандартным набором тарифа.")

    def owner_features(self, telegram_id: int, target: str) -> Reply:
        """Показывает доступные в текущем тарифе функции и индивидуальные флаги подписки."""
        try:
            self._owner(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        user = self._target(target)
        if user is None:
            return Reply("Пользователь не найден.")
        sub = self.repo.current_subscription(user.id)
        if sub is None:
            return Reply("У пользователя нет действующей подписки.")
        enabled = set(sub.enabled_features)
        lines = [f"🧩 Функции {user.telegram_id} · {sub.plan.value}"]
        for feature, min_plan in FEATURE_MIN_PLAN.items():
            if min_plan.rank > sub.plan.rank:
                continue
            if feature.value in self.config.disabled_features:
                mark, note = "🚫", " — отключена глобально"
            else:
                mark, note = ("✅", "") if feature.value in enabled else ("▫️", "")
            lines.append(f"{mark} {FEATURE_LABELS[feature]} ({feature.value}){note}")
        lines.append("\nИзменить: /feature TG_ID КОД on|off")
        lines.append("Смена тарифа через /setplan сбрасывает функции к стандартному набору тарифа.")
        return Reply("\n".join(lines))

    def owner_feature(self, telegram_id: int, target: str, feature_code: str, state: str) -> Reply:
        """Включает/выключает один флаг текущей подписки; тарифный предел проверяется повторно."""
        try:
            owner = self._owner(telegram_id)
            feature = Feature(feature_code.strip().lower())
        except AccessDenied:
            return Reply(DENIED_OWNER)
        except (AttributeError, ValueError):
            return Reply("Неизвестная функция. Получите список командой /features TG_ID.")
        switch = state.strip().lower()
        if switch not in {"on", "off"}:
            return Reply("Формат: /feature TG_ID КОД on|off")
        user = self._target(target)
        if user is None:
            return Reply("Пользователь не найден.")
        sub = self.repo.current_subscription(user.id)
        if sub is None:
            return Reply("У пользователя нет действующей подписки.")
        minimum = FEATURE_MIN_PLAN[feature]
        if minimum.rank > sub.plan.rank:
            return Reply(f"⛔ {feature.value} доступна с тарифа {minimum.value}.")
        if switch == "on" and feature.value in self.config.disabled_features:
            return Reply(f"⛔ {feature.value} отключена глобально в настройках сервиса.")
        features = {value for value in sub.enabled_features
                    if value in {item.value for item in Feature}}
        if switch == "on":
            features.add(feature.value)
        else:
            features.discard(feature.value)
        if not self.repo.set_subscription_features(user.id, tuple(
                item.value for item in Feature if item.value in features
        )):
            return Reply("Не удалось обновить функции: подписка изменилась или тариф не разрешает эту функцию.")
        self.repo.log(owner.id, "owner_feature", "ok",
                      f"user_id={user.id} feature={feature.value} enabled={switch == 'on'}")
        verb = "включена" if switch == "on" else "выключена"
        return Reply(f"✅ {FEATURE_LABELS[feature]} {verb} для пользователя {user.telegram_id}.")


    TZ_CHOICES = ("Asia/Bishkek", "Europe/Moscow", "Asia/Almaty", "Asia/Tashkent", "Europe/Kyiv", "Europe/Minsk")

    def timezone_screen(self, telegram_id: int, name: str = "") -> Reply:
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        note = ""
        if name:
            note = self.set_timezone(telegram_id, name).text + "\n\n"
        current = ctx.scope.get_settings().get("stats_timezone", DEFAULT_STATS_TZ_NAME)
        menu = tuple((f"{'✅ ' if z == current else ''}{z}", f"m:settings:tz_set:{z}") for z in self.TZ_CHOICES)
        return Reply(f"{note}🕒 Часовой пояс отчётов и дайджеста: {current}\nДругой пояс: /timezone Europe/Berlin", menu)

    # --- товары и перевыставление EXPIRED: вызовы PlayerokAPI подтверждены в good37 ---
    def _local_preview(self, ctx, action, payload=None, *, token=None):
        """One pending local change per actor, shop and action. Consume once."""
        key = (ctx.telegram_id, ctx.user_id, ctx.scope.connection_id, action)
        now = time.monotonic()
        if ctx.scope.connection_id is None:
            raise ValueError("missing_connection")
        if payload is None:
            pending = self._local_previews.get(key)
            if not pending or pending[0] <= now or not isinstance(token, str) or token != pending[1]:
                raise ValueError("stale_preview")
            return self._local_previews.pop(key)[2]
        self._local_previews = {k: v for k, v in self._local_previews.items() if v[0] > now}
        if len(self._local_previews) >= 200 and key not in self._local_previews:
            raise ValueError("preview_capacity")
        token = secrets.token_hex(16)
        self._local_previews[key] = (now + 300, token, payload)
        return token

    async def _api(self, telegram_id: int, feature: Feature):
        self._ctx(telegram_id)
        ctx = self.perms.authorize(telegram_id, feature)                 # тариф проверяется на каждый запрос
        active = self._active_conn(ctx)
        if active is None:
            raise ConnectionNotFound("Подключение не настроено.")
        return ctx, active.id, await self.connections.get_client(ctx, active.id)

    async def _api_error(self, telegram_id: int, error: Exception) -> Reply:
        if isinstance(error, QuantityItemError):
            return Reply(QUANTITY_ITEM_NOTICE)
        if isinstance(error, AccessDenied):
            return Reply(f"🚫 {error}")
        if isinstance(error, ConnectionNotFound):
            return Reply("Сначала подключите аккаунт Playerok: /connect")
        if isinstance(error, ClientAuthError):
            try:
                ctx = self._ctx(telegram_id)
                active = self._active_conn(ctx)
                if active is not None:
                    await self.connections.on_auth_error(ctx, active.id)
            except Exception:   # noqa: BLE001
                pass
            return Reply("⚠️ Playerok отклонил доступ к аккаунту. Войдите заново: /reauth")
        if isinstance(error, ClientRateLimited):
            wait = max(60, int(getattr(error, "retry_after", None) or 90))
            minutes, seconds = divmod(wait, 60)
            delay_text = f"{minutes} мин {seconds} сек" if minutes else f"{seconds} сек"
            return Reply(
                "⚠️ Playerok ограничил частоту запросов (429). Общая очередь API выдержит паузу "
                f"{delay_text}; безопасные чтения повторяются автоматически. "
                "Эту операцию не удалось продолжить после нескольких попыток. "
                "Повторите команду позже — подтверждённые шаги пересоздания сохранены."
            )
        if isinstance(error, ClientForbidden):
            log.warning("Playerok API: ClientForbidden 403 (operation is not permitted)")
            return Reply(
                "🚫 Playerok вернул 403 для этого API-метода. Это ограничение на стороне Playerok, "
                "а не ошибка вашего PRO-ключа или подписки бота. Повторно активировать ключ не нужно. "
                "Для каталога бот сначала пробует резервный способ получения данных; если Playerok "
                "закрыл оба метода, временно используйте другой раздел каталога или повторите позже."
            )
        if isinstance(error, ClientValidationError):
            return Reply("⚠️ Playerok отклонил введённые данные. Проверьте формат, допустимый диапазон цены и ограничения категории. Это не временный сбой — исправьте значение и повторите. Карточка не изменена.")
        log.error("Playerok API: %s: %s", type(error).__name__, str(error)[:240])
        return Reply(GENERIC_ERROR)


    async def reconcile_upload(self, telegram_id: int, payload: bytes, progress=None) -> Reply:
        """Сверяет экспорт с тем же статусным фильтром, который был выбран при выгрузке."""
        try:
            self._ctx(telegram_id)
            ctx = self.perms.authorize(telegram_id, Feature.RECONCILE)
            source_status = await asyncio.to_thread(read_items_export_status, payload)
            source = await asyncio.to_thread(parse_items_workbook, payload)
            active = self._active_conn(ctx)
            if active is None:
                return Reply("Сначала подключите аккаунт Playerok: /connect")
            client = await self.connections.get_client(ctx, active.id)
            live = await self._fetch_all_items(client, None if source_status == "ALL" else source_status,
                                               progress=progress)
            report = reconcile_items(source, live)
        except ExcelInputError as error:
            return Reply(f"⚠️ {error}")
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)

        lines = ["🔎 Результат сверки Excel ↔ Playerok",
                 f"Фильтр файла: {STATUS_LABELS[source_status]} ({source_status})",
                 f"Строк в файле: {report['source_count']}",
                 f"Товаров в этой выборке Playerok: {report['live_count']}",
                 f"Совпало по ID: {report['matched']}",
                 f"Есть расхождения: {report['changed']}",
                 f"ID из файла отсутствуют в выбранном статусе Playerok: {report['missing_live']}",
                 f"Новые ID на Playerok: {report['new_live']}"]
        if report["changes"]:
            lines.append("\nПодробности (первые 25):")
            for change in report["changes"][:25]:
                name = (change.get("name") or change["id"])[:45]
                if change["kind"] == "missing_live":
                    detail = "ID из файла не найден в выбранном статусе Playerok"
                elif change["kind"] == "new_live":
                    detail = "есть в выбранном статусе Playerok, отсутствует в файле"
                else:
                    detail = "изменилось: " + ", ".join(change["fields"])
                lines.append(f"• {name} — {detail}")
        if any(row.get("login") for row in source):
            missing = {c["id"] for c in report["changes"] if c["kind"] == "missing_live"}
            extra_ids = {c["id"] for c in report["changes"] if c["kind"] == "new_live"}
            try:
                details, cut = await fetch_details(
                    client, [i for i in live if str(i["id"]) in extra_ids], progress=progress,
                )
                moved = match_by_login(source, missing, details)
            except Exception as error:   # noqa: BLE001
                moved, cut = [], True
                log.error("reconcile logins: %s", type(error).__name__)
            lines.append(f"\nПо логинам: найдено переехавших карточек (ID сменился): {len(moved)}" + (" (проверены не все)" if cut else ""))
            for m in moved[:15]:
                lines.append(f"• {m['old_id']} → " + (m["new_id"] if m["new_id"] else "несколько кандидатов") + f" [{m['login']}]")
        lines.append("\nЭто только отчёт: бот не редактировал, не удалял и не публиковал товары.")
        return Reply("\n".join(lines))

    async def duplicates_report(self, telegram_id: int, progress=None) -> Reply:
        """Быстрый поиск возможных дублей без чтения описаний и персональных данных."""
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.RECONCILE)
            live = [i for i in await self._fetch_all_items(client, progress=progress)
                    if str(i.get("status") or "").upper() != "EXPIRED"]
            if progress:
                await progress(f"🔎 Сравниваю названия и цены · карточек: {len(live)}…")
            groups = find_duplicates(live)["by_name_price"]
            await asyncio.to_thread(ctx.scope.log, "duplicates", "ok",
                                    f"name_price_groups={len(groups)};items={len(live)}")
        except Exception as error:   # noqa: BLE001
            return await self._api_error(telegram_id, error)

        lines = [
            "🧭 ПРОВЕРКА ДУБЛЕЙ",
            f"📦 Проверено карточек: {len(live)}",
            "🔒 Описания, логины и содержимое товаров не читаются.",
            "━━━━━━━━━━━━━━━━━━",
        ]
        omitted = False

        def add(line: str) -> None:
            nonlocal omitted
            if sum(len(value) + 1 for value in lines) + len(line) + 1 <= 3500:
                lines.append(line)
            else:
                omitted = True

        if groups:
            add(f"🟡 Возможные совпадения: {len(groups)} групп")
            add("В группу попадают карточки с одинаковыми названием и ценой. Это не доказывает, что товар дублируется.")
            for group_no, group in enumerate(groups[:10], start=1):
                add(f"\nГруппа {group_no} · {len(group['items'])} карточки")
                add(f"📦 {group['name']} · {group['price']} ₽")
                for item in group["items"][:8]:
                    name = str(item.get("name") or "Без названия")[:48]
                    status = str(item.get("status") or "статус неизвестен")
                    item_id = str(item.get("id") or "ID не получен")
                    add(f"• {name} · {status}\n  🆔 {item_id}")
                if len(group["items"]) > 8:
                    add(f"  …ещё {len(group['items']) - 8} карточек")
        else:
            add("✅ Возможных совпадений по названию и цене не найдено.")
        if omitted:
            lines.append("\n…Отчёт сокращён по длине. Остальные совпадения доступны на листе «Дубли» в Excel.")
        lines.append("━━━━━━━━━━━━━━━━━━\n🛡 Только проверка: карточки не изменялись и не удалялись.")
        return Reply("\n".join(lines))

    async def price_set(self, telegram_id: int, args: str) -> Reply:
        parts = args.split()
        if len(parts) != 2:
            return Reply("Формат: /price_set ID_ТОВАРА НОВАЯ_ЦЕНА")
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
            change_id = await self.pricing.enqueue(ctx, client, parts[0], parts[1])
            return Reply(f"✅ Изменение цены поставлено в очередь (№{change_id}). Применится, если цена на Playerok не изменится до запуска.")
        except PricingInputError as error:
            return Reply(f"⚠️ {error}")
        except Exception as error:   # noqa: BLE001
            return await self._api_error(telegram_id, error)

    async def price_queue_list(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.EDIT_ITEMS)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        rows = await asyncio.to_thread(ctx.scope.price_list, 15)
        if not rows:
            return Reply("Очередь цен пуста. Добавить: /price_set ID ЦЕНА")
        menu = tuple((f"❌ Отменить №{r['id']}", f"m:price:cancel:{r['id']}")
                     for r in rows if str(r.get("status", "")).lower() == "queued")
        return Reply("Очередь цен:\n" + "\n".join(
            f"№{r['id']} {r['item_id'][:12]} {r['old_price']}→{r['new_price']} [{r['status']}]"
            + (f" {r['error']}" if r["error"] else "") for r in rows), menu)

    async def price_cancel(self, telegram_id: int, change_id: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.EDIT_ITEMS)
            done = await asyncio.to_thread(ctx.scope.price_cancel, int(change_id))
            return Reply("✅ Отменено." if done else "Не найдено или уже обрабатывается.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (ValueError, TypeError):
            return Reply("Формат: /price_cancel НОМЕР")

    def _price_sale_picker_reply(self, state: _Dialog) -> Reply:
        items = list(state.data.get("items") or [])
        if not items:
            return self._dialog_reply("Активных карточек не найдено. Разовую скидку можно применить только к товару со статусом APPROVED.")
        lines = ["🏷 ВЫБЕРИТЕ АКТИВНЫЙ ТОВАР", "Бот прочитает реальную текущую цену — вручную старую цену задавать нельзя.", ""]
        buttons: list[tuple[str, str]] = []
        for index, item in enumerate(items):
            name = " ".join(str(item.get("name") or "Без названия").split())[:36]
            price = item.get("price")
            lines.append(f"{index + 1}. {name} · {price} ₽")
            buttons.append((f"{index + 1}. {name[:22]} · {price} ₽", f"m:price:sale_pick:{index}"))
        if state.data.get("has_next"):
            buttons.append(("➡️ Следующие товары", "m:price:sale_page:next"))
        return self._dialog_reply("\n".join(lines), tuple(buttons))

    async def price_sale_start(self, telegram_id: int) -> Reply:
        """Разовая скидка: снижает только существующую цену активной собственной карточки."""
        tid = int(telegram_id)
        try:
            ctx, connection_id, client = await self._api(tid, Feature.EDIT_ITEMS)
            page = await client.list_my_items("APPROVED", None, 20)
            state = _Dialog(
                "price_sale", "pick", self.repo.clock() + DIALOG_TTL,
                {"connection_id": int(connection_id), "items": list(page.get("items") or []),
                 "cursor": page.get("end_cursor"), "has_next": bool(page.get("has_next"))},
            )
            self._dialog[tid] = state
            return self._price_sale_picker_reply(state)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(tid, error)

    async def price_sale_page(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "price_sale" or state.step != "pick" or not state.data.get("has_next"):
            return Reply("Список товаров устарел. Откройте разовую скидку заново.")
        try:
            ctx, connection_id, client = await self._api(tid, Feature.EDIT_ITEMS)
            if connection_id != int(state.data.get("connection_id", 0)):
                self._dialog.pop(tid, None)
                return Reply("Активный аккаунт изменился. Откройте разовую скидку заново.")
            page = await client.list_my_items("APPROVED", state.data.get("cursor"), 20)
            state.data.update(items=list(page.get("items") or []), cursor=page.get("end_cursor"),
                              has_next=bool(page.get("has_next")))
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._price_sale_picker_reply(state)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(tid, error)

    async def price_sale_pick(self, telegram_id: int, index: str) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "price_sale" or state.step != "pick" or not self.dialog_active(tid):
            return Reply("Выбор товара устарел. Откройте разовую скидку заново.")
        try:
            position = int(index)
            items = list(state.data.get("items") or [])
            if not 0 <= position < len(items):
                return Reply("Кнопка устарела. Выберите товар из текущего списка.")
            ctx, connection_id, client = await self._api(tid, Feature.EDIT_ITEMS)
            if connection_id != int(state.data.get("connection_id", 0)):
                self._dialog.pop(tid, None)
                return Reply("Активный аккаунт изменился. Откройте разовую скидку заново.")
            selected = items[position]
            item_id = str(selected.get("id") or "")
            fresh = await client.get_item(item_id)  # owner-check адаптера на текущем аккаунте
            if is_quantity_item(selected) or is_quantity_item(fresh):
                return Reply(QUANTITY_ITEM_NOTICE)
            if str(fresh.get("status") or "").upper() != "APPROVED":
                return Reply("Карточка уже не активна. Обновите список и выберите APPROVED.")
            if fresh.get("price") is None:
                return Reply("Playerok не вернул текущую цену. Изменение не запущено.")
            old_price = int(Decimal(str(fresh["price"])))
            if old_price <= 90:
                return Reply("Цена карточки уже минимальная (90 ₽). Снизить её через Playerok нельзя.")
            state.data.update(item_id=item_id, item_name=str(fresh.get("name") or selected.get("name") or "Товар"),
                              old_price=old_price)
            state.step = "target"
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._dialog_reply(
                f"🏷 {state.data['item_name'][:100]}\nТекущая обычная цена: {old_price} ₽\n\n"
                "Пришлите новую цену со скидкой. Она должна быть ниже текущей и не меньше 90 ₽. "
                "Предыдущую цену определяет сама площадка — бот не подставляет искусственную стоимость."
            )
        except (ValueError, TypeError, InvalidOperation):
            return Reply("Не удалось прочитать цену товара.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(tid, error)

    async def price_sale_input(self, telegram_id: int, value: str) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "price_sale" or state.step != "target" or not self.dialog_active(tid):
            return Reply("Настройка скидки закончилась. Откройте «Цены и скидки» заново.")
        try:
            target = int(value.strip())
            old = int(state.data["old_price"])
            if target < 90:
                return self._dialog_reply("Минимальная цена Playerok — 90 ₽. Пришлите цену от 90 ₽.")
            if target >= old:
                return self._dialog_reply(f"Новая цена должна быть ниже текущей {old} ₽. Пришлите меньшую цену.")
            percent = round((old - target) * 100 / old)
            state.data["new_price"] = target
            state.data["discount_percent"] = percent
            state.step = "confirm"
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._dialog_reply(
                "🔎 ПРЕДПРОСМОТР СКИДКИ\n━━━━━━━━━━━━━━━━━━\n"
                f"Товар: {state.data['item_name'][:100]}\n"
                f"Было: {old} ₽\nСтало: {target} ₽\nСнижение: −{percent}%\n\n"
                "Изменение попадёт в очередь цен. Перед записью бот повторно проверит старую цену; "
                "если она изменилась, скидка будет отменена.",
                (("✅ Подтвердить снижение цены", "m:price:sale_apply:"),),
            )
        except (ValueError, TypeError, InvalidOperation):
            return self._dialog_reply("Введите целую цену в рублях, например 499.")

    async def price_sale_apply(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "price_sale" or state.step != "confirm" or not self.dialog_active(tid):
            return Reply("Предпросмотр скидки устарел. Начните настройку заново.")
        try:
            ctx, connection_id, client = await self._api(tid, Feature.EDIT_ITEMS)
            if connection_id != int(state.data.get("connection_id", 0)):
                self._dialog.pop(tid, None)
                return Reply("Активный аккаунт изменился. Скидка не поставлена в очередь.")
            fresh = await client.get_item(str(state.data["item_id"]))
            if is_quantity_item(fresh):
                return Reply(QUANTITY_ITEM_NOTICE)
            if str(fresh.get("status") or "").upper() != "APPROVED":
                self._dialog.pop(tid, None)
                return Reply("Карточка больше не активна. Скидка не применена.")
            current = int(Decimal(str(fresh.get("price"))))
            if current != int(state.data["old_price"]):
                self._dialog.pop(tid, None)
                return Reply(f"Цена уже изменилась: сейчас {current} ₽ вместо {state.data['old_price']} ₽. Обновите предпросмотр.")
            change_id = await self.pricing.enqueue(
                ctx, client, str(state.data["item_id"]), int(state.data["new_price"]), reason="manual",
            )
            self._dialog.pop(tid, None)
            await asyncio.to_thread(ctx.scope.log, "discount_manual", "queued",
                                    f"change={change_id};item={state.data['item_id']};{current}->{state.data['new_price']};kind=manual_discount")
            return Reply(
                f"✅ Снижение цены поставлено в очередь №{change_id}.\n"
                f"{state.data['item_name'][:100]}: {current} → {state.data['new_price']} ₽ (−{state.data['discount_percent']}%).\n"
                "Применение — после проверки очередью; результат будет проверен повторным чтением Playerok.",
                (("🕓 Открыть очередь цен", "m:price:queue:"),),
            )
        except (PricingInputError, AccessDenied) as error:
            return Reply(f"⚠️ {error}")
        except Exception as error:
            return await self._api_error(tid, error)

    def _discount_picker_reply(self, state: _Dialog) -> Reply:
        items = list(state.data.get("items") or [])
        if not items:
            return self._dialog_reply("Активных карточек не найдено. Автоскидка доступна для товаров со статусом APPROVED.")
        lines = ["🏷 ВЫБЕРИТЕ ТОВАР ДЛЯ АВТОСКИДКИ", "Скидка будет постепенно снижать цену по расписанию.", ""]
        buttons: list[tuple[str, str]] = []
        for index, item in enumerate(items):
            name = " ".join(str(item.get("name") or "Без названия").split())[:38]
            price = item.get("price")
            lines.append(f"{index + 1}. {name} · {price} ₽")
            buttons.append((f"{index + 1}. {name[:24]} · {price} ₽", f"m:price:discount_pick:{index}"))
        if state.data.get("has_next"):
            buttons.append(("➡️ Следующие товары", "m:price:discount_page:next"))
        return self._dialog_reply("\n".join(lines), tuple(buttons))

    async def discount_start(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        try:
            self.perms.authorize(tid, Feature.AUTOMATION_REPEAT)
            ctx, connection_id, client = await self._api(tid, Feature.EDIT_ITEMS)
            page = await client.list_my_items("APPROVED", None, 20)
            items = list(page.get("items") or [])
            if not items:
                return Reply("Нет активных карточек APPROVED для скидки. Сначала опубликуйте товар.")
            state = _Dialog("discount", "pick", self.repo.clock() + DIALOG_TTL,
                            {"connection_id": int(connection_id), "items": items,
                             "cursor": page.get("end_cursor"), "has_next": bool(page.get("has_next"))})
            self._dialog[tid] = state
            return self._discount_picker_reply(state)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(tid, error)

    async def discount_page(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "discount" or state.step != "pick" or not state.data.get("has_next"):
            return Reply("Список товаров устарел. Откройте настройку скидки заново.")
        try:
            self.perms.authorize(tid, Feature.AUTOMATION_REPEAT)
            ctx, connection_id, client = await self._api(tid, Feature.EDIT_ITEMS)
            if connection_id != int(state.data.get("connection_id", 0)):
                return Reply("Активный аккаунт изменился. Откройте настройку скидки заново.")
            page = await client.list_my_items("APPROVED", state.data.get("cursor"), 20)
            state.data.update(items=list(page.get("items") or []), cursor=page.get("end_cursor"),
                              has_next=bool(page.get("has_next")))
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._discount_picker_reply(state)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(tid, error)

    async def discount_pick(self, telegram_id: int, index: str) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "discount" or state.step != "pick" or not self.dialog_active(tid):
            return Reply("Выбор товара устарел. Откройте настройку скидки заново.")
        try:
            position = int(index)
            items = list(state.data.get("items") or [])
            if not 0 <= position < len(items):
                return Reply("Кнопка устарела. Выберите товар из текущего списка.")
            self.perms.authorize(tid, Feature.AUTOMATION_REPEAT)
            ctx, connection_id, client = await self._api(tid, Feature.EDIT_ITEMS)
            if connection_id != int(state.data.get("connection_id", 0)):
                return Reply("Активный аккаунт изменился. Откройте настройку скидки заново.")
            selected = items[position]
            item_id = str(selected.get("id") or "")
            fresh = await client.get_item(item_id)  # повторная проверка владельца и цены на текущем аккаунте
            if is_quantity_item(selected) or is_quantity_item(fresh):
                return Reply(QUANTITY_ITEM_NOTICE)
            if str(fresh.get("status") or "").upper() != "APPROVED":
                return Reply("Товар уже не активен. Обновите список и выберите карточку со статусом APPROVED.")
            if fresh.get("price") is None:
                return Reply("Playerok не вернул текущую цену. Правило скидки не создано.")
            state.data.update(item_id=item_id, item_name=str(fresh.get("name") or selected.get("name") or "Товар"),
                              current_price=int(Decimal(str(fresh["price"]))))
            state.step = "percent"
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._dialog_reply(
                f"🏷 {state.data['item_name'][:100]}\nТекущая цена: {state.data['current_price']} ₽\n\n"
                "На сколько процентов снижать цену за один шаг? Пришлите число от 1 до 50.")
        except (ValueError, TypeError, InvalidOperation):
            return Reply("Не удалось прочитать товар или его цену.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(tid, error)

    async def discount_input(self, telegram_id: int, value: str) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "discount" or not self.dialog_active(tid):
            return Reply("Настройка скидки закончилась. Откройте «Цены и скидки» заново.")
        try:
            if state.step == "percent":
                percent = int(value)
                if not 1 <= percent <= 50:
                    raise ValueError
                state.data["percent"] = percent
                state.step = "interval"
                return self._dialog_reply("Через сколько часов повторять снижение цены? Пришлите число от 1 до 2160 (90 дней).")
            if state.step == "interval":
                hours = int(value)
                if not 1 <= hours <= 2160:
                    raise ValueError
                state.data["interval_hours"] = hours
                state.step = "floor"
                return self._dialog_reply(
                    f"Минимальная цена — текущая {state.data['current_price']} ₽.\n"
                    "Пришлите сумму в рублях или «прибыль 200». Во втором случае бот рассчитает защитную цену "
                    "по себестоимости и комиссии Playerok и будет повышать её, если эти значения вырастут.")
            if state.step == "floor":
                ctx = self.perms.authorize(tid, Feature.AUTOMATION_REPEAT)
                ctx, connection_id, client = await self._api(tid, Feature.EDIT_ITEMS)
                if connection_id != int(state.data.get("connection_id", 0)):
                    self._dialog.pop(tid, None)
                    return Reply("Активный аккаунт изменился. Настройте скидку заново.")
                raw_floor = value.strip()
                min_profit = None
                lower_floor = raw_floor.casefold()
                if lower_floor.startswith(("прибыль ", "profit ")):
                    _label, _, raw_profit = raw_floor.partition(" ")
                    min_profit = int(raw_profit.strip())
                    floor_input = 1
                else:
                    floor_input = raw_floor
                task = await self.pricing.add_discount(
                    ctx, client, str(state.data["item_id"]), int(state.data["percent"]),
                    int(state.data["interval_hours"]), floor_input, min_profit=min_profit,
                )
                self._dialog.pop(tid, None)
                floor_text = (f"Защитная цена по прибыли: {task.settings['min_price']} ₽; "
                              f"целевая прибыль после комиссии: {min_profit} ₽." if min_profit is not None
                              else f"Минимальная цена: {floor_input} ₽.")
                return Reply(
                    f"✅ Автоскидка №{task.id} создана.\nТовар: {state.data['item_name'][:100]}\n"
                    f"Шаг: −{state.data['percent']}% каждые {state.data['interval_hours']} ч.\n"
                    f"{floor_text}\n"
                    "Скидка будет пропущена, если товар недавно продался. Список и удаление — «Мои скидки».",
                    (("📋 Мои скидки", "m:price:discounts:"),),
                )
            return Reply("Шаг скидки устарел. Откройте настройку заново.")
        except (ValueError, PricingInputError):
            prompt = {
                "percent": "Введите целое число от 1 до 50.",
                "interval": "Введите целое число часов от 1 до 2160.",
                "floor": "Введите положительную минимальную цену или «прибыль 200». Для расчёта по прибыли задайте себестоимость и комиссию.",
            }.get(state.step, "Проверьте значение и попробуйте ещё раз.")
            return self._dialog_reply(prompt)
        except (AccessDenied, PermissionError) as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(tid, error)

    async def discount_add(self, telegram_id: int, args: str) -> Reply:
        parts = args.split()
        if len(parts) != 4:
            return Reply("Формат: /discount_add ID_ТОВАРА ПРОЦЕНТ ЧАСОВ МИН_ЦЕНА\nПример: /discount_add abc123 5 72 400")
        try:
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            ctx, _cid, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
            task = await self.pricing.add_discount(ctx, client, parts[0], parts[1], parts[2], parts[3])
            return Reply(f"✅ Правило скидки №{task.id}: −{parts[1]}% каждые {parts[2]} ч, не ниже {parts[3]} ₽. "
                         "Шаг пропускается, если товар недавно продавался.",
                         (("📋 Мои скидки", "m:price:discounts:"),))
        except (PricingInputError, ValueError) as error:
            return Reply(f"⚠️ {error}")
        except (AccessDenied, PermissionError) as error:
            return Reply(f"🚫 {error}")
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)

    async def discount_list(self, telegram_id: int) -> Reply:
        try:
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            ctx = self.perms.authorize(telegram_id, Feature.EDIT_ITEMS)
            tasks = await self.pricing.list_discounts(ctx)
        except (AccessDenied, PermissionError) as error:
            return Reply(f"🚫 {error}")
        if not tasks:
            return Reply("Правил скидок нет. Нажмите «Настроить скидку», чтобы выбрать активную карточку.",
                         (("➕ Настроить скидку", "m:price:discount:"),))
        lines = ["🏷 МОИ АВТОСКИДКИ"]
        buttons: list[tuple[str, str]] = []
        for task in tasks[:20]:
            settings = task.settings
            result = str(settings.get("last_result") or "ожидает первого шага")
            state_label = "вкл" if task.enabled else "выкл"
            lines.append(
                f"\n№{task.id} · {settings.get('item_id', '')}\n"
                f"Шаг −{settings.get('percent')}% каждые {settings.get('interval_hours')} ч; "
                f"минимум {settings.get('min_price')} ₽"
                + (f" · прибыль ≥ {settings.get('min_profit')} ₽ после комиссии" if settings.get("min_profit") is not None else "")
                + f" · {state_label}\nРезультат: {result}"
            )
            buttons.append((f"🗑 Удалить скидку №{task.id}", f"m:price:discount_delete:{task.id}"))
        buttons.append(("➕ Новая скидка", "m:price:discount:"))
        return Reply("\n".join(lines)[:3900], tuple(buttons))

    async def discount_delete(self, telegram_id: int, task_id: str) -> Reply:
        try:
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            ctx = self.perms.authorize(telegram_id, Feature.EDIT_ITEMS)
            deleted = await self.pricing.delete_discount(ctx, int(task_id))
            return Reply("✅ Правило скидки удалено." if deleted else "Правило скидки не найдено.",
                         (("📋 Мои скидки", "m:price:discounts:"),))
        except (AccessDenied, PermissionError) as error:
            return Reply(f"🚫 {error}")
        except (ValueError, TypeError):
            return Reply("Формат: /discount_del НОМЕР")

    async def recreate_retry(self, telegram_id: int) -> Reply:
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.RECREATE_ITEMS)
            rep = await self.recreate.retry_pending(ctx, client)
        except Exception as error:   # noqa: BLE001
            return await self._api_error(telegram_id, error)
        lines = [f"Повтор публикаций: завершено {len(rep['done'])}, не завершено {len(rep['failed'])}."]
        lines += [f"• {old}: {why}" for old, why in rep["failed"][:10]]
        if rep["stopped"]:
            lines.append("⛔ " + rep["stopped"])
        return Reply("\n".join(lines))

    async def recreate_old_preview(self, telegram_id: int, limit: int = 1, progress=None) -> Reply:
        """Read-only preview. Delete/create starts only after a separate per-user confirmation."""
        try:
            self._ctx(telegram_id)
            auth = self.perms.authorize(telegram_id, Feature.RECREATE_ITEMS)   # отказ по тарифу важнее ошибки формата
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        raw = str(limit).strip() or "1"
        if not raw.isdigit():
            await self._log(auth, "recreate_old_preview", "fail", f"bad_arg:{raw[:20]}")
            return Reply(f"⚠️ «{raw[:20]}» — не число. Укажите количество от 1 до {MAX_OLD_ITEMS_PER_RUN}, например: /recreate 5")
        limit = int(raw)
        if not 1 <= limit <= MAX_OLD_ITEMS_PER_RUN:
            await self._log(auth, "recreate_old_preview", "fail", f"out_of_range:{limit}")
            return Reply(f"⚠️ За один запуск — от 1 до {MAX_OLD_ITEMS_PER_RUN} товаров (вы указали {limit}).")
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.RECREATE_ITEMS)
            # Не ломаем привязку автовыдачи: ID такого товара является ключом шаблона в настройках.
            delivery_items = await asyncio.to_thread(ctx.scope.list_customer_delivery_items)
            protected_ids = {str(row["item_id"]) for row in delivery_items if str(row["item_id"]) != "*"}
            settings = await asyncio.to_thread(ctx.scope.get_settings)
            age = age_days_from_settings(settings)
            expiry_window = expiry_days_from_settings(settings)
            self._recreate_old_pending.pop(int(telegram_id), None)
            candidates, checked, truncated = await self.recreate.find_older_than(
                client, limit, protected_ids, age, ctx=ctx, progress=progress
            )
            # The Mini App previews a single card. Check copy availability
            # now, before offering an irreversible confirm that will only skip.
            # This is a read-only owner-scoped snapshot; never store private
            # delivery fields in the pending preview or return them to the UI.
            snapshot_reader = getattr(client, "get_recreate_snapshot", None)
            if limit == 1 and candidates and callable(snapshot_reader):
                snapshot = await snapshot_reader(candidates[0]["id"])
                if snapshot.get("masked"):
                    return Reply("Playerok скрыл данные для выдачи товара. Автоматическая замена невозможна, "
                                 "старая карточка сохранена. Используйте «Замена из Excel» с вашими "
                                 "исходными значениями, если замена разрешена правилами Playerok.")
                if snapshot.get("blockers"):
                    return Reply("Карточка не подходит для автоматической замены. Старая карточка сохранена. "
                                 "Причина: " + ", ".join(str(reason) for reason in snapshot["blockers"])[:400])
        except Exception as error:  # noqa: BLE001
            await self._log(auth, "recreate_old_preview", "fail", type(error).__name__)
            return await self._api_error(telegram_id, error)
        if not candidates:
            suffix = " Список ограничен 15 страницами." if truncated else ""
            return Reply(f"Активных карточек в кэше: {checked}. Не найдено карточек, у которых ориентировочно осталось не больше {expiry_window} дн. по расчётной модели 30 дней от approvalDate.{suffix}\nИзменить окно ({MIN_AGE_DAYS}–{MAX_AGE_DAYS}): /recreate_age N")

        now_mono = time.monotonic()
        self._recreate_old_pending = {key: value for key, value in self._recreate_old_pending.items()
                                      if value.get("expires_at", 0) > now_mono}
        self._recreate_old_pending[int(telegram_id)] = {
            "telegram_id": int(telegram_id), "user_id": ctx.user_id, "connection_id": connection_id,
            "items": [{"id": x["id"], "name": x["name"], "approval_date": x["approval_date"],
                       "remaining_days": x.get("remaining_days")} for x in candidates],
            "age_days": age, "expiry_days": expiry_window, "expires_at": time.monotonic() + 300,
        }
        lines = [
            f"♻️ Найдено карточек, у которых ориентировочно осталось ≤ {expiry_window} дн.: {len(candidates)}.",
            f"Проверено APPROVED-карточек: {checked}. В работу пойдут самые старые первыми.",
        ]
        if truncated:
            lines.append("⚠️ Сканирование ограничено 15 страницами — список может быть неполным.")
        lines.extend(
            f"• {x['name'][:48]} — ориентировочно {x['remaining_days']} дн. до EXPIRED "
            f"(approvalDate {x['approval_date'][:10]})" for x in candidates
        )
        lines.extend([
            "",
            "Расчёт остатка: 30 дней от approvalDate — это оценка проекта, не подтверждённый универсальный срок Playerok.",
            "Для каждого товара: создать копию со всеми данными и фото → бесплатно опубликовать → дождаться APPROVED → сверить поля → удалить старый.",
            "Старая карточка не удаляется, пока новая не опубликована и не проверена. Секретные поля не сохраняются в БД.",
            "⚠️ Это необратимая операция. Если список верный, подтвердите в течение 5 минут.",
        ])
        return Reply("\n".join(lines), (("✅ Подтвердить пересоздание", "m:recreate:confirm:"),
                                         ("❌ Отмена", "m:recreate:cancel:")))

    def recreate_running(self, telegram_id: int) -> bool:
        return int(telegram_id) in self._recreate_old_running

    async def recreate_age_set(self, telegram_id: int, raw: str = "") -> Reply:
        """/recreate_age [N]: за сколько дней до окончания срока брать APPROVED-карточки (1–29)."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.RECREATE_ITEMS)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        current = expiry_days_from_settings(await asyncio.to_thread(ctx.scope.get_settings))
        raw = (raw or "").strip()
        if not raw:
            return Reply(f"⏳ Пересоздавать, когда по расчётной модели до EXPIRED останется не больше {current} дн.\n"
                         f"Допустимо {MIN_AGE_DAYS}–{MAX_AGE_DAYS}. Изменить: /recreate_age 7")
        try:
            days = normalize_age_days(raw)
        except RecreateInputError as error:
            await self._log(ctx, "recreate_age", "fail", f"bad:{raw[:10]}")
            return Reply(f"⚠️ {error}")
        await asyncio.to_thread(ctx.scope.update_settings, {"recreate_expiry_days": days, "recreate_age_days": None})
        await self._log(ctx, "recreate_age", "ok", f"days={days}")
        return Reply(f"✅ Настроено: пересоздавать, когда расчётный остаток до EXPIRED не больше {days} дн.\n"
                     "Действует для ручного и автоматического пересоздания.")

    async def recreate_auto_create(self, telegram_id: int, args: str = "") -> Reply:
        parts = args.split()
        if not 1 <= len(parts) <= 4:
            return Reply("Формат: /recreate_auto МИНУТ [ЗА_ЗАПУСК] [ЗА_СУТКИ] [КАРАНТИН_ЧАСОВ]\nПример: /recreate_auto 360 1 3 24")
        try:
            ctx = self.perms.authorize(telegram_id, Feature.RECREATE_ITEMS)
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            task = await self.recreate_schedule.create(ctx, *parts)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (RecreateInputError, PermissionError) as error:
            return Reply(f"⚠️ {error}")
        except Exception as error:   # noqa: BLE001
            log.error("recreate_auto_create: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        s = task.settings
        return Reply(f"✅ Расписание #{task.id}: каждые {s['interval_minutes']} мин, до {s['per_run']} за запуск, до {s['per_day']} за сутки; "
                     f"карантин после ошибки {s['quarantine_hours']} ч. Отключить: /automation_off {task.id}")

    async def recreate_auto_status(self, telegram_id: int, note: str = "") -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.RECREATE_ITEMS)
            info = await self.recreate_schedule.status(ctx)
            settings = await asyncio.to_thread(ctx.scope.get_settings)
            expiry_window = expiry_days_from_settings(settings)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except PermissionError as error:
            return Reply(f"🚫 {error}")
        head = (note + "\n\n") if note else ""
        task = info["task"]
        if task is None:
            return Reply(head + f"🗓 Авто-пересоздание\nБот сам пересоздаёт карточки, которым до окончания осталось ≤ {expiry_window} дн., по расписанию: "
                         "понемногу, с остановкой при любой ошибке.\n"
                         "Условие: сначала один раз вручную выполните «🔍 Пересоздание» и проверьте результат на Playerok.\n\nВыберите режим:",
                         (("Каждые 6 ч · по 1 · до 3 в сутки", "m:recreate:auto_new:360_1_3"),
                          ("Каждые 12 ч · по 1 · до 2 в сутки", "m:recreate:auto_new:720_1_2"),
                          ("Раз в сутки · по 2", "m:recreate:auto_new:1440_2_2")))

        st = task.settings
        mins = int(st.get("interval_minutes") or 0)
        every = f"{mins // 60} ч" if mins % 60 == 0 else f"{mins} мин"
        lines = [f"🗓 Авто-пересоздание: {'🟢 работает' if task.enabled else '⏸ выключено'}",
                 f"• Запуск каждые {every}, за раз до {st.get('per_run')}, в сутки до {st.get('per_day')} (за 24 ч сделано: {info['done_24h']})",
                 f"• Берёт карточки, которым до окончания осталось ≤ {expiry_window} дн.",
                 f"• Следующий запуск: {_fmt_time(st.get('next_run_at'))}"]
        menu = [("⏸ Выключить" if task.enabled else "▶️ Включить", "m:recreate:auto_tg:"), ("🗑 Удалить расписание", "m:recreate:auto_del:")]
        if st.get("quarantine_until") and st["quarantine_until"] > self.repo.now_iso():
            lines.append(f"⛔ Пауза после ошибки до {_fmt_time(st['quarantine_until'])} (ошибок подряд: {st.get('consecutive_failures', 0)}). "
                         "Проверьте карточки на Playerok и снимите паузу.")
            menu.insert(0, ("⛔ Снять паузу", "m:recreate:auto_free:"))
        if info["blocking"]:
            lines.append(f"⏸ Запуск ждёт: {len(info['blocking'])} незавершённых операций (исход неясен — возможна копия-дубль). "
                         "Проверьте черновики на Playerok и нажмите «Повторить неудачные».")
            menu.append(("🔄 Повторить неудачные", "m:recreate:retry:"))
        if st.get("last_result"):
            lines.append(f"• Последний запуск: {st['last_result']}")
        return Reply(head + "\n".join(lines), tuple(menu))

    async def recreate_auto_action(self, telegram_id: int, action: str, arg: str = "") -> Reply:
        """Кнопки авто-режима: создать по пресету / вкл-выкл / удалить / снять паузу. Права проверяют вызываемые методы."""
        if action == "new":
            parts = (arg or "").split("_")
            if len(parts) != 3:
                return await self.recreate_auto_status(telegram_id)
            reply = await self.recreate_auto_create(telegram_id, " ".join(parts + ["24"]))
            return await self.recreate_auto_status(telegram_id, "✅ Расписание создано." if reply.text.startswith("✅") else reply.text)
        try:
            ctx = self.perms.authorize(telegram_id, Feature.RECREATE_ITEMS)
            info = await self.recreate_schedule.status(ctx)
        except (AccessDenied, PermissionError) as error:
            return Reply(f"🚫 {error}")
        task = info["task"]
        if task is None:
            return await self.recreate_auto_status(telegram_id)
        if action == "tg":
            reply = await self.automation_toggle(telegram_id, str(task.id), not task.enabled)
        elif action == "del":
            reply = await self.automation_delete(telegram_id, str(task.id))
        else:
            reply = await self.recreate_unquarantine(telegram_id)
        return await self.recreate_auto_status(telegram_id, reply.text)

    async def recreate_unquarantine(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.RECREATE_ITEMS)
            done = await self.recreate_schedule.release_quarantine(ctx)
        except (AccessDenied, PermissionError) as error:
            return Reply(f"🚫 {error}")
        return Reply("✅ Карантин снят. Запуск блокируется, пока есть незавершённые операции." if done else "Расписания нет.")

    async def recreate_ack(self, telegram_id: int, old_item_id: str) -> Reply:
        """Подтверждение ручной проверки: копия по неясной операции не создана или удалена вами. Повторное создание станет возможным."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.RECREATE_ITEMS)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        item = (old_item_id or "").strip()
        if not item or len(item) > 128 or any(ch.isspace() for ch in item):
            return Reply("Формат: /recreate_ack ID_СТАРОЙ_КАРТОЧКИ")
        changed = await asyncio.to_thread(ctx.scope.recreate_ack, item)
        await self._log(ctx, "recreate_ack", "ok" if changed else "fail", f"old={item}")
        return Reply("✅ Операция закрыта. Убедитесь, что копии (черновика) на Playerok нет — иначе при повторе будет дубль."
                     if changed else "Нечего закрывать: нужна операция в статусе started/unknown без созданной копии.")

    async def recreate_ack_dialog_confirm(self, telegram_id: int) -> Reply:
        state = self._dialog.get(int(telegram_id))
        if (not state or state.kind != "recreate_ack" or state.step != "confirm"
                or not self.dialog_active(telegram_id)):
            return Reply("Подтверждение устарело. Откройте пересоздание заново.")
        item_id = str(state.data.get("old_item_id") or "")
        result = await self.recreate_ack(telegram_id, item_id)
        self._dialog.pop(int(telegram_id), None)
        return Reply(result.text, (("🔁 Пересоздание", "m:recreate:open:"),))

    def recreate_old_cancel(self, telegram_id: int) -> Reply:
        self._recreate_old_pending.pop(int(telegram_id), None)
        return Reply("❌ Пересоздание отменено, ничего не изменено.")

    async def _log(self, ctx, operation: str, result: str, details: str = "") -> None:
        """Журнал не должен ронять операцию: итог пользователю важнее записи."""
        try:
            await asyncio.to_thread(ctx.scope.log, operation, result, details)
        except Exception as error:   # noqa: BLE001
            log.error("operation log: %s", type(error).__name__)

    async def recreate_old_confirm(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        if tid in self._recreate_old_running:
            return Reply("Пересоздание уже выполняется. Остановить: /recreate_old_stop")
        pending = self._recreate_old_pending.pop(tid, None)      # одноразово; между проверкой и add нет await → нет гонки двойного тапа
        if not pending:
            return Reply("Предпросмотр не найден или уже использован. Запустите /recreate заново.")
        if time.monotonic() > pending["expires_at"]:
            return Reply("Подтверждение истекло. Запустите /recreate ещё раз.")
        self._recreate_old_running.add(tid)
        self._recreate_old_stop.discard(tid)
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.RECREATE_ITEMS)
            if ctx.user_id != pending["user_id"] or connection_id != pending["connection_id"]:
                return Reply("Подключение Playerok изменилось. Выполните /recreate заново.")
            rep = await self.recreate.run_older_items(
                ctx, client, [x["id"] for x in pending["items"]],
                should_stop=lambda: tid in self._recreate_old_stop,
                age_days=pending.get("age_days", OLD_ITEM_AGE_DAYS),
            )
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)
        finally:
            self._recreate_old_running.discard(tid)
            self._recreate_old_stop.discard(tid)
        await self._log(ctx, "recreate_old_15d_batch", "ok" if not rep["failed"] else "fail",
                        f"done={len(rep['done'])};failed={len(rep['failed'])};skipped={len(rep['skipped'])}")
        lines = [f"♻️ Пересоздание старых товаров завершено.",
                 f"✅ Новая карточка проверена, старая удалена: {len(rep['done'])}.",
                 f"⚠️ Не завершено: {len(rep['failed'])}.",
                 f"⏭ Пропущено: {len(rep['skipped'])}."]
        lines += [f"• {old_id}: {reason}" for old_id, reason in rep["failed"][:10]]
        lines += [f"• {old_id}: {reason}" for old_id, reason in rep["skipped"][:10]]
        if rep["stopped"]:
            lines.append("⛔ " + rep["stopped"])
        return Reply("\n".join(lines))

    def recreate_old_stop(self, telegram_id: int) -> Reply:
        try:
            self.perms.authorize(telegram_id, Feature.RECREATE_ITEMS)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if int(telegram_id) not in self._recreate_old_running:
            return Reply("Сейчас пересоздание старых товаров не выполняется.")
        self._recreate_old_stop.add(int(telegram_id))
        return Reply("⏹ Остановка запрошена. Текущую карточку бот завершит безопасно и не начнёт следующую.")


    # --- дополнительные модули: автоответы, автовыдача, автоматизация ---
    async def auto_reply_toggle(self, telegram_id: int, enabled: bool) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOREPLY)
            await self.auto_replies.set_enabled(ctx, enabled)
            return Reply("✅ Автоответы включены." if enabled else "⏸ Автоответы выключены.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("auto_reply_toggle: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def auto_reply_add(self, telegram_id: int, args: str) -> Reply:
        if "=>" not in args:
            return Reply("Формат: /autoreply_add ФРАЗА => ТЕКСТ ОТВЕТА")
        contains, reply = args.split("=>", 1)
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOREPLY)
            count = await self.auto_replies.add_rule(ctx, contains, reply)
            return Reply(f"✅ Правило добавлено. Всего: {count}.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except AutoReplyInputError as error:
            return Reply(f"⚠️ {error}")
        except Exception as error:
            log.error("auto_reply_add: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def auto_reply_list(self, telegram_id: int, note: str = "") -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOREPLY)
            rules = await self.auto_replies.list_rules(ctx)
            settings = await asyncio.to_thread(ctx.scope.get_settings)
            state = "включены" if settings.get("auto_reply_enabled") is True else "выключены"
            lines = ([note, ""] if note else []) + [f"💬 Автоответы {state}. Правил: {len(rules)}."]
            lines += [f"{i}. {rule['contains'][:60]} → {rule['reply'][:100]}" for i, rule in enumerate(rules, 1)]
            menu: list[tuple[str, str]] = [
                ("💬 Выключить автоответы" if settings.get("auto_reply_enabled") is True else "💬 Включить автоответы", "m:auto:tg_ar:"),
                ("➕ Добавить правило", "m:auto:dlg:arule"),
            ]
            menu.extend((f"🗑 Удалить правило #{i}", f"m:auto:ar_del:{i}") for i in range(1, len(rules) + 1))
            if not rules:
                lines.append("Правил пока нет.")
            return Reply("\n".join(lines), tuple(menu))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

    async def auto_reply_remove(self, telegram_id: int, index: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOREPLY)
            removed = await self.auto_replies.remove_rule(ctx, int(index))
            return Reply("✅ Правило удалено." if removed else "Правило не найдено.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (ValueError, TypeError):
            return Reply("Формат: /autoreply_del НОМЕР")

    PAID_REPLY_GONE = ("ℹ️ Отдельное сообщение после оплаты убрано: текст покупателю отправляет автовыдача "
                       "(📦 Автоматизация → Автовыдача → «🌐 Общий шаблон»).")

    async def paid_reply_set(self, telegram_id: int, text: str) -> Reply:
        return Reply(self.PAID_REPLY_GONE)

    async def _paid_reply_set_legacy(self, telegram_id: int, text: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOREPLY)
            await self.auto_replies.set_paid_reply(ctx, text)
            return Reply("✅ Текст ответа после оплаты сохранён. Включите его в меню: 🤖 Автоматизация → «💳 После оплаты».")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except AutoReplyInputError as error:
            return Reply(f"⚠️ {error}")
        except Exception as error:
            log.error("paid_reply_set: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def paid_reply_toggle(self, telegram_id: int, enabled: bool) -> Reply:
        return Reply(self.PAID_REPLY_GONE)

    async def _paid_reply_toggle_legacy(self, telegram_id: int, enabled: bool) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOREPLY)
            await self.auto_replies.set_paid_reply_enabled(ctx, enabled)
            return Reply("✅ Ответ после оплаты включён." if enabled else "⏸ Ответ после оплаты выключен.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except AutoReplyInputError as error:
            return Reply(f"⚠️ {error}")
        except Exception as error:
            log.error("paid_reply_toggle: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def auto_confirm_toggle(self, telegram_id: int, enabled: bool, *,
                                  expected_connection_id: int | None = None) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_CONFIRM)
            if ctx.scope.connection_id is None or (expected_connection_id is not None
                    and ctx.scope.connection_id != expected_connection_id):
                return Reply("⚠ Выберите нужный аккаунт Playerok и повторите изменение настройки.")
            await self.auto_confirm.set_enabled(ctx, enabled)
            qualifier = "включено" if enabled else "выключено"
            return Reply(f"✅ Проверка статуса {qualifier}. Автоматическое изменение статуса приостановлено: "
                         "право на эти переходы и фактическое выполнение нужно подтвердить отдельно. "
                         "Завершите заказ вручную в Playerok после выполнения; получение подтверждает покупатель.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except ValueError:
            return Reply("⚠ Выберите проверенный подключённый аккаунт Playerok и повторите изменение настройки.")
        except Exception as error:
            log.error("auto_confirm_toggle: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    # --- Excel: TTL режима загрузки (сами Excel-сценарии — в bot/services/excel_ops.py) ---
    EXCEL_UPLOAD_TTL = timedelta(minutes=15)

    # --- действия с покупателем из уведомлений Playerok ---


    async def mark_all_read(self, telegram_id: int) -> Reply:
        """Профиль → «Прочитать все сообщения»: только чаты своего подключения; итог сверяется со счётчиком Playerok."""
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
            before = await client.count_unread_chats()
            if before == 0:
                return Reply("✅ Непрочитанных чатов нет.")
            result = await client.mark_all_chats_read()
        except Exception as error:   # noqa: BLE001
            return await self._api_error(telegram_id, error)
        left = result["unread_left"]
        ok = result["failed"] == 0 and left == 0
        self.repo.log(ctx.user_id, "mark_all_read", "ok" if ok else "fail",
                      f"marked={result['marked']} failed={result['failed']} left={left}")
        tail = "" if ok else f"\n⚠️ Не удалось: {result['failed']}; осталось непрочитанных чатов: {left if left >= 0 else 'неизвестно'}. Повторите позже."
        total = f" из {before}" if before >= 0 else ""
        return Reply(f"📨 Прочитано чатов: {result['marked']}{total}.{tail}")

    # --- утренний дайджест ---

    # --- диалоги вместо /cmd арг… ---
    def dialog_active(self, telegram_id: int) -> bool:
        state = self._dialog.get(int(telegram_id))
        if state is None:
            return False
        if self.repo.clock() >= state.expires:
            self._dialog.pop(int(telegram_id), None)
            return False
        return True

    def dialog_uses_menu_panel(self, telegram_id: int) -> bool:
        """Диалоги из меню заменяют текст текущего экрана, а не создают цепочку сообщений."""
        state = self._dialog.get(int(telegram_id))
        return bool(state and state.kind != "buyer_reply" and self.dialog_active(telegram_id))

    def dialog_keeps_input(self, telegram_id: int, text: str | None = None) -> bool:
        """Обращение сохраняется в БД и админ-панели, но не остаётся в чате пользователя."""
        return False

    def _dialog_reply(self, text: str, options: tuple[tuple[str, str], ...] = ()) -> Reply:
        return Reply(text, options + _CANCEL)


    # --- мастер выставления: данные карточки целиком зашифрованы в SecretStore ---

    async def _listing_create_copy_draft(self, ctx: UserContext, connection_id: int, snapshot: dict) -> int:
        payload = {"mode": "copy", "step": "copy_preview", "source_item_id": str(snapshot.get("id") or ""),
                   "clone_snapshot": snapshot}
        ref = await asyncio.to_thread(self.connections.secrets.put, ctx.user_id,
                                      json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        return await asyncio.to_thread(ctx.scope.listing_draft_create, connection_id,
                                       str(snapshot.get("id") or ""), ref)


    async def rules_write_template(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            await asyncio.to_thread(ctx.scope.update_settings, {
                "excel_upload_mode": "rules", "excel_upload_started_at": self.repo.now_iso(),
            })
            return Reply(
                "📄 Шаблон массового выставления готов.\nЗаполните только лист «Правила» и отправьте файл сюда. "
                "Одна строка задаёт количество товаров за запуск, а интервал — повтор по расписанию. "
                "Сначала будет предпросмотр; создание начнётся только после подтверждения."
                , document=await asyncio.to_thread(build_rules_template_workbook),
                document_name="playerok_listing_rules.xlsx",
            )
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("rules_write_template: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def rules_status(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            tasks = await self.listing_schedule.status(ctx)
            if not tasks:
                return Reply("📋 Правил пока нет. Создайте их через массовое копирование или Excel-шаблон.")
            lines = ["📋 МОИ ПРАВИЛА ВЫСТАВЛЕНИЯ"]
            buttons: list[tuple[str, str]] = []
            connections = ctx.scope.list_connections(include_disabled=True)
            connection_positions = {row.id: index for index, row in enumerate(connections, 1)}
            for task in tasks[:20]:
                st = task.settings
                key = str(st.get("rule_key") or "")
                connection_id = int(st.get("connection_id", ctx.scope.connection_id or 0) or 0)
                account = next((row for row in connections if row.id == connection_id), None)
                account_name = (account_label(account, connection_positions.get(connection_id, 1))
                                if account is not None and len(connections) > 1 else "")
                if account is not None and account.status == "disabled":
                    account_name += " (отключён)"
                account_line = f"\n  🏪 {account_name}" if account_name else ""
                state_label = str(st.get("state_label") or LISTING_RULE_STATE_LABELS.get(st.get("state"), "—"))
                nxt = str(st.get("next_run_at") or "—").replace("T", " ").replace("Z", " UTC")
                interval = int(st.get("interval_minutes") or 0)
                interval_label = f"каждые {interval} мин." if interval else "один раз"
                lines.append(f"\n• {key} — {state_label}{account_line}\n  {st.get('per_run', 0)} шт./запуск · {interval_label}\n  Следующий: {nxt}")
                task_arg = f"id_{task.id}"
                suffix = f" {account_name[:10]}" if account_name else ""
                if task.enabled:
                    buttons.append((f"⏹ Стоп {key[:12]}{suffix}", f"m:listing:rules_stop:{task_arg}"))
                elif st.get("state") != "finished":
                    buttons.append((f"▶️ Продолжить {key[:10]}{suffix}", f"m:listing:rules_resume:{task_arg}"))
                buttons.append((f"🗑 Удалить {key[:12]}{suffix}", f"m:listing:rules_delete:{task_arg}"))
            buttons.append(("📥 Скачать журнал Excel", "m:listing:rules_log:"))
            return self._dialog_reply("\n".join(lines), tuple(buttons))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("rules_status: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def rules_control(self, telegram_id: int, action: str, key: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if action == "stop":
                ok = await self.listing_schedule.stop(ctx, key)
                text = f"⏹ Правило «{key}» остановлено." if ok else "Правило не найдено."
            elif action == "resume":
                text = await self.listing_schedule.resume(ctx, key)
            elif action == "delete":
                ok = await self.listing_schedule.delete(ctx, key)
                if not ok:
                    return Reply("Правило не найдено или уже удалено.",
                                 (("📋 Обновить список", "m:listing:rules_status:"),))
                # Обновляем экран сразу: пользователь видит, что правило исчезло из списка.
                refreshed = await self.rules_status(telegram_id)
                return Reply(f"🗑 Правило «{key}» удалено.\n\n{refreshed.text}", refreshed.menu)
            else:
                return Reply("Неизвестная команда правила.")
            return Reply(text, (("📋 Обновить список", "m:listing:rules_status:"),))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("rules_control: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def rules_log(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            tasks = await self.listing_schedule.status(ctx)
            data = await asyncio.to_thread(build_rules_log_workbook,
                                           [{"settings": dict(t.settings)} for t in tasks])
            return Reply("📥 Журнал правил и история запусков.", document=data,
                         document_name="playerok_listing_rules_log.xlsx")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("rules_log: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def dialog_start(self, telegram_id: int, kind: str) -> Reply:
        feature = DIALOG_FEATURE.get(kind)
        if feature is None:
            return Reply("Эта кнопка устарела. Откройте меню: /start")
        try:
            ctx = self.perms.authorize(telegram_id, feature)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if self.awaiting_input(telegram_id):
            return Reply("Сейчас идёт подключение аккаунта. Завершите его или отправьте /cancel.")
        tid = int(telegram_id)
        expires = self.repo.clock() + DIALOG_TTL
        if kind == "cost":
            try:
                binding = await asyncio.to_thread(ctx.scope.manual_cost_binding, ctx.telegram_id,
                                                  ctx.team_role, ctx.plan.value, ctx.is_owner)
                sales = await asyncio.to_thread(build_costing_sales_list, ctx.scope)
            except DealCostScopeChanged:
                self._dialog.pop(tid, None)
                return Reply(_COST_SCOPE_CHANGED)
            self._dialog[tid] = _Dialog(kind, "deal", expires, {"binding": binding})
            return self._dialog_reply(f"{self._cost_store_label(binding)}\n\n{sales}\n\n💵 Пришлите ID сделки из списка.")
        first = {"edit": "item", "price": "item", "age": "days", "bulk": "ids",
                 "arule": "phrase", "ptext": "text", "cdadd": "item", "cdall": "payload",
                 "cdname": "phrase", "cdlimit": "item", "autotask": "interval",
                 "wdfee": "wd", "costdef": "value", "recreate_ack": "item"}[kind]
        self._dialog[tid] = _Dialog(kind, first, expires, {"id": "*"} if kind == "cdall" else {})
        prompts = {"arule": "💬 Новое правило автоответа\nПришлите фразу, которую искать в сообщении покупателя (например: как получить).",
                   "ptext": "💳 Пришлите текст, который уйдёт покупателю сразу после оплаты.",
                   "cdadd": "📦 Автовыдача для конкретных товаров\nПришлите один или несколько ID товаров (через пробел, запятую или с новой строки).",
                   "cdall": "🌐 Общий шаблон автовыдачи — для всех товаров, у которых нет своего.\nПришлите текст выдачи (логин/пароль/ключ). Я сохраню его зашифрованно и удалю ваше сообщение.",
                   "cdname": "🔎 Автовыдача по названию\nПришлите часть названия товара, например: Telegram Premium.",
                   "cdlimit": "🔢 Лимит выдач\nПришлите ID товара (или * для общего шаблона).",
                   "autotask": "⏱ Новое расписание перевыставления EXPIRED\nКак часто проверять товары? Интервал от 15 до 1440 минут.",
                   "bulk": "🧰 Массовое изменение до 50 своих карточек\nПришлите ID через запятую, пробел или с новой строки. Сначала будет предпросмотр; изменения — только после отдельного подтверждения.",
                   "costdef": "💵 Общая себестоимость — настройка защитной цены, не пересчёт истории продаж.\nПришлите число (например 150) или off, чтобы убрать. Для истории укажите себестоимость сделки или выбранного товара.",
                   "wdfee": "🏦 Комиссия вывода зависит от карты и страны. Пришлите процент (например 3 или 1.5); 0 — без комиссии.",
                   "recreate_ack": "⚠️ Снятие блокировки неизвестной операции\nПришлите ID СТАРОЙ карточки. Продолжить можно только после проверки на Playerok: копии (черновика) не должно быть."}
        if kind in prompts:
            return self._dialog_reply(prompts[kind])
        if kind in ("edit", "price"):
            title = "✏️ Изменить карточку" if kind == "edit" else "💲 Изменить цену"
            return self._dialog_reply(f"{title}\nПришлите полный ID товара из строки 🆔 в разделе «📋 Список».")
        current = expiry_days_from_settings(await asyncio.to_thread(ctx.scope.get_settings))
        presets = tuple((f"{n} дн.", f"m:dlg:pick:{n}") for n in (3, 7, 10, 15, 20, 29))
        return self._dialog_reply(
            f"⏳ За сколько дней до предполагаемого EXPIRED начинать пересоздание?\n"
            f"Расчётная модель — 30 дней от approvalDate. Сейчас: не больше {current} дн.\n"
            f"Выберите или пришлите число {MIN_AGE_DAYS}–{MAX_AGE_DAYS}.", presets
        )

    def dialog_cancel(self, telegram_id: int) -> Reply:
        self._dialog.pop(int(telegram_id), None)
        return Reply("❌ Отменено, ничего не изменено.")

    def dialog_needs_progress(self, telegram_id: int) -> bool:
        state = self._dialog.get(int(telegram_id))
        return bool(state and state.kind == "edit" and state.step == "value" and self.dialog_active(telegram_id))

    async def dialog_input(self, telegram_id: int, text: str, progress=None) -> Reply:
        """Следующий шаг диалога. Итоговое действие выполняют обычные методы сервиса (со своей проверкой прав и журналом)."""
        tid = int(telegram_id)
        if not self.dialog_active(tid):
            return Reply("Диалог закончился. Начните заново из меню: /start")
        state, value = self._dialog[tid], (text or "").strip()
        if not value:
            return self._dialog_reply("Пришлите текстом значение.")
        state.expires = self.repo.clock() + DIALOG_TTL
        kind, step = state.kind, state.step

        if kind == "cost":
            return await asyncio.to_thread(self._cost_dialog_input, tid, state, value)

        if kind == "catalog_search":
            if len(value) < 2 or len(value) > 100:
                return self._dialog_reply("Введите от 2 до 100 символов.")
            self._dialog.pop(tid, None)
            return await self.listing_catalog_start(tid, value)

        if kind == "owner_generate":
            args = value.split()
            if not 1 <= len(args) <= 3:
                return self._dialog_reply("Формат: ТАРИФ ДНЕЙ КОЛИЧЕСТВО. Например: PRO 30 5.")
            reply = await asyncio.to_thread(self.generate, tid, *args)
            if reply.text.startswith("🎫"):
                self._dialog.pop(tid, None)
                return Reply(reply.text, (("👑 Админ-панель", "m:admin:open:"),))
            return self._dialog_reply(reply.text + "\nПришлите параметры ещё раз или нажмите «Отмена».")

        if kind == "owner_user":
            if not re.fullmatch(r"[1-9]\d{0,19}", value):
                return self._dialog_reply("Telegram ID должен быть положительным числом. Пришлите ещё раз.")
            reply = await asyncio.to_thread(self.owner_user, tid, value)
            if not reply.text.startswith("👤"):
                return self._dialog_reply(reply.text + "\nПришлите другой Telegram ID или нажмите «Отмена».")
            self._dialog.pop(tid, None)
            return reply

        if kind == "owner_extend":
            args = value.split()
            if not 1 <= len(args) <= 2:
                return self._dialog_reply("Формат: ДНЕЙ [ТАРИФ], например 30 PRO.")
            reply = await asyncio.to_thread(self.owner_extend, tid, str(state.data.get("target", "")), *args)
            if reply.text.startswith("✅"):
                self._dialog.pop(tid, None)
                refreshed = await asyncio.to_thread(self.owner_user, tid, str(state.data.get("target", "")))
                return Reply(reply.text + "\n\n" + refreshed.text, refreshed.menu)
            return self._dialog_reply(reply.text + "\nПришлите параметры ещё раз или нажмите «Отмена».")

        if kind == "owner_setplan":
            reply = await asyncio.to_thread(self.owner_setplan, tid, str(state.data.get("target", "")), value)
            if reply.text.startswith("✅"):
                self._dialog.pop(tid, None)
                refreshed = await asyncio.to_thread(self.owner_user, tid, str(state.data.get("target", "")))
                return Reply(reply.text + "\n\n" + refreshed.text, refreshed.menu)
            return self._dialog_reply(reply.text + "\nПришлите START, PRO или ULTRA.")

        if kind == "recreate_ack":
            if step != "item" or len(value) > 128 or any(ch.isspace() for ch in value):
                return self._dialog_reply("ID старой карточки — одно значение до 128 символов. Пришлите ещё раз.")
            state.data["old_item_id"], state.step = value, "confirm"
            return self._dialog_reply(
                f"⚠️ Подтвердите ручную проверку карточки {value}.\n"
                "Вы проверили на Playerok, что соответствующей копии (включая черновики) нет? "
                "Если копия существует, НЕ подтверждайте: это может разрешить повторное создание дубля.",
                (("✅ Проверил — закрыть операцию", "m:recreate:ack_confirm:"),)
            )

        if kind == "listing":
            return await self.listing_input(tid, value)
        if kind == "discount":
            return await self.discount_input(tid, value)
        if kind == "price_sale":
            return await self.price_sale_input(tid, value)
        if kind == "listing_bulk":
            return await self.listing_bulk_input(tid, value)
        if kind == "watch_add":
            return await self.competitor_watch_input(tid, value)
        if kind == "item_organize":
            parts = [part.strip() for part in value.split("|", 2)]
            if len(parts) != 3:
                return self._dialog_reply("Формат: ПАПКА | ТЕГИ через запятую | ЗАМЕТКА. Используйте дефис для очистки поля.")
            folder = "" if parts[0] == "-" else parts[0]
            tags = [] if parts[1] == "-" else [tag.strip() for tag in parts[1].split(",") if tag.strip()]
            note = "" if parts[2] == "-" else parts[2]
            if len(folder) > 40 or len(tags) > 12 or any(len(tag) > 32 for tag in tags) or len(note) > 300:
                return self._dialog_reply("Лимиты: папка 40 символов, до 12 тегов по 32 символа, заметка 300 символов.")
            try:
                ctx = self.perms.authorize(tid, Feature.ITEMS_LIST)
                item_id = str(state.data.get("item_id") or "")
                await asyncio.to_thread(ctx.scope.item_organization_save, item_id,
                                        str(state.data.get("name") or ""), folder, tags, note)
                await asyncio.to_thread(ctx.scope.log, "item_organization", "ok", f"item_id={item_id}")
                self._dialog.pop(tid, None)
                return Reply("✅ Категория, теги и заметка сохранены.")
            except AccessDenied as error:
                self._dialog.pop(tid, None)
                return Reply(f"🚫 {error}")
            except Exception as error:
                log.warning("item_organization_save: %s", type(error).__name__)
                return self._dialog_reply(GENERIC_ERROR)

        if kind == "license":
            if len(value) > 128:
                return self._dialog_reply("Код слишком длинный. Пришлите ключ ещё раз или нажмите «Отмена».")
            reply = await asyncio.to_thread(self.activate, tid, value)
            if reply.text == BAD_CODE:
                since = self.repo.clock() - timedelta(seconds=self.config.activation_window_seconds)
                failures = self.repo.count_recent(
                    self.repo.find_user_by_telegram_id(tid).id, "license_activate", "fail", since
                )
                if failures >= self.config.activation_max_failures:
                    self._dialog.pop(tid, None)
                    return Reply("🔒 Слишком много неудачных попыток. Повторите позже.")
                return self._dialog_reply(f"{BAD_CODE}\nПришлите правильный ключ ещё раз или нажмите «Отмена».")
            self._dialog.pop(tid, None)
            return reply

        if kind == "listing_from":
            reply = await self.excel_write_template_from_item(tid, value)
            if reply.document is not None:
                self._dialog.pop(tid, None)
                return reply
            return self._dialog_reply(
                f"{reply.text}\n\nПришлите другую ссылку/ID или нажмите «Отмена»."
            )

        if kind == "feedback":
            if len(value) > 2000:
                return self._dialog_reply("Сообщение слишком длинное. Максимум 2000 символов.")
            try:
                ctx = self.perms.authorize_basic(tid)
            except AccessDenied as error:
                self._dialog.pop(tid, None)
                return Reply(f"🚫 {error}")
            feedback_kind = str(state.data.get("kind") or "other")
            safe_value = sanitize_feedback_message(value)
            feedback_id = await asyncio.to_thread(ctx.scope.submit_feedback, feedback_kind, safe_value)
            await asyncio.to_thread(ctx.scope.log, "feedback_submit", "ok", f"id={feedback_id};kind={feedback_kind}")
            self._dialog.pop(tid, None)
            if self.feedback_notify is not None:
                try:
                    await self.feedback_notify(tid, feedback_id, feedback_kind, safe_value)
                except Exception as error:  # noqa: BLE001 — обращение уже сохранено в БД
                    log.warning("feedback_notify: %s", type(error).__name__)
            return Reply("✅ Спасибо! Обращение сохранено и передано владельцу сервиса.")

        if kind == "buyer_reply":
            if len(value) > 2000:
                return self._dialog_reply("Сообщение слишком длинное. Максимум 2000 символов; пришлите короче.")
            reply = await self.buyer_send_message(tid, str(state.data.get("chat_id") or ""), value)
            if reply.text.startswith("✅"):
                self._dialog.pop(tid, None)
                return reply
            return self._dialog_reply(reply.text + "\n\nПопробуйте ещё раз или нажмите «Отмена».")

        if kind == "autotask":
            if step == "interval":
                if not value.isdigit():
                    return self._dialog_reply("Интервал — целое число минут от 15 до 1440. Пришлите ещё раз.")
                state.data["interval"], state.step = value, "limit"
                return self._dialog_reply("Сколько EXPIRED-товаров перевыставлять за один запуск? От 1 до 20.")
            reply = await self.automation_add(tid, str(state.data.get("interval", "")), value)
            if reply.text.startswith("✅"):
                self._dialog.pop(tid, None)
                return await self.automation_list(tid, reply.text)
            return self._dialog_reply(reply.text + "\n\nПришлите количество ещё раз или нажмите «Отмена».")

        if kind == "cdname":
            if step == "phrase":
                if len(value) < 2 or len(value) > 100:
                    return self._dialog_reply("Укажите от 2 до 100 символов названия.")
                state.data["name"], state.step = value, "payload"
                return self._dialog_reply("Теперь пришлите текст или ссылку для выдачи. Сообщение будет удалено, шаблон сохранится зашифрованно.")
            reply = await self.customer_delivery_add_by_name(tid, str(state.data.get("name", "")), value)
            if reply.text.startswith("✅"):
                self._dialog.pop(tid, None)
                return await self.customer_delivery_list(tid, reply.text)
            return self._dialog_reply(reply.text + "\n\nПришлите текст ещё раз или нажмите «Отмена».")

        if kind == "bulk":
            if step == "ids":
                ids = [part for part in re.split(r"[\s,;]+", value) if part]
                if not 1 <= len(ids) <= 50 or len(set(ids)) != len(ids) or any(len(item_id) > 128 for item_id in ids):
                    return self._dialog_reply("Нужно от 1 до 50 уникальных ID без пробелов внутри. Пришлите их ещё раз.")
                state.data["ids"], state.step = ",".join(ids), "field"
                return self._dialog_reply("Что изменить?", tuple((label, f"m:dlg:pick:{key}") for key, label in EDIT_FIELDS.items()))
            if step == "value":
                reply = await self.bulk_edit_preview(tid, str(state.data.get("ids", "")),
                                                     str(state.data.get("field", "")), value)
                if reply.text.startswith("🧰 Предварительный просмотр"):
                    self._dialog.pop(tid, None)
                    return reply
                return self._dialog_reply(reply.text + "\n\nПришлите значение ещё раз или нажмите «Отмена».")

        if kind == "cdlimit":
            if step == "item":
                if len(value) > 128 or any(ch.isspace() for ch in value):
                    return self._dialog_reply("ID товара — одно слово (до 128 символов). Пришлите ещё раз.")
                state.data["id"], state.step = value, "limit"
                return self._dialog_reply("Пришлите лимит: число выдач или off, чтобы снять ограничение. Можно добавить порог предупреждения, например: 20 5.")
            reply = await self.customer_delivery_limit(tid, f"{state.data.get('id', '')} {value}")
            if reply.text.startswith("✅"):
                self._dialog.pop(tid, None)
                return await self.customer_delivery_list(tid, reply.text)
            return self._dialog_reply(reply.text + "\n\nПришлите лимит ещё раз или нажмите «Отмена».")

        if kind in ("arule", "ptext", "wdfee", "cdadd", "cdall", "costdef"):
            reply = None
            if kind == "arule" and step == "phrase":
                state.data["phrase"], state.step = value, "reply"
                return self._dialog_reply("Теперь пришлите текст ответа.")
            if kind == "cdadd" and step == "item":
                if len(value) > 4000:
                    return self._dialog_reply("Слишком длинный список ID. Пришлите ещё раз.")
                state.data["id"], state.step = value, "payload"
                return self._dialog_reply("Пришлите текст выдачи. Я сохраню его зашифрованно и удалю ваше сообщение из чата.")
            if kind == "arule":
                reply = await self.auto_reply_add(tid, f"{state.data['phrase']} => {value}")
            elif kind == "ptext":
                reply = await self.paid_reply_set(tid, value)
            elif kind == "wdfee":
                reply = await asyncio.to_thread(self.set_withdraw_fee, tid, value)
            elif kind == "costdef":
                reply = await asyncio.to_thread(self.set_default_cost, tid, value)
            else:
                reply = await self.customer_delivery_add(tid, state.data["id"], value)
            if reply.text.startswith("✅"):
                self._dialog.pop(tid, None)
                return reply
            return self._dialog_reply(reply.text + "\n\nПришлите ещё раз или нажмите «Отмена».")

        if step in ("item", "deal"):
            if len(value) > 128 or any(ch.isspace() for ch in value):
                return self._dialog_reply("ID — одно слово без пробелов (до 128 символов). Пришлите ещё раз.")
            state.data["id"] = value
            if kind == "edit":
                state.step = "field"
                return self._dialog_reply("Что изменить?", tuple((label, f"m:dlg:pick:{key}") for key, label in EDIT_FIELDS.items()))
            state.step = "price" if kind == "price" else "cost"
            return self._dialog_reply("Пришлите новую цену." if kind == "price" else "Пришлите себестоимость (число).")
        if step == "field":
            field = value.lower()
            if field not in EDIT_FIELDS:
                return self._dialog_reply("Выберите: название, цена или описание.",
                                          tuple((label, f"m:dlg:pick:{key}") for key, label in EDIT_FIELDS.items()))
            state.data["field"], state.step = field, "value"
            return self._dialog_reply(f"Пришлите новое значение: {EDIT_FIELDS[field].lower()}.")

        if step == "days":
            reply = await self.recreate_age_set(tid, value)
        elif kind == "edit":
            reply = await self.edit_item(tid, state.data["id"], state.data["field"], value, progress=progress)
        elif kind == "price":
            reply = await self.price_set(tid, f"{state.data['id']} {value}")
        else:
            self._dialog.pop(tid, None)
            return Reply("Диалог устарел. Откройте меню заново.")
        if reply.text.startswith("✅"):
            self._dialog.pop(tid, None)
            return reply
        return self._dialog_reply(reply.text + "\n\nПришлите значение ещё раз или нажмите «Отмена».")

    async def callback_async(self, telegram_id: int, key: str) -> Reply:
        """Кнопки, которым нужны запросы к Playerok; остальные — в синхронном callback()."""
        if key.startswith("bulk_go_"):
            return await self.bulk_edit_confirm(telegram_id, key[8:])
        if key.startswith("bulk_cancel_"):
            return self.bulk_edit_cancel(telegram_id, key[12:])
        if key == "stats" or key.startswith("stats_") or key == "profit" or key.startswith("profit_"):
            await self.ensure_sync(telegram_id)
        if key == "products":
            return await self.items_list(telegram_id)
        if key.startswith("items_") and "_" in key[6:]:
            status, page = key[6:].rsplit("_", 1)
            return await self.items_list(telegram_id, status, page)
        if key == "relist":
            return await self.relist_preview(telegram_id)
        if key == "relist_go":
            return await self.relist_run(telegram_id)
        return await asyncio.to_thread(self.callback, telegram_id, key)


    # --- команды владельца ---
    def generate(self, telegram_id: int, plan: str, days: str = "30", count: str = "1") -> Reply:
        try:
            plan_value = Plan(str(plan).strip().upper())
            days_value, count_value = int(days), int(count)
        except (ValueError, TypeError):
            return Reply("Формат: /generate ТАРИФ ДНЕЙ КОЛИЧЕСТВО\nТариф: START, PRO или ULTRA. Пример: /generate PRO 30 5")
        try:
            codes = self.licenses.generate(telegram_id, plan_value, days_value, count_value)
        except AccessDenied:
            return Reply("🚫 Команда доступна только владельцу.")
        except ValueError:
            return Reply("Недопустимый срок (1–3660 дней) или количество (1–100).")
        except Exception as error:   # noqa: BLE001
            log.error("generate: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        return Reply(f"🎫 {plan_value.value}, {days_value} дн. Коды показаны один раз:\n\n" + "\n".join(codes))

    def set_blocked(self, telegram_id: int, target_telegram_id: str, blocked: bool) -> Reply:
        try:
            target_tid = int(target_telegram_id)
        except (ValueError, TypeError):
            return Reply("Формат: /block TELEGRAM_ID или /unblock TELEGRAM_ID")
        try:
            self.perms.require_owner(telegram_id)
            target = self.repo.find_user_by_telegram_id(target_tid)
            if target is None:
                return Reply("Пользователь не найден.")
            self.users.set_blocked(telegram_id, target.id, blocked)
        except AccessDenied as error:
            return Reply("🚫 Команда доступна только владельцу." if error.code == "not_owner" else f"🚫 {error}")
        return Reply("🚫 Пользователь заблокирован." if blocked else "✅ Пользователь разблокирован.")
