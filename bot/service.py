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
import inspect
import json
import logging
import math
import re
import secrets
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import Config
from core.connections import (ClientAuthError, ClientForbidden, ClientItemNotFound, ClientItemNotOwned,
                              ClientNotSent, ClientRateLimited, ClientTransientError, ClientValidationError,
                              ConnectionManager, ConnectionNotFound)
from core.secret_store import SecretStoreError
from playerok.auth import AuthFlowError, OtpRejected, TwoFactorRequired
from core.permissions import AccessDenied, FEATURE_MIN_PLAN, Feature, PermissionService, UserContext
from core.subscriptions import ActivationLocked, LicenseService
from core.users import UserService
from database.models import Plan
from database.repository import account_label
from modules.statistics import build_report
from modules.profit import COMMISSION_RATES, build_costing_sales_list, build_profit_report
from modules.provider_comparison import compare_cached_provider_catalogs
from modules.excel import (ExcelInputError, MAX_ROWS as EXCEL_MAX_ROWS, build_items_workbook,
                           build_import_template_workbook, build_import_report_workbook, build_deals_workbook,
                           parse_creation_workbook, parse_recreation_workbook, parse_items_workbook,
                           parse_items_edit_workbook, read_items_export_status, reconcile_items,
                           extract_playerok_item_id, extract_playerok_item_ref, derive_excel_key,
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
from database.repository import (ConnectionConflictError, ConnectionLimitError, LicenseAlreadyUsed, LicenseNotFound,
                                 LicenseRevoked, Repository, UserBlockedError, iso)

log = logging.getLogger(__name__)

BOT_VERSION = "stage129-stage2-functions-hardened"
GENERIC_ERROR = "⚠️ Не удалось выполнить операцию. Повторите позже."
DENIED_OWNER = "🚫 Команда доступна только владельцу."
ITEM_STATUS_RE = re.compile(r"^[A-Z_]{3,30}$")
ITEMS_PAGE, ITEMS_MAX_PAGE = 20, 25
EXCEL_DUPLICATE_DETAILS_LIMIT = 10  # один стандартный пакет; полный поиск — отдельная кнопка «Дубли»
BAD_CODE = "❌ Код недействителен или уже использован."
FEEDBACK_SECRET_LABEL_RE = re.compile(
    r"(?i)\b(password|пароль|token|токен|api[_ -]?key|secret|секрет|license|лицензия|"
    r"код(?:\s+(?:активации|подтверждения))?)\s*([:=#])\s*([^\s,;]+)"
)
FEEDBACK_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
FEEDBACK_TELEGRAM_TOKEN_RE = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,189}\.[^@\s]{2,}$")


def sanitize_feedback_message(value: str) -> str:
    """Не сохраняет распространённые форматы паролей, кодов и API-токенов."""
    text = str(value or "").strip()
    text = FEEDBACK_SECRET_LABEL_RE.sub(r"\1\2[скрыто]", text)
    text = FEEDBACK_BEARER_RE.sub("Bearer [скрыто]", text)
    return FEEDBACK_TELEGRAM_TOKEN_RE.sub("[токен скрыт]", text)
CODE_RE = re.compile(r"^\d{4,8}$")
LOGIN_TTL = timedelta(minutes=10)
OTP_SEND_MAX = 3          # запросов кода за окно CONNECT_WINDOW на пользователя
CONNECT_MAX_FAILURES, CONNECT_WINDOW = 5, timedelta(minutes=10)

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
    Feature.AUTO_CONFIRM: "Автоподтверждение сделок",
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


@dataclass
class _Login:
    step: str                 # "email" -> "code" -> (при 2FA) "twofactor"
    expires: object
    session: object = None    # OtpSession; живёт только в памяти
    reauth_id: int | None = None   # подключение с отклонённым доступом, которое нужно заменить


DIALOG_TTL = timedelta(minutes=10)
BULK_DESC_MAX = 100  # потолок одной операции /bulk_desc; /bulk_edit ограничен 50 карточками
_DESC_MODES = {"replace": "replace", "заменить": "replace", "append": "append", "добавить": "append",
               "prepend": "prepend", "начало": "prepend"}
BULK_DESC_HELP = ("📝 Массовое изменение описания (ULTRA)\n"
                  "/bulk_desc РЕЖИМ ВЫБОР | ТЕКСТ\n"
                  "Режим: replace (заменить), append (дописать в конец), prepend (добавить в начало).\n"
                  "Выбор: часть названия (от 3 символов) или id:ID1,ID2.\n"
                  "Пример: /bulk_desc replace +888 | Новое описание…\n"
                  f"До {BULK_DESC_MAX} товаров за раз; сначала предпросмотр, изменения — после подтверждения.")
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
_CANCEL = (("❌ Отмена", "m:dlg:cancel:"),)


@dataclass
class _Dialog:
    """Пошаговый ввод вместо /cmd арг…; только в памяти, живёт DIALOG_TTL. Права проверяются при старте и при выполнении."""
    kind: str
    step: str
    expires: object
    data: dict


def _schedule_close(session) -> None:
    if session is None:
        return
    try:
        asyncio.get_running_loop().create_task(session.close())
    except RuntimeError:
        pass


@dataclass(frozen=True)
class Reply:
    text: str
    menu: tuple[tuple[str, str], ...] = ()      # (подпись кнопки, callback-идентификатор)
    delete_source: bool = False                  # попросить обвязку удалить сообщение пользователя
    document: bytes | None = None                # готовый файл для отправки пользователю
    document_name: str = "export.xlsx"
    photo: bytes | str | None = None              # bytes из загрузки Telegram или URL фото Playerok
    photo_name: str = "listing-preview.jpg"


def _safe_traceback(error: BaseException) -> str:
    """Только файлы/строки/функции: без текста ошибки и локальных значений (email/OTP/cookies)."""
    import traceback

    frames = traceback.extract_tb(error.__traceback__)
    return " <- ".join(f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}:{frame.name}" for frame in frames[-8:]) or "no-traceback"


def _safe_error_detail(error: BaseException) -> str:
    """Короткая диагностическая деталь без email, OTP и значений секретов."""
    status = getattr(error, "status_code", None)
    code = str(getattr(error, "code", "") or "")
    if isinstance(status, int):
        code = re.sub(r"[^A-Za-z0-9_.-]", "", code)[:48]
        return f"HTTP_{status}" + (f"_{code}" if code else "")
    if isinstance(error, (TypeError, AttributeError, ImportError, ModuleNotFoundError,
                          OSError, RuntimeError)):
        detail = str(error)[:180]
        detail = re.sub(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", "[email]", detail, flags=re.I)
        detail = re.sub(r"\b\d{4,8}\b", "[code]", detail)
        detail = re.sub(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", "[credential]", detail)
        detail = re.sub(r"(?i)\b(token|access|refresh|cookie|secret|password|authorization)\b\s*[:=]\s*[^\s,;]+",
                        r"\1=[hidden]", detail)
        detail = re.sub(r"[A-Za-z0-9_-]{32,}", "[credential]", detail)
        return re.sub(r"\s+", " ", detail).strip()[:140] or type(error).__name__
    return type(error).__name__


def _connect_error_reply(stage: str, error: BaseException) -> Reply:
    """Безопасный код ошибки виден в чате, даже если пользователь не видит консоль."""
    safe_stage = re.sub(r"[^a-z0-9_]", "_", stage.casefold())[:32].upper()
    error_name = re.sub(r"[^A-Za-z0-9_]", "", type(error).__name__)[:32].upper() or "ERROR"
    return Reply(f"{GENERIC_ERROR}\nКод диагностики: CONNECT_{safe_stage}_{error_name}", delete_source=True)


def _log_connect_failure(stage: str, error: BaseException) -> None:
    log.error("Playerok connect failed stage=%s exception=%s detail=%s traceback=%s",
              stage, type(error).__name__, _safe_error_detail(error), _safe_traceback(error))


def _otp_reason(error: Exception) -> str:
    """Безопасная причина для пользователя и консоли: без email, кода и текста исходной ошибки."""
    text = str(error)
    code = getattr(error, "code", "")
    if text.startswith("HTTP "):
        return text + (f", {code}" if code else "")
    name = type(error).__name__ if not text else text
    if "Connect" in name or "Network" in name:
        return "нет соединения с Playerok (сервер недоступен из вашей сети)"
    if "Timeout" in name:
        return "нет ответа от Playerok (таймаут)"
    return name[:60]


def _fmt_time(value: str | None) -> str:
    return value.replace("T", " ").replace("Z", " UTC") if value else "—"


def _fmt_money(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").rstrip("0").rstrip(".") + " ₽"


def _safe_metric_int(value) -> int | None:
    """Безопасно нормализует целочисленные счётчики Playerok без усечения дробей."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
        if (not number.is_finite() or number != number.to_integral_value()
                or number > 9_223_372_036_854_775_807):
            return None
        return max(0, int(number))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None


def _exact_positive_price(value) -> int:
    """Цена Playerok должна быть положительным целым числом; дроби не обрезаем молча."""
    try:
        amount = Decimal(str(value).replace(" ", "").replace(",", "."))
        if not amount.is_finite() or amount <= 0 or amount != amount.to_integral_value() or amount > 10**9:
            raise InvalidOperation
        return int(amount)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        raise ValueError("Цена должна быть положительным целым числом.") from None


class BotService:
    def __init__(self, repo: Repository, perms: PermissionService, users: UserService,
                 licenses: LicenseService, connections: ConnectionManager, config: Config, mock=None, auth=None,
                 listeners=None, delivery=None, relist=None, auto_replies=None, customer_delivery=None,
                 auto_confirm=None, automation=None, recreate=None, pricing=None,
                 recreate_schedule=None, digest=None, feedback_notify=None, notify_user=None,
                 listing_schedule=None, plugin_manager=None):
        self.repo, self.perms, self.users = repo, perms, users
        self.licenses, self.connections, self.config = licenses, connections, config
        # Runtime public URL may be filled by a Cloudflare Quick Tunnel at startup.
        self.mini_app_url = config.mini_app_url
        self.mock = mock   # MockPlayerokService | None
        self.auth = auth    # PlayerokOtpAuth | None
        self.listeners = listeners   # ListenerManager | None
        self.delivery = delivery     # AutoDelivery | None — выдача лицензий сервиса
        self.relist = relist         # RelistService | None
        self.auto_replies = auto_replies or AutoReplies()
        self.customer_delivery = customer_delivery
        self.auto_confirm = auto_confirm or AutoConfirm()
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
        self._miniapp_bulk_promotion_pending: dict[str, dict] = {}  # платное массовое продвижение: одноразовый preview, TTL 5 минут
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

    def _plugin_ctx(self, telegram_id: int) -> UserContext:
        if self.plugin_manager is None:
            raise ValueError("Plugin Manager не подключён.")
        return self.perms.authorize(telegram_id, Feature.PLUGINS)

    def miniapp_plugins(self, telegram_id: int) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        return {"plugins": self.plugin_manager.list_for_user(ctx)}

    async def miniapp_plugin_kosell_connect(self, telegram_id: int, api_key: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        return await self.plugin_manager.connect_kosell(ctx, api_key)

    async def miniapp_plugin_yupay_connect(self, telegram_id: int, api_key: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        return await self.plugin_manager.connect_yupay(ctx, api_key)

    async def miniapp_plugin_yupay_me(self, telegram_id: int) -> dict:
        return await self.plugin_manager.yupay_me(self._plugin_ctx(telegram_id))

    async def miniapp_plugin_yupay_catalog(self, telegram_id: int, *, force_refresh: bool = False) -> dict:
        return await self.plugin_manager.yupay_catalog(self._plugin_ctx(telegram_id), force_refresh=force_refresh)

    async def miniapp_plugin_foxreload_connect(self, telegram_id: int, api_key: str) -> dict:
        return await self.plugin_manager.connect_foxreload(self._plugin_ctx(telegram_id), api_key)

    async def miniapp_plugin_foxreload_me(self, telegram_id: int) -> dict:
        return await self.plugin_manager.foxreload_me(self._plugin_ctx(telegram_id))

    async def miniapp_plugin_foxreload_catalog(self, telegram_id: int, *, game: str | None = None,
                                                 force_refresh: bool = False) -> dict:
        return await self.plugin_manager.foxreload_catalog(
            self._plugin_ctx(telegram_id), game=game, force_refresh=force_refresh)

    async def miniapp_plugin_foxreload_category_products(self, telegram_id: int, category_id: str, *,
                                                          force_refresh: bool = False) -> dict:
        return await self.plugin_manager.foxreload_category_products(
            self._plugin_ctx(telegram_id), category_id, force_refresh=force_refresh)

    async def miniapp_plugin_resellcodes_connect(self, telegram_id: int, api_key: str) -> dict:
        return await self.plugin_manager.connect_resellcodes(self._plugin_ctx(telegram_id), api_key)

    async def miniapp_plugin_resellcodes_me(self, telegram_id: int) -> dict:
        return await self.plugin_manager.resellcodes_me(self._plugin_ctx(telegram_id))

    async def miniapp_plugin_resellcodes_catalog(self, telegram_id: int, *, game: str | None = None,
                                                  family: str = "topups", force_refresh: bool = False) -> dict:
        return await self.plugin_manager.resellcodes_catalog(
            self._plugin_ctx(telegram_id), game=game, family=family, force_refresh=force_refresh)

    async def miniapp_plugin_resellcodes_category_offers(self, telegram_id: int, category_id: str, *,
                                                          family: str = "topups",
                                                          force_refresh: bool = False) -> dict:
        return await self.plugin_manager.resellcodes_category_offers(
            self._plugin_ctx(telegram_id), category_id, family=family, force_refresh=force_refresh)

    async def miniapp_plugin_g2bulk_catalog(self, telegram_id: int, *, force_refresh: bool = False) -> dict:
        return await self.plugin_manager.g2bulk_catalog(self._plugin_ctx(telegram_id), force_refresh=force_refresh)

    def miniapp_plugin_provider_comparison(self, telegram_id: int, game: str,
                                           g2bulk_currency: str | None = None) -> dict:
        """Compare cached catalogues using the authenticated user's scope."""
        return compare_cached_provider_catalogs(self._plugin_ctx(telegram_id), game,
                                                g2bulk_currency_override=g2bulk_currency)

    async def miniapp_plugin_kosell_mappings(self, telegram_id: int) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            raise ConnectionNotFound("Подключите аккаунт Playerok.")
        return {"mappings": self.repo.list_kosell_mappings(ctx.user_id, connection_id),
                "fulfillments": self.repo.list_kosell_fulfillments(ctx.user_id, connection_id, 30)}

    async def miniapp_plugin_kosell_mapping_add(self, telegram_id: int, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) != {"playerok_item_id", "kosell_product_id", "duration_hours", "currency"}:
            raise ValueError("invalid_kosell_mapping")
        ctx, connection_id, client = await self._api(telegram_id, Feature.PLUGINS)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if connection_id is None or ctx.scope.connection_id != connection_id:
            raise ConnectionNotFound("Подключите и выберите аккаунт Playerok.")
        item_id = str(payload.get("playerok_item_id") or "").strip()
        if not item_id or len(item_id) > 128:
            raise ValueError("Укажите ID своего объявления Playerok.")
        # The Playerok adapter enforces ownership on get_item; mapping public competitor IDs is rejected.
        await client.get_item(item_id)
        try:
            product_id, hours = int(payload["kosell_product_id"]), int(payload["duration_hours"])
        except (ValueError, TypeError):
            raise ValueError("Некорректный товар KOSell или срок аренды.") from None
        currency = str(payload["currency"]).upper()
        result = await asyncio.to_thread(self.repo.save_kosell_mapping, ctx.user_id, connection_id,
                                         item_id, product_id, hours, currency)
        await asyncio.to_thread(ctx.scope.log, "plugin_kosell_mapping", "ok", f"item={item_id};product={product_id};hours={hours}")
        return result

    def miniapp_plugin_kosell_mapping_remove(self, telegram_id: int, item_id: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            raise ConnectionNotFound("Подключите аккаунт Playerok.")
        removed = self.repo.delete_kosell_mapping(ctx.user_id, connection_id, item_id)
        if not removed:
            raise ValueError("Mapping не найден в выбранном аккаунте.")
        return {"removed": True}

    async def miniapp_plugin_kosell_fulfillment_retry(self, telegram_id: int, deal_id: str) -> dict:
        ctx, connection_id, client = await self._api(telegram_id, Feature.PLUGINS)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if connection_id is None or ctx.scope.connection_id != connection_id:
            raise ConnectionNotFound("Переключитесь на аккаунт Playerok, где была оформлена сделка.")
        row = await asyncio.to_thread(self.repo.get_kosell_fulfillment, ctx.user_id, connection_id, str(deal_id))
        if row is None or row["status"] != "waiting":
            raise ValueError("Повторная проверка доступна только для ожидающей подготовки аренды.")
        deal = {"direction": "OUT", "status": "PAID", "item_id": row["playerok_item_id"],
                "playerok_deal_id": row["playerok_deal_id"], "chat_id": row["chat_id"], "buyer_id": row["buyer_id"]}
        return await self.plugin_manager.kosell_auto_fulfill(ctx, client, deal)

    async def miniapp_plugin_kosell_offline_status(self, telegram_id: int) -> dict:
        return await self.plugin_manager.kosell_offline_subscription(self._plugin_ctx(telegram_id))

    async def miniapp_plugin_kosell_offline_catalog(self, telegram_id: int, search: str = "") -> dict:
        return await self.plugin_manager.kosell_offline_catalog(self._plugin_ctx(telegram_id), search)

    async def miniapp_plugin_kosell_offline_library(self, telegram_id: int, buyer_ref: str | None = None) -> dict:
        return await self.plugin_manager.kosell_offline_library(self._plugin_ctx(telegram_id), buyer_ref)

    async def miniapp_plugin_kosell_offline_account(self, telegram_id: int, product_id: int, buyer_ref: str) -> dict:
        return await self.plugin_manager.kosell_offline_account(self._plugin_ctx(telegram_id), product_id, buyer_ref)

    async def miniapp_plugin_kosell_offline_buyers(self, telegram_id: int, search: str = "",
                                                  before: int | None = None) -> dict:
        return await self.plugin_manager.kosell_offline_buyers(
            self._plugin_ctx(telegram_id), search=search, limit=50, before=before)

    async def miniapp_plugin_kosell_offline_quote(self, telegram_id: int, currency: str = "RUB") -> dict:
        return await self.plugin_manager.kosell_offline_subscription_quote(self._plugin_ctx(telegram_id), currency)

    async def miniapp_plugin_kosell_offline_purchase(self, telegram_id: int, quote_id: str,
                                                     operation_key: str) -> dict:
        return await self.plugin_manager.kosell_offline_subscription_purchase(
            self._plugin_ctx(telegram_id), quote_id, operation_key)

    async def miniapp_plugin_kosell_offline_auto_renew(self, telegram_id: int, enabled: bool) -> dict:
        return await self.plugin_manager.kosell_offline_auto_renew(self._plugin_ctx(telegram_id), enabled)

    async def miniapp_plugin_kosell_offline_mappings(self, telegram_id: int) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            raise ConnectionNotFound("Подключите аккаунт Playerok.")
        return {"mappings": self.repo.list_kosell_offline_mappings(ctx.user_id, connection_id),
                "fulfillments": self.repo.list_kosell_offline_fulfillments(ctx.user_id, connection_id, 30)}

    async def miniapp_plugin_kosell_offline_mapping_add(self, telegram_id: int, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) != {"playerok_item_id", "kosell_product_id"}:
            raise ValueError("invalid_kosell_offline_mapping")
        ctx, connection_id, client = await self._api(telegram_id, Feature.PLUGINS)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if connection_id is None or ctx.scope.connection_id != connection_id:
            raise ConnectionNotFound("Подключите и выберите аккаунт Playerok.")
        item_id = str(payload.get("playerok_item_id") or "").strip()
        if not item_id or len(item_id) > 128:
            raise ValueError("Укажите ID своего объявления Playerok.")
        await client.get_item(item_id)  # strict ownership check, not a public listing lookup
        try:
            product_id = int(payload["kosell_product_id"])
        except (TypeError, ValueError):
            raise ValueError("Некорректный ID игры KOSell Offline.") from None
        if product_id <= 0:
            raise ValueError("Некорректный ID игры KOSell Offline.")
        result = await asyncio.to_thread(self.repo.save_kosell_offline_mapping,
            ctx.user_id, connection_id, item_id, product_id)
        await asyncio.to_thread(ctx.scope.log, "plugin_kosell_offline_mapping", "ok",
                                f"item={item_id};product={product_id}")
        return result

    def miniapp_plugin_kosell_offline_mapping_remove(self, telegram_id: int, item_id: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        connection_id = ctx.scope.connection_id
        if connection_id is None:
            raise ConnectionNotFound("Подключите аккаунт Playerok.")
        if not self.repo.delete_kosell_offline_mapping(ctx.user_id, connection_id, item_id):
            raise ValueError("Offline mapping не найден в выбранном аккаунте.")
        return {"removed": True}

    async def miniapp_plugin_kosell_offline_fulfillment_retry(self, telegram_id: int, deal_id: str) -> dict:
        ctx, connection_id, client = await self._api(telegram_id, Feature.PLUGINS)
        self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if connection_id is None or ctx.scope.connection_id != connection_id:
            raise ConnectionNotFound("Переключитесь на аккаунт Playerok, где была оформлена сделка.")
        row = await asyncio.to_thread(self.repo.get_kosell_offline_fulfillment,
                                      ctx.user_id, connection_id, str(deal_id))
        if row is None or row["status"] not in {"started", "waiting", "unknown"}:
            raise ValueError("Повторная проверка недоступна для текущего статуса Offline-выдачи.")
        if row["status"] == "unknown" and row.get("issue_id"):
            raise ValueError("Результат отправки уже неизвестен. Сначала проверьте чат Playerok вручную; автоматическая повторная отправка запрещена.")
        return await self.plugin_manager.kosell_offline_resume_fulfillment(
            ctx, client, str(deal_id), created=False)

    async def miniapp_plugin_kosell_offline_guard_rules(self, telegram_id: int, issue_id: int,
                                                        buyer_ref: str) -> dict:
        return await self.plugin_manager.kosell_offline_guard_rules(
            self._plugin_ctx(telegram_id), issue_id, buyer_ref)

    async def miniapp_plugin_kosell_offline_guard(self, telegram_id: int, issue_id: int,
                                                  buyer_ref: str, operation_key: str) -> dict:
        result = await self.plugin_manager.kosell_offline_guard(
            self._plugin_ctx(telegram_id), issue_id, buyer_ref, operation_key)
        return result

    async def miniapp_plugin_kosell_balance(self, telegram_id: int) -> dict:
        return await self.plugin_manager.kosell_balance(self._plugin_ctx(telegram_id))

    async def miniapp_plugin_kosell_catalog(self, telegram_id: int, search: str = "", currency: str = "RUB",
                                            force_refresh: bool = False) -> dict:
        return await self.plugin_manager.kosell_catalog(
            self._plugin_ctx(telegram_id), search, currency, force_refresh=force_refresh
        )

    async def miniapp_plugin_kosell_quote(self, telegram_id: int, product_id: int, hours: int) -> dict:
        return await self.plugin_manager.kosell_quote(self._plugin_ctx(telegram_id), product_id, hours)

    async def miniapp_plugin_kosell_rent(self, telegram_id: int, product_id: int, hours: int,
                                         currency: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_rent(self._plugin_ctx(telegram_id), product_id, hours,
                                                    currency, operation_key)

    async def miniapp_plugin_kosell_operation_retry(self, telegram_id: int, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_retry_operation(self._plugin_ctx(telegram_id), operation_key)

    async def miniapp_plugin_kosell_active(self, telegram_id: int) -> dict:
        return await self.plugin_manager.kosell_active(self._plugin_ctx(telegram_id))

    async def miniapp_plugin_kosell_credentials(self, telegram_id: int, rental_uid: str) -> dict:
        return await self.plugin_manager.kosell_credentials(self._plugin_ctx(telegram_id), rental_uid)

    async def miniapp_plugin_kosell_delivery(self, telegram_id: int, rental_uid: str) -> dict:
        return await self.plugin_manager.kosell_delivery(self._plugin_ctx(telegram_id), rental_uid)

    async def miniapp_plugin_kosell_extend_quote(self, telegram_id: int, rental_uid: str, hours: int) -> dict:
        return await self.plugin_manager.kosell_extend_quote(self._plugin_ctx(telegram_id), rental_uid, hours)

    async def miniapp_plugin_kosell_extend(self, telegram_id: int, rental_uid: str, hours: int,
                                           currency: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_extend(self._plugin_ctx(telegram_id), rental_uid, hours,
                                                      currency, operation_key)

    async def miniapp_plugin_kosell_terminate(self, telegram_id: int, rental_uid: str,
                                              operation_key: str) -> dict:
        return await self.plugin_manager.kosell_terminate(self._plugin_ctx(telegram_id), rental_uid, operation_key)

    async def miniapp_plugin_kosell_rotate_password(self, telegram_id: int, rental_uid: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_rotate_password(self._plugin_ctx(telegram_id), rental_uid, operation_key)

    async def miniapp_plugin_kosell_rotate_password_status(self, telegram_id: int, rental_uid: str) -> dict:
        return await self.plugin_manager.kosell_rotate_password_status(self._plugin_ctx(telegram_id), rental_uid)

    async def miniapp_plugin_kosell_full_logout(self, telegram_id: int, rental_uid: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_full_logout(self._plugin_ctx(telegram_id), rental_uid, operation_key)

    async def miniapp_plugin_kosell_full_logout_status(self, telegram_id: int, rental_uid: str) -> dict:
        return await self.plugin_manager.kosell_full_logout_status(self._plugin_ctx(telegram_id), rental_uid)

    async def miniapp_plugin_kosell_rockstar_code(self, telegram_id: int, rental_uid: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_rockstar_code(self._plugin_ctx(telegram_id), rental_uid, operation_key)

    async def miniapp_plugin_kosell_guard(self, telegram_id: int, rental_uid: str, operation_key: str) -> dict:
        return await self.plugin_manager.kosell_guard_code(self._plugin_ctx(telegram_id), rental_uid, operation_key)

    def miniapp_plugin_operations(self, telegram_id: int, limit: int = 30) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        return {"operations": self.repo.list_plugin_operations(ctx.user_id, "kosell_rentals", limit)}

    def miniapp_plugin_disconnect(self, telegram_id: int, plugin_key: str) -> dict:
        ctx = self._plugin_ctx(telegram_id)
        if plugin_key not in {"kosell_rentals", "yupay_reseller", "foxreload_rest", "resellcodes_rest"}:
            raise ValueError("Неизвестный плагин.")
        return {"disconnected": self.plugin_manager.disconnect(ctx, plugin_key)}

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

    def accounts(self, telegram_id: int) -> Reply:
        """/accounts: список аккаунтов, выбор активного, добавление и отключение."""
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        rows = ctx.scope.list_connections()
        if not rows:
            suffix = "\nПодключить: /connect" if ctx.team_role in (None, "operator") else ""
            return Reply("🔗 Аккаунты Playerok не подключены." + suffix)
        limit = self._conn_limit(ctx)
        active = self._active_conn(ctx)
        can_manage = ctx.team_role in (None, "operator")
        lines = [f"🔗 Аккаунты Playerok ({len(rows)} из {limit})", "━━━━━━━━━━━━━━━━━━"]
        menu: list[tuple[str, str]] = []
        for index, row in enumerate(rows, 1):
            label = account_label(row, index)
            is_active = active is not None and row.id == active.id
            lines.append(f"{'✅' if is_active else '▫️'} {label} — {self._CONN_NAMES.get(row.status, row.status)}")
            if can_manage and not is_active:
                menu.append((f"➡️ Сделать активным: {label}", f"m:acc:switch:{row.id}"))
            if can_manage:
                menu.append((f"⛔ Отключить: {label}", f"m:acc:off:{row.id}"))
        if can_manage and len(rows) < limit:
            menu.append(("➕ Добавить аккаунт", "m:conn:connect:"))
        lines.append("\nАктивный аккаунт используется в статистике, прибыли, товарах и остальных командах. "
                     "Уведомления приходят со всех аккаунтов с пометкой.")
        if not can_manage:
            lines.append("\nРежим просмотра: управлять подключениями может владелец магазина или оператор.")
        return Reply("\n".join(lines), tuple(menu))

    def account_switch(self, telegram_id: int, raw: str) -> Reply:
        try:
            ctx = self._team_operator_ctx(telegram_id)
            connection_id = int(raw)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (TypeError, ValueError):
            return self.accounts(telegram_id)
        if ctx.scope.set_active_connection(connection_id):       # чужой/отключённый номер не принимается
            ctx.scope.log("account_switch", "ok")
        return self.accounts(telegram_id)

    def account_off_ask(self, telegram_id: int, raw: str) -> Reply:
        try:
            ctx = self._team_operator_ctx(telegram_id)
            conn = ctx.scope.get_connection(int(raw))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (TypeError, ValueError):
            conn = None
        if conn is None or conn.status == "disabled":
            return self.accounts(telegram_id)
        index = next((i for i, r in enumerate(ctx.scope.list_connections(), 1) if r.id == conn.id), 0)
        return Reply(f"⛔ Отключить {account_label(conn, index)}?\nСохранённый доступ будет удалён, "
                     "автоматизации и уведомления по этому аккаунту остановятся. Данные сделок сохранятся.",
                     (("✅ Да, отключить", f"m:acc:off_ok:{conn.id}"), ("↩️ Нет", "m:acc:list:")))

    async def account_off(self, telegram_id: int, raw: str) -> Reply:
        try:
            ctx = self._team_operator_ctx(telegram_id)
            conn = ctx.scope.get_connection(int(raw))
            if conn is not None and conn.status != "disabled":
                if self.listeners is not None:
                    await self.listeners.stop_connection(conn.id)
                await self.connections.disconnect(ctx, conn.id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (TypeError, ValueError, ConnectionNotFound):
            pass
        except Exception as error:   # noqa: BLE001
            log.error("account_off: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        return self.accounts(telegram_id)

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

    async def miniapp_relist_preview(self, telegram_id: int) -> dict:
        if self.relist is None:
            raise ValueError("relist_unavailable")
        ctx, connection_id, client = await self._api(telegram_id, Feature.RELIST_EXPIRED)
        expired, truncated = await self.relist.find_expired(client)
        limit = self.relist.effective_limit(ctx, 20)
        chosen = expired[:limit]
        token = secrets.token_urlsafe(24)
        self._miniapp_relist_pending[int(telegram_id)] = {
            "token": token, "user_id": ctx.user_id, "connection_id": connection_id,
            "expires_at": time.monotonic() + 300, "found": len(expired),
            "item_ids": [str(item["id"]) for item in chosen if item.get("id")],
        }
        return {
            "confirmation_token": token, "expires_in": 300, "found": len(expired),
            "limit": limit, "truncated": bool(truncated),
            "items": [{"name": str(item.get("name") or item.get("id") or "Без названия")[:120],
                       "price": item.get("price")} for item in chosen],
            "message": ("Это массовое бесплатное повторное размещение только карточек со статусом EXPIRED. "
                        "Будет обработано до 20 карточек за запуск (или меньше по тарифу). "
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

    async def miniapp_listing_rules(self, telegram_id: int) -> dict:
        """List visual-builder rules for this user's active Playerok account only."""
        ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        active = self._active_conn(ctx)
        tasks = await self.listing_schedule.status(ctx)
        items = []
        for task in tasks:
            settings = task.settings
            try:
                task_connection_id = int(settings.get("connection_id"))
            except (TypeError, ValueError):
                continue
            if active is None or task_connection_id != int(active.id):
                continue
            interval = settings.get("interval_minutes")
            repeat_allowed = not interval or self.perms.allows(ctx, Feature.AUTOMATION_REPEAT)
            items.append({
                "id": int(task.id), "key": str(settings.get("rule_key", "")),
                "name": str(settings.get("name", ""))[:100],
                "enabled": bool(task.enabled), "state": str(settings.get("state", "unknown")),
                "state_label": str(settings.get("state_label", ""))[:80],
                "per_run": int(settings.get("per_run", 0) or 0),
                "price": int(settings.get("price", 0) or 0),
                "publish": bool(settings.get("publish", False)),
                "interval_minutes": int(interval) if interval else None,
                "repeat_allowed": bool(repeat_allowed),
                "next_run_at": settings.get("next_run_at"),
                "runs_completed": int(settings.get("runs_completed", 0) or 0),
                "max_runs": settings.get("max_runs"),
                "last_error": str(settings.get("last_error", ""))[:180]
                if settings.get("state") in {"paused_error", "paused_unknown", "paused_limit"} else "",
            })
        return {"items": items, "available": active is not None}

    async def miniapp_listing_preview(self, telegram_id: int, payload: dict) -> dict:
        """Validate and preview an existing listing-rule workflow; no listing is created yet."""
        ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        rule = build_visual_rule(payload)
        if rule.get("interval_minutes"):
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
        active = self._active_conn(ctx)
        if active is None or getattr(active, "status", "active") != "active":
            raise ConnectionNotFound("Подключите активный аккаунт Playerok.")
        self.listing_schedule.check_access(ctx, [rule])
        existing_tasks = await self.listing_schedule.status(ctx)
        replaces_existing = any(
            task.task_type == "listing_rule"
            and str(task.settings.get("rule_key", "")) == rule["key"]
            and str(task.settings.get("connection_id", "")) == str(active.id)
            for task in existing_tasks
        )

        # Preview is bound to user + account and expires quickly. It never stores credentials or secrets.
        now = self.repo.clock()
        sample = expand_rule(rule, run_no=1, now=now)
        token = secrets.token_urlsafe(32)
        self._miniapp_listing_pending[int(telegram_id)] = {
            "token": token, "user_id": int(ctx.user_id), "connection_id": int(active.id),
            "rule": rule, "expires_mono": time.monotonic() + 300,
        }
        repeat = rule.get("interval_minutes")
        schedule_label = f"каждые {repeat} мин" if repeat else "однократно"
        return {
            "confirmation_token": token, "expires_in": 300,
            "key": rule["key"], "name": rule["name"], "price": rule["price"],
            "quantity": rule["per_run"], "publish": rule["publish"],
            "interval_minutes": repeat, "schedule": schedule_label,
            "will_update_existing": bool(replaces_existing),
            "sample_names": [str(item["name"]) for item in sample[:5]],
            "truncated": len(sample) > 5,
            "message": (("Существующее правило с этой меткой будет обновлено. " if replaces_existing else "")
                        + ("Будут созданы черновики." if not rule["publish"]
                        else "Правило будет создавать и публиковать карточки в Playerok.")
                       + (" Следующий запуск выполнит планировщик." if repeat else " Задача выполнится планировщиком один раз.")),
        }

    async def miniapp_listing_confirm(self, telegram_id: int, confirmation_token: str) -> dict:
        pending = self._miniapp_listing_pending.get(int(telegram_id))
        if (not isinstance(confirmation_token, str) or pending is None
                or time.monotonic() > float(pending.get("expires_mono", 0))
                or not secrets.compare_digest(str(pending.get("token", "")), confirmation_token)):
            raise ValueError("Предпросмотр истёк или уже использован. Подготовьте его заново.")

        ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        if int(ctx.user_id) != int(pending["user_id"]):
            self._miniapp_listing_pending.pop(int(telegram_id), None)
            raise ValueError("Не удалось подтвердить правило. Подготовьте предпросмотр заново.")
        if pending["rule"].get("interval_minutes"):
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
        active = self._active_conn(ctx)
        if active is None or int(active.id) != int(pending["connection_id"]):
            self._miniapp_listing_pending.pop(int(telegram_id), None)
            raise ValueError("Активный аккаунт изменился. Подготовьте предпросмотр заново.")

        # Consume before persistence to make concurrent/retried confirmations single-use.
        self._miniapp_listing_pending.pop(int(telegram_id), None)
        result = await self.listing_schedule.apply(ctx.for_connection(int(active.id)), int(active.id),
                                                   [pending["rule"]])
        return {"created": bool(result), "message": "\n".join(result) if result else "Правило не сохранено."}

    async def miniapp_change_listing_rule(self, telegram_id: int, task_id: int, action: str) -> dict:
        if isinstance(task_id, bool) or int(task_id) <= 0:
            raise ValueError("invalid_task_id")
        ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        active = self._active_conn(ctx)
        tasks = await self.listing_schedule.status(ctx)
        task = next((row for row in tasks if int(row.id) == int(task_id)), None)
        if task is None or active is None or int(task.settings.get("connection_id") or 0) != int(active.id):
            raise ValueError("Правило не найдено для активного аккаунта.")
        if task.settings.get("interval_minutes") and action == "resume":
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
        key = f"id_{int(task_id)}"
        if action == "pause":
            changed = await self.listing_schedule.stop(ctx.for_connection(int(active.id)), key)
            message = "Правило поставлено на паузу." if changed else "Правило не найдено."
        elif action == "resume":
            message = await self.listing_schedule.resume(ctx.for_connection(int(active.id)), key)
            changed = "не найдено" not in message.casefold()
        elif action == "delete":
            changed = await self.listing_schedule.delete(ctx.for_connection(int(active.id)), key)
            message = "Правило и его защищённый шаблон удалены." if changed else "Правило не найдено."
        else:
            raise ValueError("unsupported_listing_rule_action")
        return {"changed": bool(changed), "message": message}

    async def miniapp_competitors(self, telegram_id: int) -> dict:
        """Public competitor prices, scoped links to own items and bounded price history."""
        ctx = self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES)
        watches = await asyncio.to_thread(ctx.scope.competitor_watches, 60)
        rules = {int(row["watch_id"]): row for row in await asyncio.to_thread(ctx.scope.competitor_price_rules)}
        linked_item_ids = [str(row.get("own_item_id") or "") for row in rules.values()]
        name_reader = getattr(ctx.scope, "items_cache_names", None)
        linked_item_names = (await asyncio.to_thread(name_reader, linked_item_ids)
                             if callable(name_reader) else {})
        items = []
        for watch in watches:
            watch_id = int(watch["id"])
            rule = rules.get(watch_id)
            history = await asyncio.to_thread(ctx.scope.competitor_watch_history, watch_id, 12)
            items.append({
                "id": watch_id, "item_id": str(watch["item_id"])[:128],
                "label": str(watch.get("label") or "")[:140],
                "threshold_percent": float(watch.get("threshold_percent") or 5),
                "baseline_price": watch.get("baseline_price"), "last_price": watch.get("last_price"),
                "last_alert_price": watch.get("last_alert_price"),
                "last_checked_at": watch.get("last_checked_at"), "enabled": bool(watch.get("enabled")),
                "history": [{"price": point["price"], "recorded_at": point["recorded_at"]}
                            for point in (history or {}).get("points", [])[-12:]],
                "rule": ({"own_item_id": str(rule["own_item_id"]),
                          "own_item_name": linked_item_names.get(str(rule["own_item_id"]), ""),
                          "strategy": rule["strategy"], "adjustment": int(rule["adjustment"]),
                          "min_price": int(rule["min_price"]), "target_profit": rule.get("target_profit"),
                          "updated_at": rule.get("updated_at")}
                         if rule else None),
            })
        return {"items": items, "count": len(items), "active_count": sum(item["enabled"] for item in items),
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
        if refresh_competitor:
            summary = await client.get_public_item_summary(competitor_id)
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
                                        "message": ("Недостаточно данных для расчёта: " + type(error).__name__)})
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

    async def miniapp_refresh_dashboard_balance(self, telegram_id: int) -> bool:
        """Refresh the active account's real frozen balance before rendering the home screen."""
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
            # category_summary включает исторические сделки без известной даты события.
            count, revenue, missing_price, unknown_date_count = sales_ctx.scope.category_summary("success")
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
            "active_connection_status": "not_available" if is_read_only_team_member else (active.status if active else "not_connected"),
            "sales": sales,
            "sales_sync_state": sales_sync_state,
            "stats_visible": settings.get("stats_visible", True) is not False,
            "stats_timezone": str(settings.get("stats_timezone") or DEFAULT_STATS_TZ_NAME)[:64],
            # Историю кошелька показываем только тем, кому сервер разрешит её читать.
            "wallet_history_available": bool(
                not is_read_only_team_member and sales_ctx is not None
            ),
        }

    async def miniapp_item_testimonial_stats(self, telegram_id: int, item_id: str) -> dict:
        """Отзывы и рейтинг собственной карточки; чужие ID не раскрывают статистику."""
        item_key = str(item_id or "").strip()
        if not item_key or len(item_key) > 128:
            raise ValueError("invalid_item_id")
        _ctx, _connection_id, client = await self._api(telegram_id, Feature.ITEMS_LIST)
        item = await client.get_item(item_key)
        if item.get("is_mine") is not True:
            owner_id = str(item.get("owner_id") or "")
            own_id = str(await client.whoami())
            if not owner_id or owner_id != own_id:
                raise AccessDenied("item_not_owned", "Статистика доступна только для ваших карточек.")
        stats = await client.get_item_testimonial_stats(item_key)
        return {"item_id": item_key, "reviews_count": stats.get("reviews_count"),
                "rating": stats.get("rating"), "source": "Playerok"}

    async def miniapp_items(self, telegram_id: int, *, status: str = "ALL", page: int = 1) -> dict:
        """Read-only paginated own-items data for Mini App. Search is applied client-side to this page."""
        status = str(status or "ALL").strip().upper()
        if status != "ALL" and status not in ITEM_STATUSES:
            raise ValueError("invalid_item_status")
        number = max(1, min(int(page), ITEMS_MAX_PAGE))
        ctx, _connection_id, client = await self._api(telegram_id, Feature.ITEMS_LIST)
        cursor = None
        data: dict | None = None
        for index in range(number):
            data = await client.list_my_items(None if status == "ALL" else status, cursor, 24)
            if index + 1 < number:
                next_cursor = data.get("end_cursor")
                if not data.get("has_next") or not next_cursor or next_cursor == cursor:
                    number = index + 1
                    break
                cursor = next_cursor
        assert data is not None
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
                         if profit_ctx is not None else {})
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

    async def miniapp_item_cost_set(self, telegram_id: int, item_id: str, cost_price) -> dict:
        """Себестоимость собственной карточки в текущем аккаунте; None очищает значение."""
        ctx, _connection_id, client = await self._api(telegram_id, Feature.PROFIT)
        item_key = str(item_id or "").strip()
        if not item_key or len(item_key) > 128 or any(ch.isspace() for ch in item_key):
            raise ValueError("Некорректный ID карточки.")
        # Получение через read-port гарантирует, что карточка принадлежит активному аккаунту.
        await client.get_item(item_key)
        if cost_price is None or cost_price == "":
            changed = await asyncio.to_thread(ctx.scope.clear_catalog_item_cost_default, item_key)
            message = "Себестоимость удалена." if changed else "Для этой карточки себестоимость не была задана."
        else:
            try:
                amount = float(Decimal(str(cost_price).replace(",", ".")))
            except (InvalidOperation, ValueError, TypeError):
                raise ValueError("Себестоимость должна быть числом в рублях.") from None
            if not math.isfinite(amount) or not 0 <= amount < 1e12:
                raise ValueError("Себестоимость должна быть от 0 до 1 000 000 000 000 ₽.")
            await asyncio.to_thread(ctx.scope.set_catalog_item_cost_default, item_key, amount, amount, "RUB")
            message = "Себестоимость сохранена для этой карточки и будет учитываться в расчёте прибыли."
        await asyncio.to_thread(self._apply_costs, ctx)
        await asyncio.to_thread(ctx.scope.log, "miniapp_item_cost", "ok", f"item_id={item_key};set={cost_price is not None and cost_price != ''}")
        return {"success": True, "cost_price": None if cost_price is None or cost_price == "" else amount,
                "message": message}

    async def miniapp_listing_catalog_games(self, telegram_id: int, query: str = "", mode: str = "create") -> dict:
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_listing_mode")
        _ctx, _connection_id, client = await self._api(telegram_id, feature)
        search = str(query or "").strip()[:100]
        result = await client.search_catalog_games(search or None, None, 24)
        return {"items": result.get("games") or [], "has_next": bool(result.get("has_next")),
                "next_cursor": result.get("end_cursor"), "total": result.get("total")}

    async def miniapp_listing_catalog_categories(self, telegram_id: int, game_id: str, mode: str = "create") -> dict:
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_listing_mode")
        _ctx, _connection_id, client = await self._api(telegram_id, feature)
        key = str(game_id or "").strip()
        if not key or len(key) > 128:
            raise ValueError("Выберите игру из списка.")
        game = await client.get_catalog_game(key)
        raw = list(game.get("categories") or [])
        by_id = {str(row.get("id")): row for row in raw if row.get("id")}
        cache: dict[str, str] = {}
        def path_for(row: dict) -> str:
            current = str(row.get("id") or "")
            if current in cache:
                return cache[current]
            names = [str(row.get("name") or "")]
            parent = str(row.get("parent_id") or "")
            visited = {current}
            while parent and parent in by_id and parent not in visited and len(visited) < 12:
                visited.add(parent)
                parent_row = by_id[parent]
                names.insert(0, str(parent_row.get("name") or ""))
                parent = str(parent_row.get("parent_id") or "")
            result = " / ".join(name for name in names if name)
            cache[current] = result
            return result
        categories = [{"id": str(row["id"]), "name": str(row.get("name") or "")[:160],
                       "label": path_for(row)[:300]} for row in raw if row.get("id") and row.get("name")]
        categories.sort(key=lambda row: row["label"].casefold())
        return {"game": {"id": game.get("id"), "name": game.get("name")}, "items": categories}

    async def miniapp_listing_catalog_options(self, telegram_id: int, category_id: str, mode: str = "create") -> dict:
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_listing_mode")
        _ctx, _connection_id, client = await self._api(telegram_id, feature)
        key = str(category_id or "").strip()
        if not key or len(key) > 128:
            raise ValueError("Выберите категорию из списка.")
        category = await client.get_catalog_category(key)
        items = []
        for raw in category.get("options") or []:
            if not isinstance(raw, dict):
                continue
            option_id = str(raw.get("id") or "").strip()
            group = str(raw.get("group") or "Дополнительные параметры").strip()[:120]
            label = str(raw.get("label") or "").strip()[:160]
            option_type = str(raw.get("type") or "").upper()
            field = str(raw.get("field") or "").strip()[:120]
            value = raw.get("value")
            if not option_id or not label or not field or value is None or option_type not in {"SELECTOR", "SWITCH"}:
                continue
            limit = raw.get("value_range_limit")
            if not isinstance(limit, dict):
                limit = None
            items.append({"id": option_id, "group": group, "label": label, "type": option_type,
                          "field": field, "value": str(value), "multiple": bool(raw.get("multiple")),
                          "value_range_limit": limit})
        return {"items": items[:100]}

    async def miniapp_listing_catalog_data_fields(
        self, telegram_id: int, category_id: str, obtaining_id: str, mode: str = "create",
    ) -> dict:
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_listing_mode")
        _ctx, _connection_id, client = await self._api(telegram_id, feature)
        category_key = str(category_id or "").strip()
        obtaining_key = str(obtaining_id or "").strip()
        if not category_key or len(category_key) > 128 or not obtaining_key or len(obtaining_key) > 128:
            raise ValueError("Выберите категорию и способ получения из списков.")
        obtaining_types = await client.get_catalog_obtaining_types(category_key)
        if not any(str(row.get("id") or "") == obtaining_key for row in obtaining_types):
            raise ValueError("Способ получения не относится к выбранной категории. Выберите его заново.")
        raw_fields = await client.get_catalog_data_fields(category_key, obtaining_key)
        items = []
        for raw in raw_fields:
            if not isinstance(raw, dict):
                continue
            field_id = str(raw.get("id") or "").strip()
            label = str(raw.get("label") or "").strip()[:160]
            field_type = str(raw.get("type") or "").upper()
            input_type = str(raw.get("input_type") or "INPUT").upper()
            if (not field_id or not label or field_type != "ITEM_DATA"
                    or input_type not in {"INPUT", "TEXTAREA"}):
                continue
            items.append({
                "id": field_id, "label": label, "type": "ITEM_DATA", "input_type": input_type,
                "copyable": bool(raw.get("copyable")), "hidden": bool(raw.get("hidden")),
                "required": bool(raw.get("required")),
            })
        return {"items": items[:48]}

    async def miniapp_listing_catalog_obtaining(self, telegram_id: int, category_id: str, mode: str = "create") -> dict:
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_listing_mode")
        _ctx, _connection_id, client = await self._api(telegram_id, feature)
        key = str(category_id or "").strip()
        if not key or len(key) > 128:
            raise ValueError("Выберите категорию из списка.")
        items = await client.get_catalog_obtaining_types(key)
        return {"items": items}

    async def _listing_catalog_expectations(self, client, category_id: str, obtaining_id: str,
                                           cache: dict | None = None) -> dict | None:
        """Актуальные требования каталога Playerok для пары (категория, способ получения).

        Возвращает None, если каталог недоступен (403/временная ошибка): тогда создание
        карточки не блокируется, потому что требуемые поля определить невозможно.
        """
        key = (category_id, obtaining_id)
        if cache is not None and key in cache:
            return cache[key]
        expectation = None
        capability = ("get_catalog_obtaining_types", "get_catalog_category", "get_catalog_data_fields")
        if any(not callable(getattr(client, name, None)) for name in capability):
            log.warning("listing_catalog_validation_skipped reason=catalog_not_supported")
            if cache is not None:
                cache[key] = None
            return None
        try:
            obtaining_types = await client.get_catalog_obtaining_types(category_id)
            category = await client.get_catalog_category(category_id)
            raw_fields = await client.get_catalog_data_fields(category_id, obtaining_id)
        except (ClientForbidden, ClientTransientError) as error:
            log.warning("listing_catalog_validation_unavailable error=%s", type(error).__name__)
        else:
            field_defs = {}
            for raw in raw_fields:
                if not isinstance(raw, dict):
                    continue
                field_id = str(raw.get("id") or "").strip()
                field_type = str(raw.get("type") or "").upper()
                input_type = str(raw.get("input_type") or "INPUT").upper()
                if not field_id or field_type != "ITEM_DATA" or input_type not in {"INPUT", "TEXTAREA"}:
                    continue
                field_defs[field_id] = {"label": str(raw.get("label") or field_id)[:160],
                                        "required": bool(raw.get("required"))}
            option_ids = {str(raw.get("id") or "").strip() for raw in (category.get("options") or [])
                          if isinstance(raw, dict) and str(raw.get("id") or "").strip()}
            expectation = {
                "obtaining_ids": {str(row.get("id") or "") for row in obtaining_types if isinstance(row, dict)},
                "fields": field_defs,
                "option_ids": option_ids,
            }
        if cache is not None:
            cache[key] = expectation
        return expectation

    async def _catalog_row_problems(self, client, items: list[dict], *, cache: dict | None = None) -> list[str]:
        """Проверяет строки Excel по актуальному каталогу до вызова create_item.

        Сервер не полагается на проверки UI/Excel: обязательные поля, принадлежность
        способа получения категории и неизвестные ID опций отклоняются с указанием строки
        и названия поля (задача P1-09).
        """
        problems: list[str] = []
        for index, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                problems.append(f"строка {index}: некорректные данные товара")
                continue
            row_no = int(item.get("_excel_row") or index + 1)
            category_id = str(item.get("game_category_id") or "").strip()
            obtaining_id = str(item.get("obtaining_type_id") or "").strip()
            if not category_id or not obtaining_id:
                problems.append(f"строка {row_no}: выберите категорию и способ получения Playerok")
                continue
            expectation = await self._listing_catalog_expectations(client, category_id, obtaining_id, cache)
            if expectation is None:
                continue                                  # каталог недоступен: решает Playerok
            if obtaining_id not in expectation["obtaining_ids"]:
                problems.append(f"строка {row_no}: способ получения не относится к выбранной категории")
                continue
            provided_fields: dict[str, str] = {}
            for field in item.get("data_fields") or []:
                if not isinstance(field, dict):
                    continue
                field_id = str(field.get("id") or "").strip()
                if not field_id:
                    continue
                provided_fields[field_id] = str(field.get("value") or "")
            unknown = sorted(set(provided_fields) - set(expectation["fields"]))
            if unknown:
                problems.append(f"строка {row_no}: неизвестные поля товара ({', '.join(unknown[:3])}). "
                                "Скачайте шаблон заново")
                continue
            missing = [definition["label"] for field_id, definition in expectation["fields"].items()
                       if definition["required"] and not provided_fields.get(field_id, "").strip()]
            if missing:
                problems.append(f"строка {row_no}: заполните обязательные поля: {', '.join(missing[:5])}")
            option_ids = {str(option.get("id") or "").strip() for option in item.get("options") or []
                          if isinstance(option, dict)}
            stale_options = sorted(option_ids - expectation["option_ids"])
            if stale_options:
                problems.append(f"строка {row_no}: параметры категории устарели. Выберите их заново")
        return problems

    @staticmethod
    def _catalog_problems_message(problems: list[str]) -> str:
        head = "; ".join(problems[:3])
        tail = f" (и ещё {len(problems) - 3})" if len(problems) > 3 else ""
        return f"Проверка каталога Playerok не пройдена: {head}{tail}."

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

    async def miniapp_analytics(self, telegram_id: int) -> dict:
        """Live-метрики карточек и финансовая история активного аккаунта пользователя."""
        ctx, _connection_id, client = await self._api(telegram_id, Feature.ITEMS_LIST)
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
        if items is None:
            items = await self._fetch_all_items(client, None)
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
                delta = views - old_views if old_views is not None else None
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
                all_start = "0001-01-01T00:00:00Z"
                all_end = iso(now_utc + timedelta(seconds=1))
                all_sales_count, all_revenue, all_missing_price = await asyncio.to_thread(
                    sales_ctx.scope.period_summary, "success_at", all_start, all_end)
                all_refunds, refund_amount, missing_refund_price, refund_unknown_date = await asyncio.to_thread(
                    sales_ctx.scope.category_summary, "refund")
                all_cancellations, cancel_amount, missing_cancel_price, cancel_unknown_date = await asyncio.to_thread(
                    sales_ctx.scope.category_summary, "cancelled")
                all_waiting, all_waiting_amount, all_waiting_missing = await asyncio.to_thread(
                    sales_ctx.scope.active_summary)
                all_time = {
                    "sales_count": int(all_sales_count),
                    "revenue": round(float(all_revenue), 2),
                    "missing_price": int(all_missing_price),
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
                }

        profit = None
        profit_ctx = self._optional_feature_context(telegram_id, Feature.PROFIT)
        if profit_ctx is not None:
            await asyncio.to_thread(self._apply_costs, profit_ctx)
            summary = await asyncio.to_thread(profit_ctx.scope.period_profit_summary, start_iso, end_iso)
            profit = {
                "gross_profit": round(float(summary["gross_profit"]), 2),
                "missing_cost": int(summary["missing_cost"]),
                "costed_count": int(summary["costed_count"]),
            }
            if all_time is not None:
                all_summary = await asyncio.to_thread(
                    profit_ctx.scope.period_profit_summary, "0001-01-01T00:00:00Z", iso(now_utc + timedelta(seconds=1)))
                all_rows = await asyncio.to_thread(
                    profit_ctx.scope.period_profit_rows, "0001-01-01T00:00:00Z", iso(now_utc + timedelta(seconds=1)))
                from modules.profit import net_summary
                net = net_summary(all_rows, await asyncio.to_thread(profit_ctx.scope.get_settings))
                all_time.update({
                    "gross_profit": round(float(all_summary["gross_profit"]), 2),
                    "net_profit": round(float(net["net_profit"]), 2),
                    "missing_cost": int(all_summary["missing_cost"]),
                    "costed_count": int(all_summary["costed_count"]),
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
            "high_views_no_deals_count": no_deals if views_known and deals_known else None,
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
            await asyncio.to_thread(self._apply_costs, profit_ctx)
            summary = await asyncio.to_thread(
                profit_ctx.scope.period_profit_summary, start_iso, end_iso
            )
            from modules.profit import net_summary
            profit_rows = await asyncio.to_thread(
                profit_ctx.scope.period_profit_rows, start_iso, end_iso
            )
            profit_settings = await asyncio.to_thread(profit_ctx.scope.get_settings)
            net = net_summary(profit_rows, profit_settings)
            profit = {
                "sales_count": int(summary["sales_count"]),
                "revenue": round(float(summary["revenue"]), 2),
                "recorded_cost": round(float(summary["recorded_cost"]), 2),
                "gross_profit": round(float(summary["gross_profit"]), 2),
                "costed_count": int(summary["costed_count"]),
                "missing_cost": int(summary["missing_cost"]),
                "missing_price": int(summary["missing_price"]),
                "commission": round(float(net["commission"]), 2),
                "net_profit": round(float(net["net_profit"]), 2),
                "net_count": int(net["net_count"]),
                "no_commission": int(net["no_commission"]),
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

    async def miniapp_buyers(self, telegram_id: int, *, limit: int = 50, offset: int = 0,
                             sort: str = "spent") -> dict:
        """Buyer CRM по сделкам аккаунта; публичные профили Playerok кэшируются ограниченно."""
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_SALES)
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        last_sync = str(settings.get("buyer_crm_sync_at") or "")
        now = self.repo.clock().astimezone(timezone.utc)
        should_backfill = True
        if last_sync:
            try:
                previous_sync = datetime.strptime(last_sync, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                should_backfill = (now - previous_sync).total_seconds() >= 3600
            except ValueError:
                should_backfill = True

        backfilled = 0
        profiles_checked = 0
        if should_backfill:
            # Buyer ID мог не попасть в краткую модель старой сделки. Поднимаем
            # ограниченный пакет за проход, иначе CRM годами остаётся неполной.
            missing = await asyncio.to_thread(ctx.scope.deals_missing_buyer_ids, 30)
            for row in missing:
                deal_id = str(row.get("playerok_deal_id") or "")
                if not deal_id:
                    continue
                try:
                    fresh = await client.get_deal(deal_id)
                    buyer_id = str(fresh.get("buyer_id") or "").strip()
                    if fresh.get("direction") == "OUT" and str(fresh.get("id") or "") == deal_id and buyer_id:
                        backfilled += int(await asyncio.to_thread(ctx.scope.set_deal_buyer_id, deal_id, buyer_id))
                except Exception as error:  # noqa: BLE001 — CRM не должен падать из-за старой сделки
                    log.debug("buyer_crm_backfill: %s", type(error).__name__)

            # get_user возвращает только публичный профиль. Не опрашиваем более пяти покупателей
            # за час и повторяем отсутствующие профили не чаще раза в 30 дней.
            profile_cutoff = iso(now - timedelta(days=30))
            candidates = await asyncio.to_thread(ctx.scope.buyers_missing_public_profiles, profile_cutoff, 5)
            for row in candidates:
                buyer_id = str(row.get("buyer_id") or "").strip()
                if not buyer_id:
                    continue
                try:
                    profile = await client.get_user_profile(buyer_id)
                    if str(profile.get("id") or "") != buyer_id:
                        continue
                    profiles_checked += int(await asyncio.to_thread(
                        ctx.scope.save_buyer_public_profile, buyer_id,
                        username=profile.get("username"), display_name=profile.get("display_name"),
                    ))
                except Exception as error:  # noqa: BLE001 — временные API ошибки не кэшируем
                    log.debug("buyer_crm_profile: %s", type(error).__name__)

            # В том числе фиксируем пустой проход, иначе CRM опрашивал бы Playerok на каждом открытии.
            await asyncio.to_thread(ctx.scope.update_settings, {"buyer_crm_sync_at": iso(now)})

        bounded_limit = max(1, min(int(limit), 50))
        bounded_offset = max(0, min(int(offset), 1_000_000))
        bounded_sort = str(sort or "spent").strip().lower()
        if bounded_sort not in {"spent", "sales", "recent", "average"}:
            raise ValueError("unsupported_buyer_sort")
        total = await asyncio.to_thread(ctx.scope.buyer_crm_count)
        rows = await asyncio.to_thread(ctx.scope.buyer_crm_list, bounded_limit, bounded_offset,
                                       sort=bounded_sort)
        enriched = []
        for row in rows:
            deals = max(0, int(row.get("deals_count") or 0))
            sales = max(0, int(row.get("sales_count") or 0))
            purchases = max(0, int(row.get("purchase_count") or sales))
            refunds = max(0, int(row.get("refunds_count") or 0))
            spent = max(0.0, float(row.get("spent_total") or 0))
            if refunds >= 2 and refunds / max(1, deals) >= 0.25:
                suggested, reason = "watch", "Есть повторные возвраты в истории. Проверьте сделки вручную."
            elif purchases >= 3 or spent >= 5000:
                suggested, reason = "vip", "Повторные покупки или высокий суммарный объём покупок."
            else:
                suggested, reason = "regular", "Пока недостаточно подтверждённых признаков для VIP-сегмента."
            enriched.append({**row, "purchase_count": purchases,
                             "suggested_segment": suggested, "segment_reason": reason,
                             "repeat_buyer": purchases >= 2,
                             "average_order_value": round(spent / purchases, 2) if purchases else None})
        coverage = await asyncio.to_thread(ctx.scope.buyer_crm_coverage)
        return {"items": enriched, "count": len(enriched), "total": total,
                "offset": bounded_offset, "limit": bounded_limit, "sort": bounded_sort,
                "has_more": bounded_offset + len(enriched) < total,
                "backfilled": backfilled, "profiles_checked": profiles_checked,
                "coverage": coverage,
                "note": "Покупки = только подтверждённые (CONFIRMED) сделки. Оплаченные, но не подтверждённые сделки показаны в active_count, возвраты — отдельно. Часть старых сделок может не иметь ID покупателя; они показаны отдельно в покрытии CRM."}

    async def miniapp_accounts_analytics(self, telegram_id: int, period_days: int = 30) -> dict:
        """Сводка по собственным подключениям пользователя; только локально сохранённые сделки."""
        if isinstance(period_days, bool) or int(period_days) not in {7, 30, 90}:
            raise ValueError("unsupported_period")
        days = int(period_days)
        base = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.SALES_STATS)
        now = self.repo.clock().astimezone(timezone.utc)
        start = iso(now - timedelta(days=days))
        end = iso(now + timedelta(seconds=1))
        connections = await asyncio.to_thread(base.scope.list_connections)
        rows: list[dict] = []
        for index, connection in enumerate(connections, 1):
            scoped = base.for_connection(connection.id)
            settings = await asyncio.to_thread(scoped.scope.get_settings)
            if settings.get("stats_visible", True) is False:
                rows.append({"connection_id": connection.id, "label": f"Аккаунт {index}", "visible": False,
                             "sales_count": None, "revenue": None, "refund_count": None, "refund_amount": None,
                             "profit": None})
                continue
            sales_count, revenue, missing = await asyncio.to_thread(
                scoped.scope.period_summary, "success_at", start, end)
            refund_count, refund_amount, _ = await asyncio.to_thread(
                scoped.scope.period_summary, "refund_at", start, end)
            profit = None
            if Feature.PROFIT in base.enabled_features:
                await asyncio.to_thread(self._apply_costs, scoped)
                summary = await asyncio.to_thread(scoped.scope.period_profit_summary, start, end)
                profit_rows = await asyncio.to_thread(scoped.scope.period_profit_rows, start, end)
                from modules.profit import net_summary
                net = net_summary(profit_rows, settings)
                profit = round(float(net.get("net_profit") or 0), 2)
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
        return {"period_days": days, "start_at": start, "end_at": end, "accounts": rows,
                "aggregate": aggregate,
                "note": "Данные только из локальной истории сделок подключений. Отсутствующие и не синхронизированные сделки не учитываются."}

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

    async def miniapp_listing_template(
        self, telegram_id: int, mode: str, game_id: str = "", category_id: str = "", obtaining_id: str = "",
        option_ids: list[str] | None = None, data_fields: dict[str, str] | None = None,
    ) -> bytes:
        mode = str(mode or "")
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_template_mode")
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        prefill = None
        if any((game_id, category_id, obtaining_id)):
            game_key, category_key, obtaining_key = map(
                lambda value: str(value or "").strip(), (game_id, category_id, obtaining_id)
            )
            if not all((game_key, category_key, obtaining_key)) or any(
                len(value) > 128 for value in (game_key, category_key, obtaining_key)
            ):
                raise ValueError("Выберите игру, категорию и способ получения из списков.")
            _ctx, _connection_id, client = await self._api(telegram_id, feature)
            game = await client.get_catalog_game(game_key)
            categories = game.get("categories") or []
            category = next((row for row in categories if str(row.get("id") or "") == category_key), None)
            if category is None:
                raise ValueError("Категория не относится к выбранной игре. Выберите её заново.")
            obtaining_types = await client.get_catalog_obtaining_types(category_key)
            obtaining = next((row for row in obtaining_types
                              if str(row.get("id") or "") == obtaining_key), None)
            if obtaining is None:
                raise ValueError("Способ получения недоступен в выбранной категории. Выберите его заново.")
            category_details = await client.get_catalog_category(category_key)
            available_options = []
            for option in category_details.get("options") or []:
                if not isinstance(option, dict):
                    continue
                required = ("id", "group", "label", "type", "field", "value")
                if (all(option.get(key) is not None for key in required)
                        and str(option.get("type") or "").upper() in {"SELECTOR", "SWITCH"}):
                    normalized = {key: option.get(key) for key in required}
                    normalized["multiple"] = bool(option.get("multiple"))
                    limit = option.get("value_range_limit")
                    if isinstance(limit, dict):
                        normalized["value_range_limit"] = {
                            key: limit.get(key) for key in ("min", "max") if limit.get(key) is not None
                        }
                    available_options.append(normalized)

            if option_ids is None:
                option_ids = []
            if (not isinstance(option_ids, list) or len(option_ids) > 100
                    or any(not isinstance(value, str) or not value.strip() or len(value) > 128
                           for value in option_ids)):
                raise ValueError("Некорректный выбор параметров категории.")
            if len(set(option_ids)) != len(option_ids):
                raise ValueError("Одна из опций категории выбрана несколько раз.")
            options_by_id = {str(option["id"]): option for option in available_options}
            unknown_options = set(option_ids) - options_by_id.keys()
            if unknown_options:
                raise ValueError("Параметры категории устарели. Выберите категорию и параметры заново.")
            selected_set = set(option_ids)
            option_groups: dict[str, list[dict]] = {}
            for option in available_options:
                group_key = str(option.get("field") or option.get("group") or option.get("id"))
                option_groups.setdefault(group_key, []).append(option)
            for group_rows in option_groups.values():
                if str(group_rows[0].get("type") or "").upper() != "SELECTOR":
                    continue
                chosen = [row for row in group_rows if str(row["id"]) in selected_set]
                group_name = str(group_rows[0].get("group") or group_rows[0].get("label") or "параметр")
                if not chosen and len(group_rows) == 1:
                    selected_set.add(str(group_rows[0]["id"]))
                    chosen = [group_rows[0]]
                if not chosen:
                    raise ValueError(f"Выберите параметр «{group_name}» перед скачиванием шаблона.")
                if not bool(group_rows[0].get("multiple")) and len(chosen) != 1:
                    raise ValueError(f"Для параметра «{group_name}» можно выбрать только одно значение.")
            selected_options = [option for option in available_options if str(option["id"]) in selected_set]

            raw_data_fields = await client.get_catalog_data_fields(category_key, obtaining_key)
            available_data_fields: dict[str, dict] = {}
            for raw in raw_data_fields:
                if not isinstance(raw, dict):
                    continue
                field_id = str(raw.get("id") or "").strip()
                label = str(raw.get("label") or "").strip()[:160]
                field_type = str(raw.get("type") or "").upper()
                input_type = str(raw.get("input_type") or "INPUT").upper()
                if (field_id and label and field_type == "ITEM_DATA"
                        and input_type in {"INPUT", "TEXTAREA"}):
                    available_data_fields[field_id] = {
                        "id": field_id, "label": label, "type": "ITEM_DATA",
                        "input_type": input_type, "copyable": bool(raw.get("copyable")),
                        "hidden": bool(raw.get("hidden")), "required": bool(raw.get("required")),
                    }

            if data_fields is None:
                data_fields = {}
            if (not isinstance(data_fields, dict) or len(data_fields) > 48
                    or any(not isinstance(field_id, str) or not field_id.strip() or len(field_id) > 128
                           or not isinstance(value, str) or len(value) > 10_000
                           for field_id, value in data_fields.items())):
                raise ValueError("Некорректные данные обязательных полей товара.")
            unknown_fields = set(data_fields) - available_data_fields.keys()
            if unknown_fields:
                raise ValueError("Список полей товара устарел. Выберите способ получения заново.")
            selected_data_fields = []
            for field_id, definition in available_data_fields.items():
                value = data_fields.get(field_id, "")
                if definition["required"] and not value.strip():
                    raise ValueError(f"Заполните обязательное поле «{definition['label']}».")
                if value.strip():
                    selected_data_fields.append({**definition, "value": value})

            prefill = {
                "game_name": str(game.get("name") or game.get("title") or ""),
                "category_id": category_key,
                "category_name": str(category.get("name") or category.get("title") or ""),
                "obtaining_id": obtaining_key,
                "obtaining_name": str(obtaining.get("name") or obtaining.get("title") or ""),
                "options": selected_options,
                "data_fields": selected_data_fields,
            }
        else:
            # Backward-compatible generic template; UI uses the named catalog selectors above.
            await asyncio.to_thread(self.perms.authorize, telegram_id, feature)
        return await asyncio.to_thread(
            build_import_template_workbook, recreate=(mode == "recreate"), prefill=prefill
        )

    async def miniapp_listing_prepare(self, telegram_id: int, mode: str, payload: bytes) -> dict:
        mode = str(mode or "")
        if mode not in {"create", "recreate"} or not isinstance(payload, bytes) or len(payload) > 5 * 1024 * 1024:
            raise ValueError("invalid_listing_upload")
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        ctx, connection_id, client = await self._api(telegram_id, feature)
        parser = parse_recreation_workbook if mode == "recreate" else parse_creation_workbook
        items = await asyncio.to_thread(parser, payload)
        if not items:
            raise ValueError("В Excel нет строк для обработки.")
        # Сервер повторно сверяет строки с актуальным каталогом: обязательные поля,
        # принадлежность способа получения категории и устаревшие ID опций.
        problems = await self._catalog_row_problems(client, items)
        if problems:
            raise ValueError(self._catalog_problems_message(problems))
        if mode == "recreate":
            if len(items) > 10:
                raise ValueError("За одну операцию можно пересоздать не более 10 карточек.")
            for row in items:
                old_id = str(row.get("old_item_id") or "").strip()
                existing = await client.get_item(old_id)
                if str((existing or {}).get("id") or "") != old_id:
                    raise ValueError("Одна из старых карточек не найдена в активном аккаунте.")
        token = secrets.token_hex(8)
        pending = {"telegram_id": int(telegram_id), "user_id": int(ctx.user_id), "connection_id": int(connection_id),
                   "mode": mode, "items": items, "created_at": self.repo.now_iso()}
        await self._excel_store_pending(ctx, token, pending)
        preview = []
        for index, row in enumerate(items, 1):
            preview.append({"row": index, "name": str(row.get("name") or "")[:120],
                            "price": row.get("price"),
                            "old_item_id": str(row.get("old_item_id") or "")[:128] if mode == "recreate" else None})
        return {"ready": True, "mode": mode, "count": len(items), "preview": preview,
                "confirmation_token": token, "expires_in_seconds": int(self.EXCEL_UPLOAD_TTL.total_seconds()),
                "message": "Импорт новых товаров создаёт черновики. Recreate удаляет старую карточку только после проверки новой APPROVED."}

    async def miniapp_excel_listing_confirm(self, telegram_id: int, token: str) -> dict:
        reply = await self.excel_write_confirm(telegram_id, token)
        return {"success": reply.text.startswith("Пересоздано:") or reply.text.startswith("📄 Импорт завершён:"),
                "message": reply.text[:3500]}

    async def miniapp_excel_listing_cancel(self, telegram_id: int, token: str) -> dict:
        reply = await self.excel_write_cancel(telegram_id, token)
        return {"success": reply.text.startswith("✅"), "message": reply.text[:1000]}

    async def miniapp_buyer_profile_update(self, telegram_id: int, buyer_id: str, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) - {"segment", "tags", "note"}:
            raise ValueError("invalid_buyer_profile")
        if not isinstance(payload.get("segment", "regular"), str) or not isinstance(payload.get("note", ""), str):
            raise ValueError("invalid_buyer_profile")
        tags = payload.get("tags", [])
        if not isinstance(tags, list) or len(tags) > 10 or any(not isinstance(tag, str) for tag in tags):
            raise ValueError("invalid_buyer_tags")
        note = payload.get("note", "")
        if len(note) > 500 or len(str(buyer_id or "")) > 128:
            raise ValueError("invalid_buyer_profile")
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.NEW_SALES)
        result = await asyncio.to_thread(
            ctx.scope.buyer_profile_save, buyer_id, payload.get("segment", "regular"), tags, note
        )
        if result is None:
            raise ValueError("Покупатель не найден в истории активного аккаунта.")
        await asyncio.to_thread(ctx.scope.log, "buyer_profile_update", "ok", f"buyer={str(buyer_id)[:64]}")
        return result

    @staticmethod
    def _miniapp_buyer_labels(scope) -> dict[str, str]:
        """Публичные подписи покупателей из локального CRM-кэша текущего аккаунта."""
        labels = {}
        for row in scope.buyer_crm_list(200):
            buyer_id = str(row.get("buyer_id") or "")
            display_name = str(row.get("buyer_display_name") or "").strip()
            username = str(row.get("buyer_username") or "").strip().lstrip("@")
            if display_name and username:
                label = f"{display_name} (@{username})"
            elif username:
                label = f"@{username}"
            else:
                label = display_name or "Покупатель Playerok"
            if buyer_id:
                labels[buyer_id] = label[:180]
        return labels

    @staticmethod
    def _miniapp_chat_participants(user_ids: list[str], buyer_labels: dict[str, str]) -> list[dict]:
        # Не подписываем собственного продавца как покупателя: возвращаем только известные CRM-профили.
        return [{"id": user_id[:128], "label": buyer_labels[user_id]}
                for user_id in user_ids[:8] if user_id in buyer_labels]

    async def miniapp_chats(self, telegram_id: int, cursor: str | None = None) -> dict:
        """Inbox: список чатов только текущего подключения; персональные подписи — из CRM-кэша."""
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        page = await client.list_chats(cursor, first=20)
        buyer_labels = await asyncio.to_thread(self._miniapp_buyer_labels, ctx.scope)
        items = []
        for row in page.get("items") or []:
            chat_id = str(row.get("id") or "").strip()
            if not chat_id:
                continue
            user_ids = [str(value)[:128] for value in row.get("user_ids") or [] if value]
            deal_ids = [str(value)[:128] for value in row.get("deal_ids") or [] if value]
            participants = self._miniapp_chat_participants(user_ids, buyer_labels)
            items.append({"id": chat_id[:128], "user_ids": user_ids[:8], "participants": participants,
                          "deal_ids": deal_ids[:8],
                          "unread": max(0, min(int(row.get("unread") or 0), 100000))})
        unread = await client.count_unread_chats()
        return {"items": items, "unread_chats": max(0, int(unread)),
                "has_next": bool(page.get("has_next")), "end_cursor": page.get("end_cursor")}

    async def miniapp_chat_detail(self, telegram_id: int, chat_id: str) -> dict:
        chat_id = str(chat_id or "").strip()
        if not chat_id or len(chat_id) > 128 or any(ch.isspace() for ch in chat_id):
            raise ValueError("invalid_chat_id")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        chat = await client.get_chat(chat_id)
        if str(chat.get("id") or "") != chat_id:
            raise ValueError("Чат не принадлежит активному аккаунту.")
        user_ids = [str(value)[:128] for value in chat.get("user_ids") or [] if value][:8]
        buyer_labels = await asyncio.to_thread(self._miniapp_buyer_labels, ctx.scope)
        participants = self._miniapp_chat_participants(user_ids, buyer_labels)
        messages = chat.get("messages") if isinstance(chat.get("messages"), list) else []
        safe_messages = []
        for row in messages[-50:]:
            if not isinstance(row, dict):
                continue
            text = str(row.get("text") or "")[:2000]
            if text:
                safe_messages.append({"id": str(row.get("id") or "")[:128], "text": text,
                                      "created_at": str(row.get("created_at") or "")[:40],
                                      "sender_id": str(row.get("sender_id") or "")[:128]})
        return {"id": chat_id, "user_ids": user_ids, "participants": participants,
                "deal_ids": [str(value)[:128] for value in chat.get("deal_ids") or []][:8],
                "messages": safe_messages, "messages_available": bool(messages)}

    async def miniapp_chat_mark_read(self, telegram_id: int, chat_id: str) -> dict:
        chat_id = str(chat_id or "").strip()
        if not chat_id or len(chat_id) > 128 or any(ch.isspace() for ch in chat_id):
            raise ValueError("invalid_chat_id")
        _ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        chat = await client.get_chat(chat_id)
        if str(chat.get("id") or "") != chat_id:
            raise ValueError("Чат не принадлежит активному аккаунту.")
        confirmed = await client.mark_chat_read(chat_id)
        return {"confirmed": bool(confirmed),
                "message": "Playerok подтвердил прочтение." if confirmed else "Запрос принят; проверьте счётчик непрочитанных позже."}

    async def miniapp_chat_mark_all_read(self, telegram_id: int, *, confirm: bool, limit: int = 100) -> dict:
        if confirm is not True:
            raise ValueError("Требуется подтверждение массовой отметки прочитанного.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("Некорректный лимит чатов.")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        result = await client.mark_all_chats_read(limit=limit)
        await asyncio.to_thread(ctx.scope.log, "miniapp_chats_mark_all_read", "ok",
                                f"marked={int(result.get('marked') or 0)};failed={int(result.get('failed') or 0)}")
        return {"marked": max(0, int(result.get("marked") or 0)),
                "failed": max(0, int(result.get("failed") or 0)),
                "unread_left": int(result.get("unread_left", -1))}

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
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        timezone_name = str(settings.get("stats_timezone") or DEFAULT_STATS_TZ_NAME)[:64]
        return build_sales_heatmap(confirmed, now=now, days=days, timezone_name=timezone_name)

    async def miniapp_deal_deadlines(self, telegram_id: int) -> dict:
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.SALES_STATS)
        rows = await asyncio.to_thread(ctx.scope.deadline_deals, 200)
        return build_deadline_snapshot(rows, now=self.repo.clock())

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
        except Exception as error:  # noqa: BLE001 — профиль остаётся полезен даже если endpoint баланса недоступен
            balance_error = type(error).__name__
        return {"connection_id": connection_id, "account": snapshot, "balance": balance,
                "balance_available": balance is not None,
                "note": "Показаны только данные собственного подключённого аккаунта."}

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
            ratings: list[float] = []
            for row in stored:
                try:
                    rating = float(row.get("rating"))
                    if 1 <= rating <= 5:
                        ratings.append(rating)
                except (TypeError, ValueError):
                    pass
            next_offset = offset + len(stored)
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
        except ClientAuthError:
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
            rating_raw = row.get("rating")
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
        if cursor_returned and end_cursor == cursor and len(safe_items) >= 24:
            raise ClientTransientError("Playerok не продвинул курсор отзывов.")
        reported_more = bool(total_count is not None and stored_count < total_count and cursor_is_usable)
        # Full page + a new cursor is evidence of continuation even when an API
        # version omits totalCount and incorrectly clears hasNextPage.
        full_page_with_cursor = len(safe_items) >= 24 and cursor_is_usable
        has_next = (bool(page_data.get("has_next") and cursor_is_usable)
                    or reported_more or full_page_with_cursor)

        if cursor is None:
            sync_reader = getattr(ctx.scope, "seller_review_sync_status", None)
            sync_state = await asyncio.to_thread(sync_reader) if callable(sync_reader) else None
            # A completed local sync is the complete history we have already
            # collected. Prefer it when the upstream first page stops early.
            if (isinstance(sync_state, dict) and sync_state.get("synced_at")
                    and sync_state.get("partial") is not True
                    and int(stored_count or 0) > len(safe_items)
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
        if cursor is None:
            await asyncio.to_thread(ctx.scope.update_settings, {"seller_reviews_cache": result})
        return result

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
        except (ClientAuthError, ClientForbidden):
            # 401/403 are definitive permission failures, not transient outages.
            # Never mask a wallet endpoint prohibition with an old cached snapshot.
            raise
        except Exception:
            if cursor is None:
                cached = (await asyncio.to_thread(ctx.scope.get_settings)).get("seller_transactions_cache")
                if isinstance(cached, dict) and isinstance(cached.get("items"), list):
                    return {**cached, "stale": True,
                            "warning": "Playerok временно недоступен. Показаны последние успешно загруженные операции."}
            raise
        page_data = page if isinstance(page, dict) else {}
        items = [dict(row) for row in (page_data.get("items") or []) if isinstance(row, dict)]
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
                    invalid_amounts += 1
                    parsed[field] = None
                else:
                    parsed[field] = amount
            value, fee = parsed["value"], parsed["fee"]
            direction = str(row.get("direction") or "").strip().upper()
            if value is not None and direction in {"IN", "INCOMING"}:
                inflow += abs(value)
            elif value is not None and direction in {"OUT", "OUTGOING"}:
                outflow += abs(value)
            if fee is not None:
                fees += abs(fee)
        end_cursor = page_data.get("end_cursor")
        result = {"items": items, "has_next": bool(page_data.get("has_next") and end_cursor),
                  "end_cursor": end_cursor, "total": page_data.get("total"),
                  "page_summary": {"inflow": str(inflow), "outflow": str(outflow), "fees": str(fees)},
                  "invalid_amount_count": invalid_amounts, "stale": False}
        if cursor is None:
            await asyncio.to_thread(ctx.scope.update_settings, {"seller_transactions_cache": result})
        return result

    async def miniapp_promotion_options(self, telegram_id: int, item_id: str) -> dict:
        item_id = str(item_id or "").strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            raise ValueError("invalid_item_id")
        _ctx, _connection_id, client = await self._api(telegram_id, Feature.ITEMS_LIST)
        return await client.get_promotion_options(item_id)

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

    async def miniapp_promotion_purchase(
        self, telegram_id: int, item_id: str, priority_status_id: str, request_id: str,
    ) -> dict:
        """Однократная покупка статуса продвижения с проверкой тарифа, цены и баланса."""
        item_id = str(item_id or "").strip()
        priority_status_id = str(priority_status_id or "").strip()
        request_id = str(request_id or "").strip()
        if (not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id)
                or not priority_status_id or len(priority_status_id) > 128
                or any(ch.isspace() for ch in priority_status_id)
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", request_id)):
            raise ValueError("invalid_promotion_purchase")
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
        if option.get("is_free") or price <= 0:
            raise ValueError("Этот статус бесплатный и не требует покупки.")
        if available < price:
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

    async def miniapp_chat_send_image(
        self, telegram_id: int, chat_id: str, image_bytes: bytes, mime_type: str,
        text: str, request_id: str,
    ) -> dict:
        chat_id = str(chat_id or "").strip()
        text = str(text or "").strip()
        request_id = str(request_id or "").strip()
        allowed_mimes = {"image/jpeg", "image/png", "image/webp"}
        if (not chat_id or len(chat_id) > 128 or any(ch.isspace() for ch in chat_id)
                or not 16 <= len(request_id) <= 100 or not re.fullmatch(r"[A-Za-z0-9_-]+", request_id)
                or len(text) > 1000 or mime_type not in allowed_mimes
                or not isinstance(image_bytes, bytes) or not image_bytes or len(image_bytes) > 4 * 1024 * 1024):
            raise ValueError("invalid_chat_image")
        signatures = {
            "image/jpeg": image_bytes.startswith(b"\xff\xd8\xff"),
            "image/png": image_bytes.startswith(b"\x89PNG\r\n\x1a\n"),
            "image/webp": len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP",
        }
        if not signatures.get(mime_type, False):
            raise ValueError("invalid_image_signature")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        if text:
            policy = review_playerok_text(text, kind="message")
            if policy["blocking"]:
                codes = ",".join(item["code"] for item in policy["findings"] if item["blocking"])
                await asyncio.to_thread(ctx.scope.log, "miniapp_chat_image", "denied", f"policy={codes[:120]}")
                raise ValueError("Исправьте текст сообщения перед отправкой изображения.")
        chat = await client.get_chat(chat_id)
        if str(chat.get("id") or "") != chat_id:
            raise ValueError("Чат не найден в активном аккаунте.")
        claimed = await asyncio.to_thread(ctx.scope.claim_event, "miniapp_chat_image", request_id)
        if not claimed:
            return {"status": "duplicate", "message": "Этот запрос уже отправлялся. Проверьте чат перед повтором."}
        try:
            await client.send_message_with_image(chat_id, image_bytes, text or None)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_image", "unknown", f"chat={chat_id};request={request_id[:32]}")
            raise
        except Exception as error:  # noqa: BLE001 — исход отправки неясен, повторять нельзя
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_image", "unknown", f"chat={chat_id};{type(error).__name__}")
            return {"status": "unknown", "message": "Исход отправки неизвестен. Проверьте чат в Playerok; автоматического повтора нет."}
        await asyncio.to_thread(ctx.scope.log, "miniapp_chat_image", "ok", f"chat={chat_id};request={request_id[:32]}")
        return {"status": "sent", "message": "Изображение отправлено."}

    async def miniapp_chat_send(self, telegram_id: int, chat_id: str, text: str, request_id: str) -> dict:
        chat_id, text, request_id = str(chat_id or "").strip(), str(text or "").strip(), str(request_id or "").strip()
        if (not chat_id or len(chat_id) > 128 or any(ch.isspace() for ch in chat_id)
                or not text or len(text) > 2000 or not 16 <= len(request_id) <= 100
                or not re.fullmatch(r"[A-Za-z0-9_-]+", request_id)):
            raise ValueError("invalid_chat_message")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
        policy = review_playerok_text(text, kind="message")
        if policy["blocking"]:
            codes = ",".join(item["code"] for item in policy["findings"] if item["blocking"])
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_send", "denied", f"policy={codes[:120]}")
            raise ValueError("Сообщение содержит внешние контакты, стороннюю ссылку или предложение оплаты вне Playerok. Исправьте текст.")
        chat = await client.get_chat(chat_id)
        if str(chat.get("id") or "") != chat_id:
            raise ValueError("Чат не найден в активном аккаунте.")
        claimed = await asyncio.to_thread(ctx.scope.claim_event, "miniapp_chat_send", request_id)
        if not claimed:
            return {"status": "duplicate", "message": "Этот запрос уже отправлялся. Проверьте чат перед повтором."}
        try:
            await client.send_message(chat_id, text)
        except asyncio.CancelledError:
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_send", "unknown", f"chat={chat_id};request={request_id[:32]}")
            raise
        except Exception as error:  # noqa: BLE001 — отправка могла пройти, claim оставляем
            await asyncio.to_thread(ctx.scope.log, "miniapp_chat_send", "unknown", f"chat={chat_id};{type(error).__name__}")
            return {"status": "unknown", "message": "Исход отправки неизвестен. Проверьте чат в Playerok; автоматического повтора нет."}
        await asyncio.to_thread(ctx.scope.log, "miniapp_chat_send", "ok", f"chat={chat_id};request={request_id[:32]}")
        return {"status": "sent", "message": "Сообщение отправлено."}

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

    async def miniapp_seller_intelligence(self, telegram_id: int) -> dict:
        """Прозрачные рекомендации и консервативный прогноз только по синхронизированным фактам."""
        ctx, _connection_id, _client = await self._api(telegram_id, Feature.SALES_STATS)
        now = self.repo.clock()
        today = now.astimezone(timezone.utc).date()
        start_dt = datetime.combine(today - timedelta(days=27), datetime.min.time(), tzinfo=timezone.utc)
        end_dt = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
        rows = await asyncio.to_thread(ctx.scope.sales_daily_series, iso(start_dt), iso(end_dt))
        # Не вызываем miniapp_analytics повторно: он заново загружает весь каталог
        # Playerok. Для рекомендаций используем последний локальный снимок карточек.
        metric_summary = await asyncio.to_thread(ctx.scope.item_metric_summary)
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
        }
        from modules.seller_intelligence import build_sales_forecast, build_seller_insights
        forecast = build_sales_forecast(rows, today, history_days=28)
        profit_ctx = await asyncio.to_thread(self._optional_feature_context, telegram_id, Feature.PROFIT)
        profit = None
        if profit_ctx is not None:
            start_7 = iso(datetime.combine(today - timedelta(days=6), datetime.min.time(), tzinfo=timezone.utc))
            profit = await asyncio.to_thread(profit_ctx.scope.period_profit_summary, start_7, iso(end_dt))
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        commission_configured = settings.get("commission_default") in (10, 20) or bool(settings.get("commission_by_item"))
        insights = build_seller_insights(
            analytics=analytics, forecast=forecast, profit=profit,
            expired_count=int(analytics.get("expired_count") or 0),
            commission_configured=commission_configured,
        )
        return {"forecast": forecast, "insights": insights, "analytics": {
            "items_count": analytics.get("items_count"), "views_total": analytics.get("views_total"),
            "conversion_percent": analytics.get("conversion_percent"),
            "high_views_no_deals_count": analytics.get("high_views_no_deals_count"),
            "expired_count": analytics.get("expired_count"),
        }, "generated_at": iso(now), "engine": "rules_v1",
            "note": "Рекомендации рассчитаны локально по статистике. Генеративная AI-модель и внешние данные не используются."}

    async def miniapp_operations(self, telegram_id: int) -> dict:
        """Control Center: собственный снимок очередей, Seller Radar и безопасная история."""
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.OPERATIONS_HEALTH)
        warnings: list[str] = []
        try:
            snapshot = await self.operations_health.snapshot(ctx)
        except Exception as error:  # noqa: BLE001 — a local diagnostics failure must not blank the whole Mini App
            log.warning("miniapp_operations_snapshot: %s", type(error).__name__)
            snapshot = OperationsHealthSnapshot(connection_label="", connection_status="не удалось прочитать")
            warnings.append("Не удалось прочитать основную сводку операций. История и остальные разделы доступны отдельно.")
        # Radar and history are supplementary panels. A transient SQLite lock or
        # malformed legacy row must not turn the whole local Control Center into
        # an HTTP 5xx response and hide the main health snapshot.
        try:
            incidents = await self.operations_health.refresh_radar(ctx, snapshot)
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
            "snapshot": asdict(snapshot),
            "incidents": [asdict(item) for item in incidents[:30]],
            # recent_history отдаёт только operation/result/created_at; details никогда не читаются.
            "history": [asdict(item) for item in history],
            "source": "local_database",
            "warnings": warnings,
            "note": "Снимок локальных очередей. Фактический статус карточек и сообщений сверяйте на Playerok.",
        }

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
        ctx = await asyncio.to_thread(self._ctx, telegram_id)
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

    async def miniapp_check_playerok_connection(self, telegram_id: int) -> dict:
        """Явная read-only проверка активного аккаунта через ConnectionManager.check()."""
        ctx = await asyncio.to_thread(self.perms.authorize, telegram_id, Feature.ITEMS_LIST)
        active = await asyncio.to_thread(self._active_conn, ctx)
        if active is None:
            return {"ok": False, "code": "connection_missing", "message": "Аккаунт Playerok не подключён."}
        import time as _time
        started = _time.monotonic()
        try:
            ok = await self.connections.check(ctx, int(active.id))
            code = "ok" if ok else "playerok_unavailable"
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 — не раскрываем сообщения SDK/секреты
            ok, code = False, type(error).__name__[:48]
        elapsed_ms = max(0, int((_time.monotonic() - started) * 1000))
        result = {
            "ok": bool(ok), "code": code, "connection_id": int(active.id),
            "latency_ms": elapsed_ms, "checked_at": iso(self.repo.clock()),
            "message": "Playerok отвечает на проверочный запрос." if ok else "Проверка не пройдена. Проверьте подключение и авторизацию в Telegram-боте.",
        }
        await asyncio.to_thread(ctx.scope.log, "miniapp_connection_check", "ok" if ok else "fail", code)
        return result

    def miniapp_switch_connection(self, telegram_id: int, connection_id: int) -> dict:
        """Переключает только собственный аккаунт; секреты подключения никогда не возвращаются."""
        if isinstance(connection_id, bool) or int(connection_id) <= 0:
            raise ValueError("invalid_connection_id")
        ctx = self._team_operator_ctx(telegram_id)
        connection = ctx.scope.get_connection(int(connection_id))
        if connection is None or connection.status == "disabled":
            raise ValueError("connection_not_available")
        if not ctx.scope.set_active_connection(int(connection_id)):
            raise ValueError("connection_not_available")
        ctx.scope.log("miniapp_connection_switch", "ok", f"connection={int(connection_id)}")
        return {"active_connection_id": int(connection_id), "status": connection.status,
                "message": "Активный аккаунт Playerok переключён."}

    def miniapp_team(self, telegram_id: int) -> dict:
        ctx = self.perms.authorize_basic(telegram_id)
        if ctx.team_role is not None:
            raise AccessDenied("team_owner_only", "Управлять командой может только владелец магазина.")
        return {"members": ctx.scope.team_members_list()}

    def miniapp_team_add(self, telegram_id: int, member_telegram_id: int, role: str) -> dict:
        ctx = self.perms.authorize_basic(telegram_id)
        if ctx.team_role is not None:
            raise AccessDenied("team_owner_only", "Управлять командой может только владелец магазина.")
        if role not in {"operator", "analyst"}:
            raise ValueError("Недопустимая роль сотрудника.")
        member = ctx.scope.team_member_add(member_telegram_id, role)
        if member is None:
            raise ValueError("Этот Telegram ID уже привязан к другой команде или не удалось добавить сотрудника.")
        ctx.scope.log("team_member_add", "ok", f"member={int(member_telegram_id)};role={role}")
        return {"member": member, "message": "Сотрудник добавлен. Доступ появится после открытия Mini App из Telegram."}

    def miniapp_team_remove(self, telegram_id: int, member_id: int) -> dict:
        ctx = self.perms.authorize_basic(telegram_id)
        if ctx.team_role is not None:
            raise AccessDenied("team_owner_only", "Управлять командой может только владелец магазина.")
        removed = ctx.scope.team_member_remove(member_id)
        if not removed:
            raise ValueError("Сотрудник не найден в вашей команде.")
        ctx.scope.log("team_member_remove", "ok", f"member_row={int(member_id)}")
        return {"removed": True}

    async def miniapp_delivery_state(self, telegram_id: int) -> dict:
        """Метаданные шаблонов и проблемных выдач; содержимое секретов не читается и не возвращается."""
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            return {"available": False, "templates": [], "attention": []}
        rows = await self.customer_delivery.list_items(ctx)
        stock_rows = await asyncio.to_thread(ctx.scope.customer_delivery_stock_summary)
        stock_by_template = {str(row["item_id"]): row for row in stock_rows}
        stock_ids_by_template = {}
        for stock_row in stock_rows:
            stock_ids_by_template[str(stock_row["item_id"])] = await asyncio.to_thread(
                ctx.scope.customer_delivery_stock_available_ids, str(stock_row["item_id"]), 50
            )
        specific_item_ids = [str(row.get("item_id") or "") for row in rows
                             if row.get("item_id") and row.get("item_id") != "*"
                             and not str(row.get("item_id") or "").startswith(NAME_PREFIX)]
        name_reader = getattr(ctx.scope, "items_cache_names", None)
        cached_names = (await asyncio.to_thread(name_reader, specific_item_ids)
                        if callable(name_reader) else {})

        # Старые шаблоны могли быть созданы до заполнения items_cache. Для таких
        # записей получаем название из Playerok по ID; get_item в адаптере проверяет
        # владельца карточки, поэтому чужое название не попадёт в шаблон.
        missing_names = [item_id for item_id in specific_item_ids
                         if not str(cached_names.get(item_id) or "").strip()]
        api_reader = getattr(self, "_api", None)
        cache_rows: list[dict] = []
        if missing_names and callable(api_reader):
            try:
                _api_ctx, _api_connection_id, client = await api_reader(telegram_id, Feature.AUTO_DELIVERY)
                semaphore = asyncio.Semaphore(3)

                async def resolve_name(item_id: str) -> tuple[str, dict | None]:
                    async with semaphore:
                        try:
                            item = await client.get_item(item_id)
                        except asyncio.CancelledError:
                            raise
                        except Exception as error:  # noqa: BLE001 — одна старая/удалённая карточка не скрывает остальные шаблоны
                            log.debug("Delivery template name lookup failed item=%s error=%s",
                                      item_id[:32], type(error).__name__)
                            return item_id, None
                    if not isinstance(item, dict) or str(item.get("id") or "") != item_id:
                        return item_id, None
                    name = str(item.get("name") or "").strip()[:180]
                    if not name:
                        return item_id, None
                    return item_id, {
                        "id": item_id, "name": name, "price": item.get("price"),
                        "status": item.get("status"), "created_at": item.get("created_at"),
                        "approval_date": item.get("approval_date"),
                    }

                resolved = await asyncio.gather(*(resolve_name(item_id) for item_id in missing_names[:100]))
                for item_id, cache_row in resolved:
                    if cache_row is not None:
                        cached_names[item_id] = str(cache_row["name"])
                        cache_rows.append(cache_row)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — локальные шаблоны доступны даже без Playerok
                log.debug("Delivery template names unavailable: %s", type(error).__name__)
        if cache_rows:
            await asyncio.to_thread(ctx.scope.items_cache_upsert, cache_rows)
        templates = []
        for row in rows:
            item_id = str(row.get("item_id") or "")[:128]
            if item_id == "*":
                label, kind = "Общий шаблон", "global"
            elif item_id.startswith(NAME_PREFIX):
                label, kind = f"Название содержит: {item_id[len(NAME_PREFIX):]}"[:150], "name"
            else:
                product_name = cached_names.get(item_id)
                label, kind = (str(product_name)[:140], "item") if product_name else (f"Товар {item_id}", "item")
            templates.append({
                "product_name": cached_names.get(item_id, "") if kind == "item" else "",
                "item_id": item_id, "label": label, "kind": kind,
                "enabled": bool(row.get("enabled")), "stock_left": row.get("stock_left"),
                "stock_mode": str(row.get("stock_mode") or "static"),
                "pool": {key: int(stock_by_template.get(item_id, {}).get(key, 0))
                         for key in ("available", "reserved", "sent", "unknown", "abandoned")},
                "available_stock": [{"id": int(entry["id"]), "created_at": entry["created_at"]}
                                    for entry in stock_ids_by_template.get(item_id, [])],
                "updated_at": row.get("updated_at"),
            })
        attention = await asyncio.to_thread(ctx.scope.customer_deliveries_needing_attention)
        settings_reader = getattr(ctx.scope, "get_settings", None)
        delivery_settings = await asyncio.to_thread(settings_reader) if callable(settings_reader) else {}
        return {
            "available": True,
            "auto_pause_on_empty": isinstance(delivery_settings, dict) and delivery_settings.get("stock_auto_pause") is True,
            "templates": templates,
            "attention": [{
                "deal_id": str(row.get("playerok_deal_id") or "")[:100],
                "item_id": str(row.get("item_id") or "")[:128],
                "status": str(row.get("status") or "")[:24],
                "updated_at": row.get("updated_at"),
            } for row in attention[:20]],
        }

    async def miniapp_delivery_set_auto_pause(self, telegram_id: int, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            raise ValueError("enabled_must_be_boolean")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        await asyncio.to_thread(ctx.scope.update_settings, {"stock_auto_pause": enabled})
        await asyncio.to_thread(ctx.scope.log, "customer_delivery_auto_pause_setting", "ok",
                                f"enabled={int(enabled)}")
        return {"enabled": enabled, "message": "Автопауза правила автовыдачи включена." if enabled
                else "Автопауза правила автовыдачи выключена."}

    async def miniapp_delivery_save_template(self, telegram_id: int, item_id: str, payload: str) -> dict:
        """Сохраняет шаблон через CustomerDelivery и SecretStore, не записывая текст в БД/логи."""
        if not isinstance(item_id, str) or not isinstance(payload, str):
            raise ValueError("invalid_delivery_template")
        key = item_id.strip()
        if not key or len(key) > 128:
            raise ValueError("invalid_delivery_item")
        ctx, _connection_id, client = await self._api(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        if key.startswith(NAME_PREFIX):
            name_part = key[len(NAME_PREFIX):]
            saved = await self.customer_delivery.add_by_name(ctx, client, name_part, payload)
            key = NAME_PREFIX + saved
        else:
            await self.customer_delivery.add_item(ctx, client, key, payload)
        return {"saved": True, "item_id": key, "message": "Шаблон зашифрованно сохранён. Его содержимое не отображается в панели."}

    async def miniapp_delivery_toggle_template(self, telegram_id: int, item_id: str, enabled: bool) -> dict:
        if not isinstance(item_id, str) or not isinstance(enabled, bool):
            raise ValueError("invalid_delivery_toggle")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        changed = await self.customer_delivery.toggle_item(ctx, item_id, enabled)
        return {"changed": bool(changed), "enabled": enabled, "message": "Настройка обновлена." if changed else "Шаблон не найден."}

    async def miniapp_delivery_set_limit(self, telegram_id: int, item_id: str, left: int | None) -> dict:
        if not isinstance(item_id, str) or (left is not None and (isinstance(left, bool) or not isinstance(left, int))):
            raise ValueError("invalid_delivery_limit")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        changed = await self.customer_delivery.set_limit(ctx, item_id, left)
        return {"changed": bool(changed), "stock_left": left,
                "message": "Лимит обновлён." if changed else "Шаблон не найден."}

    async def miniapp_delivery_stock_import(self, telegram_id: int, item_id: str, raw_entries: str) -> dict:
        if not isinstance(item_id, str) or not item_id.strip() or not isinstance(raw_entries, str):
            raise ValueError("invalid_delivery_stock_import")
        entries = [line.strip() for line in raw_entries.replace("\r", "").split("\n") if line.strip()]
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        result = await self.customer_delivery.add_stock(ctx, item_id.strip(), entries)
        return {"saved": True, **result, "message": f"Добавлено одноразовых позиций: {result['added']}. Каждая выдаётся только один раз."}

    async def miniapp_delivery_stock_clear(self, telegram_id: int, item_id: str) -> dict:
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError("invalid_delivery_stock_template")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        removed = await self.customer_delivery.clear_stock(ctx, item_id.strip())
        return {"removed": int(removed), "message": f"Удалено неиспользованных позиций: {removed}. Зарезервированные и выданные позиции сохранены."}

    async def miniapp_delivery_stock_remove(self, telegram_id: int, stock_id: int) -> dict:
        if isinstance(stock_id, bool) or not isinstance(stock_id, int) or stock_id <= 0:
            raise ValueError("invalid_delivery_stock_id")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        removed = await self.customer_delivery.remove_stock(ctx, stock_id)
        return {"removed": bool(removed), "message": "Позиция удалена." if removed else "Позиция уже зарезервирована или не найдена."}

    async def miniapp_delivery_remove_template(self, telegram_id: int, item_id: str) -> dict:
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError("invalid_delivery_item")
        ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
        if self.customer_delivery is None:
            raise ValueError("delivery_unavailable")
        removed = await self.customer_delivery.remove_item(ctx, item_id)
        return {"removed": bool(removed), "message": "Шаблон удалён." if removed else "Шаблон не найден."}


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
        return Reply(text, self._menu(ctx))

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
                     "/auto_confirm_on|off — подтверждать сделку после успешной выдачи товара (PRO)\n"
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
                   ("PRO", "+ автоответы, Excel, правка карточек, прибыль, автоподтверждение"),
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
                "Причина: операция перевыставления EXPIRED осталась started или unknown.",
                "1. Проверьте исходную карточку на Playerok.\n2. Убедитесь, создана ли новая карточка.\n3. Только после сверки решайте, нужен ли повторный запуск.",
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
            self._apply_costs(ctx)
            report = build_profit_report(ctx.scope, kind, self.repo.clock())
        except Exception as error:  # noqa: BLE001
            log.error("profit_report: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        return Reply(report, menu)

    @staticmethod
    def _apply_costs(ctx) -> int:
        s = ctx.scope.get_settings()
        return ctx.scope.apply_item_costs(s.get("cost_by_item") or {}, s.get("cost_default"))

    def set_default_cost(self, telegram_id: int, raw: str) -> Reply:
        """Общая себестоимость: для продаж без своей. «off» — убрать. Себестоимость товара/сделки важнее общей."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        text = str(raw).strip().lower()
        if text in ("off", "нет", "-", "убрать"):
            ctx.scope.update_settings({"cost_default": None})
            removed = ctx.scope.clear_default_costs()
            ctx.scope.log("cost_default_set", "ok", "off")
            return Reply(f"✅ Общая себестоимость убрана. Снято с продаж: {removed}.")
        try:
            value = Decimal(text.replace(",", ".").replace(" ", ""))
            if not value.is_finite() or value < 0 or value > Decimal("1000000000"):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return Reply("Общая себестоимость — неотрицательное число, например 150. Чтобы убрать: off.")
        ctx.scope.update_settings({"cost_default": float(value)})
        done = self._apply_costs(ctx)
        ctx.scope.log("cost_default_set", "ok", f"applied={done}")
        return Reply(f"✅ Общая себестоимость {_fmt_money(float(value))} сохранена.\n"
                     f"Проставлено в продажах: {done}. Новые продажи посчитаются сами. "
                     "Себестоимость, заданная для товара или сделки, важнее общей.")

    def profit_sales(self, telegram_id: int) -> Reply:
        """Показывает только собственные подтверждённые сделки, чтобы пользователь мог указать себестоимость."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        try:
            self._apply_costs(ctx)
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

    def cost_deal_start(self, telegram_id: int, pk: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
            ref = ctx.scope.get_deal_ref(int(pk))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (ValueError, TypeError):
            return Reply("Кнопка устарела. Откройте «🧾 Продажи и себестоимость» заново.")
        if ref is None or ref["price"] is None:
            return Reply("Продажа не найдена или у неё неизвестна цена.")
        self._dialog[int(telegram_id)] = _Dialog("cost", "cost", self.repo.clock() + DIALOG_TTL,
                                                 {"id": ref["playerok_deal_id"], "pk": ref["id"], "item_id": ref["item_id"]})
        name = " ".join(str(ref["item_name"] or "Без названия").split())[:60]
        return self._dialog_reply(f"💵 {name}\nЦена продажи: {_fmt_money(ref['price'])}\n\nСколько этот товар стоил вам? Пришлите число.")

    def cost_item_apply(self, telegram_id: int, arg: str) -> Reply:
        """Запоминает себестоимость для товара: проставляется в продажи без своей записи и в будущие продажи."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
            pk, _, raw = (arg or "").partition("_")
            ref = ctx.scope.get_deal_ref(int(pk))
            amount = Decimal(raw)
            if ref is None or not ref["item_id"] or not amount.is_finite() or amount < 0 or amount > Decimal("1000000000000"):
                raise ValueError
            settings = ctx.scope.get_settings()
            costs = dict(settings.get("cost_by_item") or {})
            if len(costs) >= 500 and ref["item_id"] not in costs:
                return Reply("Слишком много товаров с запомненной себестоимостью.")
            costs[str(ref["item_id"])] = float(amount)
            ctx.scope.update_settings({"cost_by_item": costs})
            done = ctx.scope.apply_item_costs(costs, settings.get("cost_default"))
            ctx.scope.log("cost_item_set", "ok", f"applied={done}")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (ValueError, TypeError, InvalidOperation):
            return Reply("Не удалось сохранить. Откройте «🧾 Продажи и себестоимость» заново.")
        name = " ".join(str(ref["item_name"] or "").split())[:50]
        return Reply(f"✅ Для «{name}» запомнила себестоимость {_fmt_money(float(amount))}.\n"
                     f"Проставлено в продажах без себестоимости: {done}. Новые продажи этого товара посчитаются сами.")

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
            lines.append(f"✅ Автоподтверждение исходящих сделок: {on(s.get('auto_confirm_enabled'))}")
            menu.append(("✅ Автоподтверждение вкл/выкл", "m:auto:tg_ac:"))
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
            reply = await self.auto_confirm_toggle(telegram_id, s.get("auto_confirm_enabled") is not True)
        else:
            return await self.auto_hub(telegram_id)
        note = reply.text if reply.text[:1] in ("🚫", "⚠") else "✅ Готово."
        return await self.auto_hub(telegram_id, note)

    async def customer_delivery_flip(self, telegram_id: int, item_id: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
            rows = await self.customer_delivery.list_items(ctx)
            row = None
            if item_id.startswith("_row_") and item_id[5:].isdigit():
                index = int(item_id[5:]) - 1
                if 0 <= index < len(rows):
                    row = rows[index]
            else:
                row = next((r for r in rows if str(r["item_id"]) == item_id), None)
            if row is not None:
                await self.customer_delivery.toggle_item(ctx, str(row["item_id"]), not row["enabled"])
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        return await self.customer_delivery_list(telegram_id)

    def set_deal_cost(self, telegram_id: int, playerok_deal_id: str, cost_raw: str) -> Reply:
        """Записывает/обновляет себестоимость по внешнему ID сделки Playerok."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        deal_key = " ".join(str(playerok_deal_id or "").split())
        if not deal_key or len(deal_key) > 128:
            return Reply("Формат: /cost ID_СДЕЛКИ СЕБЕСТОИМОСТЬ")
        deal = ctx.scope.get_deal_by_playerok_id(deal_key)
        if deal is None:
            return Reply("Сделка не найдена в ваших данных. Проверьте ID или дождитесь синхронизации истории.")
        if deal.success_at is None:
            return Reply("Себестоимость можно указать только для подтверждённой продажи (CONFIRMED).")
        if deal.price is None:
            return Reply("У сделки неизвестна цена Playerok. Себестоимость пока нельзя связать с прибылью.")
        try:
            raw = str(cost_raw).strip().replace(",", ".")
            amount = Decimal(raw)
            if not amount.is_finite() or amount < 0 or amount > Decimal("1000000000000"):
                raise InvalidOperation
            cost = float(amount)
            profit = ctx.scope.set_profit(deal.id, cost)
        except (InvalidOperation, ValueError, TypeError):
            return Reply("Себестоимость должна быть числом от 0 до 1 000 000 000 000. Пример: /cost ID 250")
        except Exception as error:  # noqa: BLE001
            log.error("set_deal_cost: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        return Reply(f"✅ Себестоимость сохранена для сделки {deal_key}.\n"
                     f"Цена продажи: {_fmt_money(deal.price)}\nСебестоимость: {_fmt_money(cost)}\n"
                     f"Валовая прибыль: {_fmt_money(profit)}")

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

    def set_stats_visible(self, telegram_id: int, visible: bool) -> Reply:
        try:
            ctx = self._team_operator_ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        ctx.scope.update_settings({"stats_visible": bool(visible)})
        return Reply("Отчёты статистики включены." if visible else "Отчёты статистики отключены. Данные продолжают собираться.")

    def connections_info(self, telegram_id: int) -> Reply:
        try:
            ctx = self._ctx(telegram_id)
            self.perms.authorize(telegram_id, Feature.ITEMS_LIST)    # подключение нужно любому тарифу
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        names = {"pending": "ожидает подключения", "active": "подключён", "auth_failed": "доступ отклонён Playerok",
                 "error": "ошибка подключения"}
        rows = ctx.scope.list_connections()
        if not rows:
            suffix = "" if ctx.team_role not in (None, "operator") else "\nСпособ передачи доступа ещё настраивается владельцем сервиса."
            return Reply("🔗 Аккаунт Playerok не подключён." + suffix)
        if len(rows) > 1:
            return self.accounts(telegram_id)
        suffix = "" if ctx.team_role not in (None, "operator") else "\nОтключить: /disconnect"
        return Reply("🔗 Аккаунт Playerok: " + names.get(rows[0].status, rows[0].status) + "." + suffix)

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

    # --- подключение аккаунта: email -> код из письма -> токен получает бот ---
    def connect_begin(self, telegram_id: int) -> Reply:
        stage = "authorize_user"
        log.info("Playerok connect_begin stage=start telegram_id=%s auth_flow=SDK-0.3.0-auth_service", telegram_id)
        try:
            ctx = self._team_operator_ctx(telegram_id)
            try:
                self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
            except AccessDenied:
                # Без подписки вход разрешён только при ещё доступном пробном периоде.
                if not (self.config.trial_days > 0 and ctx.scope.trial_eligible()):
                    raise
            stage = "load_accounts"
            if self.auth is None:
                return Reply("Подключение аккаунта сейчас недоступно.")
            reauth_id = None
            rows = ctx.scope.list_connections()
            failed = [r for r in rows if r.status == "auth_failed"]
            if failed:
                reauth_id = next((r.id for r in failed if r.id == ctx.scope.connection_id), failed[0].id)
            elif len(rows) >= self._conn_limit(ctx):
                return Reply(f"Достигнут лимит аккаунтов на вашем тарифе: {self._conn_limit(ctx)}. "
                             "Отключить лишний: /accounts.")
            stage = "replace_login_state"
            old = self._login.pop(telegram_id, None)
            if old:
                _schedule_close(old.session)
            self._login[telegram_id] = _Login("email", self.repo.clock() + LOGIN_TTL, reauth_id=reauth_id)
            log.info("Playerok connect_begin stage=email_wait user_id=%s: жду email", ctx.user_id)
            log.info("Playerok connect_begin stage=ready user_id=%s reauth=%s accounts=%s limit=%s",
                     ctx.user_id, bool(reauth_id), len(rows), self._conn_limit(ctx))
            intro = "🔄 Playerok отклонил сохранённый доступ к вашему аккаунту. Войдите заново.\n\n" if reauth_id else ""
            return Reply(intro + "🔗 Подключение аккаунта Playerok\n\n"
                         "1) Отправьте email, на который зарегистрирован ваш аккаунт Playerok.\n"
                         "2) Playerok пришлёт на него код — отправьте код мне.\n\n"
                         "• Сообщения с email и кодом я сразу удаляю из чата.\n"
                         "• Пароль не нужен. Код никому больше не сообщайте.\n"
                         "• Если включена двухфакторная защита, понадобится код из приложения-аутентификатора.\n"
                         "• Я сохраню только доступ к аккаунту, в зашифрованном виде; стереть его можно командой /disconnect.\n"
                         "• Отмена: /cancel. Ожидание — 10 минут.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:  # noqa: BLE001
            _log_connect_failure(stage, error)
            return _connect_error_reply(stage, error)

    def not_waiting_hint(self, telegram_id: int, text: str) -> Reply | None:
        """Человек прислал email или код, а бот ввода не ждёт (перезапуск, истёк срок, не было /connect): подсказка вместо тишины."""
        value = (text or "").strip()
        if self.awaiting_input(telegram_id) or not (EMAIL_RE.fullmatch(value) or CODE_RE.fullmatch(value)):
            return None
        return Reply("Сейчас я не жду email или код. Чтобы подключить аккаунт Playerok, отправьте /connect "
                     "(после перезапуска бота или через 10 минут ожидания нужно начать заново).")

    def connect_status(self, telegram_id: int) -> Reply:
        """/connect_status: версия бота и на каком шаге подключения находится пользователь."""
        try:
            ctx = self._ctx(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        state = self._login.get(telegram_id) if self.awaiting_input(telegram_id) else None
        steps = {"email": "жду ваш email", "code": "жду код из письма", "twofactor": "жду код аутентификатора"}
        left = max(0, int((state.expires - self.repo.clock()).total_seconds() // 60)) if state else 0
        now = f"{steps.get(state.step, state.step)} (ещё ~{left} мин)" if state else "ввода не жду"
        current = self._active_conn(ctx)
        return Reply(f"ℹ️ Версия бота: {BOT_VERSION}\nПодключение Playerok: {current.status if current else 'нет'}\nСейчас: {now}")

    def awaiting_input(self, telegram_id: int) -> bool:
        state = self._login.get(telegram_id)
        if state is None:
            return False
        if self.repo.clock() >= state.expires:
            self._login.pop(telegram_id, None)
            _schedule_close(state.session)
            return False
        return True

    async def _end_login(self, telegram_id: int) -> None:
        state = self._login.pop(telegram_id, None)
        if state and state.session is not None:
            await state.session.close()

    async def cancel(self, telegram_id: int) -> Reply:
        self._dialog.pop(int(telegram_id), None)
        await self._end_login(telegram_id)
        return Reply("Отменено.")

    async def connect_input(self, telegram_id: int, text: str) -> Reply:
        """Email/OTP. Весь путь входа находится под единым безопасным обработчиком исключений."""
        stage = "state"
        try:
            if not self.awaiting_input(telegram_id):
                return Reply("Сначала отправьте /connect.", delete_source=True)
            state, text = self._login[telegram_id], (text or "").strip()
            stage = "authorize_user"
            ctx = self._team_operator_ctx(telegram_id)
            self.perms.authorize(telegram_id, Feature.ITEMS_LIST)
            stage = "rate_limit_check"
            since = self.repo.clock() - CONNECT_WINDOW
            if self.repo.count_recent(ctx.user_id, "connect_submit", "fail", since) >= CONNECT_MAX_FAILURES:
                await self._end_login(telegram_id)
                return Reply("🔒 Слишком много неудачных попыток. Повторите позже.", delete_source=True)
            stage = f"step_{state.step}"
            log.info("Playerok connect_input stage=%s user_id=%s", state.step, ctx.user_id)
            if state.step == "email":
                return await self._step_email(ctx, state, telegram_id, text, since)
            if state.step == "twofactor":
                return await self._step_twofactor(ctx, state, telegram_id, text)
            return await self._step_code(ctx, state, telegram_id, text)
        except AccessDenied as error:
            try:
                await self._end_login(telegram_id)
            except Exception as cleanup_error:  # noqa: BLE001
                _log_connect_failure("access_denied_cleanup", cleanup_error)
            return Reply(f"🚫 {error}", delete_source=True)
        except Exception as error:  # noqa: BLE001 — исключение не содержит email/OTP в логах
            _log_connect_failure(stage, error)
            try:
                await self._end_login(telegram_id)
            except Exception as cleanup_error:  # noqa: BLE001
                _log_connect_failure("login_cleanup", cleanup_error)
            return _connect_error_reply(stage, error)

    async def _step_email(self, ctx, state: _Login, telegram_id: int, text: str, since) -> Reply:
        if len(text) > 254 or not EMAIL_RE.fullmatch(text):
            ctx.scope.log("connect_submit", "fail", "bad_email")
            return Reply("❌ Это не похоже на email. Отправьте email или /cancel.", delete_source=True)
        log.info("Playerok connect_input stage=email_accepted user_id=%s: email принят", ctx.user_id)
        if self.repo.count_recent(ctx.user_id, "otp_send", "ok", since) >= OTP_SEND_MAX:
            await self._end_login(telegram_id)
            return Reply("🔒 Слишком много запросов кода. Повторите позже.", delete_source=True)
        session = None
        log.info("Playerok connect_input stage=otp_send user_id=%s", ctx.user_id)
        try:
            session = self.auth.begin()
            sent = await session.send(text)
        except Exception as error:   # noqa: BLE001 — AuthFlowError и любые сбои: текст наружу не отдаём
            if session is not None:
                await session.close()
            await self._end_login(telegram_id)
            ctx.scope.log("otp_send", "fail", f"{type(error).__name__}:{getattr(error, 'code', '')}")
            reason = _otp_reason(error)
            log.warning("Playerok connect_input stage=otp_send_failed exception=%s reason=%s",
                        type(error).__name__, reason)
            return Reply(f"⚠️ Не удалось запросить код у Playerok: {reason}. Проверьте email и повторите /connect позже.",
                         delete_source=True)
        ctx.scope.log("otp_send", "ok")
        log.info("connect user_id=%s: Playerok принял запрос кода (%s), жду код от пользователя", ctx.user_id, sent)
        state.step, state.session, state.expires = "code", session, self.repo.clock() + LOGIN_TTL
        head = ("📧 Код уже отправлялся ранее — используйте последнее письмо." if sent == "already_sent"
                else "📧 Код отправлен на указанную почту.")
        return Reply(head + " Отправьте его сюда (только цифры). Отмена: /cancel", delete_source=True)

    async def _step_code(self, ctx, state: _Login, telegram_id: int, text: str) -> Reply:
        if not CODE_RE.fullmatch(text):
            ctx.scope.log("connect_submit", "fail", "bad_code_format")
            return Reply("❌ Код — это 4–8 цифр. Отправьте код ещё раз или /cancel.", delete_source=True)
        log.info("connect user_id=%s: код получен, проверяю у Playerok", ctx.user_id)
        try:
            token = await state.session.confirm(text)
        except OtpRejected as error:
            ctx.scope.log("connect_submit", "fail", f"otp_rejected:{error.code}")
            return Reply("❌ Неверный или просроченный код. Отправьте код ещё раз или /cancel.", delete_source=True)
        except TwoFactorRequired:
            if getattr(state.session, "supports_two_factor", False):
                state.step, state.expires = "twofactor", self.repo.clock() + LOGIN_TTL
                return Reply("🔐 У аккаунта включена двухфакторная защита. Отправьте код из приложения-аутентификатора "
                             "(только цифры). Отмена: /cancel", delete_source=True)
            await self._end_login(telegram_id)
            return Reply("❌ У аккаунта включена двухфакторная защита — такие аккаунты пока не поддерживаются.",
                         delete_source=True)
        except AuthFlowError:
            await self._end_login(telegram_id)
            ctx.scope.log("connect_submit", "fail", "auth_unavailable")
            return Reply("⚠️ Playerok не ответил. Повторите /connect позже.", delete_source=True)
        return await self._complete_login(ctx, state, telegram_id, token)

    async def _step_twofactor(self, ctx, state: _Login, telegram_id: int, text: str) -> Reply:
        if not CODE_RE.fullmatch(text):
            ctx.scope.log("connect_submit", "fail", "bad_2fa_format")
            return Reply("❌ Код — это 4–8 цифр. Отправьте код ещё раз или /cancel.", delete_source=True)
        try:
            token = await state.session.confirm_two_factor(text)
        except OtpRejected as error:
            ctx.scope.log("connect_submit", "fail", f"2fa_rejected:{error.code}")
            return Reply("❌ Неверный код аутентификатора. Подождите следующий код и отправьте его или /cancel.",
                         delete_source=True)
        except AuthFlowError:
            await self._end_login(telegram_id)
            ctx.scope.log("connect_submit", "fail", "2fa_unavailable")
            return Reply("⚠️ Не удалось подтвердить второй фактор. Повторите /connect позже.", delete_source=True)
        return await self._complete_login(ctx, state, telegram_id, token)

    async def _complete_login(self, ctx, state: _Login, telegram_id: int, token: str) -> Reply:
        await self._end_login(telegram_id)            # сессию входа закрываем сразу
        if state.reauth_id is not None:               # повторный вход: старое (отклонённое) подключение заменяем
            try:
                if self.listeners is not None:
                    await self.listeners.stop_connection(state.reauth_id)
                await self.connections.disconnect(ctx, state.reauth_id)
            except Exception as error:   # noqa: BLE001
                log.error("reauth_disconnect: %s", type(error).__name__)
        return await self._finish_connect(ctx, token)

    async def _finish_connect(self, ctx, token: str) -> Reply:
        connection_id: int | None = None
        try:
            log.info("Playerok connect stage=save_secret user_id=%s", ctx.user_id)
            connection_id = await self.connections.add_connection_async(ctx, token)
            log.info("Playerok connect stage=validate_account user_id=%s connection_id=%s",
                     ctx.user_id, connection_id)
        except ConnectionLimitError:
            return Reply("Достигнут лимит аккаунтов на вашем тарифе. Отключить лишний: /accounts.", delete_source=True)
        except Exception as error:  # noqa: BLE001 — включая SecretStore и SQLite
            _log_connect_failure("save_secret_or_connection_row", error)
            return _connect_error_reply("save_secret", error)

        problem = None
        try:
            await self.connections.connect(ctx, connection_id)
            log.info("Playerok connect stage=validated user_id=%s connection_id=%s",
                     ctx.user_id, connection_id)
        except AccessDenied:
            problem = "🚫 Для подключения требуется действующая подписка. Пробный период для этого профиля Playerok уже использован."
        except ClientAuthError as error:
            log.warning("Playerok connect stage=auth_rejected connection_id=%s exception=%s",
                        connection_id, type(error).__name__)
            problem = "❌ Playerok не принял полученный доступ. Повторите /connect."
        except ConnectionConflictError as error:
            log.warning("Playerok connect stage=account_conflict connection_id=%s exception=%s",
                        connection_id, type(error).__name__)
            problem = "❌ Этот аккаунт Playerok уже подключён другим пользователем."
        except (ClientTransientError, ClientRateLimited) as error:
            log.warning("Playerok connect stage=api_unavailable connection_id=%s exception=%s",
                        connection_id, type(error).__name__)
            problem = "⚠️ Не удалось проверить подключение (Playerok не ответил). Повторите /connect позже."
        except Exception as error:  # noqa: BLE001
            _log_connect_failure("validate_account", error)
            problem = _connect_error_reply("validate_account", error).text

        if problem:
            try:
                ctx.scope.log("connect_submit", "fail", "rejected")
            except Exception as error:  # noqa: BLE001
                _log_connect_failure("audit_failed_connection", error)
            try:
                await self.connections.disconnect(ctx, connection_id)
            except Exception as error:  # noqa: BLE001
                _log_connect_failure("cleanup_failed_connection", error)
            return Reply(problem, delete_source=True)

        try:
            if not ctx.scope.set_active_connection(connection_id):
                raise RuntimeError("set_active_connection returned false")
        except Exception as error:  # noqa: BLE001
            _log_connect_failure("set_active_connection", error)
            try:
                await self.connections.disconnect(ctx, connection_id)
            except Exception as cleanup_error:  # noqa: BLE001
                _log_connect_failure("cleanup_after_activation_failure", cleanup_error)
            return _connect_error_reply("set_active_connection", error)

        try:
            ctx.scope.log("connect_submit", "ok")
        except Exception as error:  # noqa: BLE001 — аудит не должен менять результат успешного входа
            _log_connect_failure("audit_success", error)

        listener_warning = ""
        if self.listeners is not None:
            try:
                await self.listeners.start(ctx, connection_id)
            except Exception as error:  # noqa: BLE001 — клиент уже валиден и сохранён; не откатываем вход из-за listener
                _log_connect_failure("start_listener", error)
                listener_warning = " Слушатель событий не запустился автоматически; бот попробует восстановить его при следующем обращении."

        try:
            extra = " Он выбран активным; переключение: /accounts." if len(ctx.scope.list_connections()) > 1 else ""
        except Exception as error:  # noqa: BLE001 — не отменяем уже сохранённое подключение из-за экрана списка
            _log_connect_failure("list_connections_after_success", error)
            extra = " Переключить аккаунт можно через /accounts."
        log.info("Playerok connect stage=completed user_id=%s connection_id=%s", ctx.user_id, connection_id)
        return Reply("✅ Аккаунт Playerok подключён. Доступ сохранён в зашифрованном виде." + extra + listener_warning,
                     delete_source=True)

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

    def owner_stats(self, telegram_id: int) -> Reply:
        try:
            self._owner(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        c = self.repo.owner_counts()
        fmt = lambda d: ", ".join(f"{k} {v}" for k, v in sorted(d.items())) or "—"
        return Reply(f"📈 Сводка сервиса\nПользователи: {fmt(c['users'])}\nПодписки сейчас: {fmt(c['plans'])}\n"
                     f"Коды: {fmt(c['licenses'])}\nВыдачи: {fmt(c['deliveries'])}")

    def _delivery_settings(self, telegram_id: int):
        owner = self._owner(telegram_id)
        scope = self.repo.scope(owner.id)
        items = scope.get_settings().get("delivery_items")
        return scope, dict(items) if isinstance(items, dict) else {}

    def delivery_add(self, telegram_id: int, item_id: str, plan: str, days: str = "30") -> Reply:
        try:
            scope, items = self._delivery_settings(telegram_id)
            mapping = {"plan": Plan(plan.strip().upper()).value, "days": int(days)}
        except AccessDenied:
            return Reply(DENIED_OWNER)
        except ValueError:
            return Reply("Формат: /delivery_add ID_ТОВАРА ТАРИФ [ДНЕЙ]")
        if not item_id.strip() or not 1 <= mapping["days"] <= 3660:
            return Reply("Формат: /delivery_add ID_ТОВАРА ТАРИФ [ДНЕЙ]")
        items[item_id.strip()] = mapping
        scope.update_settings({"delivery_items": items})
        return Reply(f"✅ Товар {item_id.strip()} → {mapping['plan']} на {mapping['days']} дн.")

    def delivery_del(self, telegram_id: int, item_id: str) -> Reply:
        try:
            scope, items = self._delivery_settings(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        if items.pop(item_id.strip(), None) is None:
            return Reply("Такого товара нет в списке.")
        scope.update_settings({"delivery_items": items})
        return Reply("✅ Товар удалён из автовыдачи.")

    def delivery_list(self, telegram_id: int) -> Reply:
        try:
            scope, items = self._delivery_settings(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        on = scope.get_settings().get("delivery_enabled") is True
        lines = [f"📦 Автовыдача: {'ВКЛЮЧЕНА' if on else 'выключена'}"] + [
            f"• {i} → {m.get('plan')} {m.get('days')} дн." for i, m in items.items()]
        return Reply("\n".join(lines) if items else lines[0] + "\nТоваров нет: /delivery_add")

    def delivery_toggle(self, telegram_id: int, on: bool) -> Reply:
        try:
            scope, items = self._delivery_settings(telegram_id)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        if on and not items:
            return Reply("Сначала добавьте товар: /delivery_add ID_ТОВАРА ТАРИФ [ДНЕЙ]")
        scope.update_settings({"delivery_enabled": bool(on)})
        return Reply("✅ Автовыдача включена. Первую выдачу проверьте на отдельном тестовом товаре." if on
                     else "Автовыдача выключена.")

    async def delivery_manual(self, telegram_id: int, deal_id: str) -> Reply:
        try:
            self._owner(telegram_id)
            ctx = self.perms.authorize_basic(telegram_id)
            if self.delivery is None or not ctx.scope.list_connections():
                return Reply("Автовыдача недоступна: нет подключения Playerok.")
            parts = str(deal_id).strip().split()
            if not parts:
                return Reply("Формат: /deliver ID_СДЕЛКИ [CONFIRM]")
            confirm_unknown = len(parts) == 2 and parts[1].upper() == "CONFIRM"
            if len(parts) > 2 or (len(parts) == 2 and not confirm_unknown):
                return Reply("Для подтверждения повторной отправки используйте: /deliver ID_СДЕЛКИ CONFIRM")
            client = await self.connections.get_client(ctx)
            result = await self.delivery.manual(ctx, client, parts[0], confirm_unknown=confirm_unknown)
        except AccessDenied:
            return Reply(DENIED_OWNER)
        except Exception as error:   # noqa: BLE001
            log.error("deliver: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        names = {"sent": "✅ Код отправлен.", "issued": "✅ Код выдан и отправлен.", "already_sent": "Код по этой сделке уже отправлен.",
                 "not_paid": "Сделка не оплачена или отменена — код не выдан.", "not_subscription_item": "Это не товар-подписка из списка.",
                 "check_failed": "Не удалось проверить сделку — код не выдан.", "no_chat": "Неизвестен чат сделки.",
                 "needs_review": "⚠️ Результат прошлой отправки неизвестен. Сначала проверьте чат покупателя. Если код не получен, повторите: /deliver ID CONFIRM",
                 "chat_mismatch": "Чат сделки изменился. Повторная отправка заблокирована.",
                 "buyer_mismatch": "Покупатель сделки изменился. Повторная отправка заблокирована.",
                 "item_mismatch": "Товар сделки изменился. Повторная отправка заблокирована."}
        return Reply(names.get(result, f"Результат: {result}"))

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

    NOTIFY_KINDS = {"sales": ("notify_sales", "notify_sales_silent", Feature.NEW_SALES, "💰 Новые продажи"),
                    "messages": ("notify_messages", "notify_messages_silent", Feature.NEW_MESSAGES, "✉️ Сообщения"),
                    "competitors": ("notify_competitors", "notify_competitors_silent", Feature.COMPETITOR_PRICES, "📉 Цены конкурентов")}
    NOTIFY_LABELS = {"sound": "🔔 со звуком", "silent": "🤫 без звука", "off": "⚪ выключено"}
    NOTIFY_NEXT = {"sound": "silent", "silent": "off", "off": "sound"}

    @staticmethod
    def _notify_mode(settings: dict, kind: str) -> str:
        on_key, silent_key = BotService.NOTIFY_KINDS[kind][:2]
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
    async def _api(self, telegram_id: int, feature: Feature):
        self._ctx(telegram_id)
        ctx = self.perms.authorize(telegram_id, feature)                 # тариф проверяется на каждый запрос
        active = self._active_conn(ctx)
        if active is None:
            raise ConnectionNotFound("Подключение не настроено.")
        return ctx, active.id, await self.connections.get_client(ctx, active.id)

    async def _api_error(self, telegram_id: int, error: Exception) -> Reply:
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
            cursor, data = None, None
            for n in range(number):
                data = await client.list_my_items(None if status == "ALL" else status, cursor, ITEMS_PAGE)
                if n + 1 < number:
                    nxt = data["end_cursor"]
                    if not data["has_next"] or not nxt or nxt == cursor:
                        return Reply(f"Страниц меньше {number}. Последняя: {n + 1}.",
                                     ((f"◀ Страница {n + 1}", f"items_{status}_{n + 1}"),))
                    cursor = nxt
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
            if progress:
                await progress("✏️ Отправляю изменение в Playerok…")
            updated = await client.edit_item(item_id, changes)
            if progress:
                await progress("✅ Playerok подтвердил изменение — готовлю результат…")
            label = {"name": "Название", "price": "Цена", "description": "Описание"}[field]
            shown = _fmt_money(float(updated.get("price"))) if field == "price" and updated.get("price") is not None else value
            return Reply(f"✅ Карточка обновлена.\nID: {item_id}\n{label}: {shown}\nСтатус: {updated.get('status') or 'неизвестен'}")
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

    async def excel_export(self, telegram_id: int, status: str = "ALL", progress=None) -> Reply:
        """Экспортирует товары выбранного статуса; фильтр Playerok применяется на стороне API."""
        status = str(status or "ALL").strip().upper()
        allowed = {"ALL": None, **{value: value for value in ITEM_STATUSES}}
        if status not in allowed:
            return Reply("Неизвестный статус экспорта. Выберите статус из меню Excel.")
        try:
            _ctx, _cid, client = await self._api(telegram_id, Feature.EXCEL_EXPORT)
            items = await self._fetch_all_items(client, allowed[status], progress=progress)
            if progress:
                await progress(f"🧩 Анализирую названия и цены {len(items)} товаров…")
            # Дубли в экспорте ищутся по названию и цене. Описания не нужны и не запрашиваются.
            if progress:
                await progress(f"🔎 Сравниваю названия и цены · карточек: {len(items)}…")
            duplicate_groups = find_duplicates(items)
            if progress:
                await progress(f"🧾 Формирую Excel-книгу · товаров: {len(items)}…")
            payload = await asyncio.to_thread(
                build_items_workbook, items, status, duplicate_groups, self.repo.clock(),
                integrity_key=derive_excel_key(self.config.license_pepper), user_id=_ctx.user_id, connection_id=_cid)
            if progress:
                await progress("✅ Файл готов — отправляю его в чат…")
            file_status = status.lower()
            filename = "playerok_items.xlsx" if status == "ALL" else f"playerok_items_{file_status}.xlsx"
            return Reply(
                f"📄 Экспорт Playerok · {STATUS_LABELS[status]} ({status}).\n"
                f"В файл попало товаров: {len(items)}.\n"
                "Лист «Дубли» показывает карточки с одинаковыми нормализованными названием и ценой. "
                "Описания и логины не читаются. Совпадение — повод проверить карточки вручную, не доказательство дубля. "
                "Фильтр статуса записан в файл.",
                document=payload, document_name=filename,
            )
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)

    async def excel_select_reconcile(self, telegram_id: int) -> Reply:
        """Явно включает режим сверки, чтобы следующий .xlsx не трактовался как импорт."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.RECONCILE)
            await asyncio.to_thread(ctx.scope.update_settings, {
                "excel_upload_mode": "reconcile", "excel_upload_started_at": self.repo.now_iso(),
            })
            return Reply("🔎 Режим сверки включён. Отправьте Excel-файл, скачанный из меню «Excel → Экспорт».\n"
                         "Сверка сопоставит ID, название, цену и статус. Товары на Playerok не изменяются.\n"
                         "Режим действует 15 минут; отменить можно кнопкой ниже.",
                         (("❌ Отменить режим", "m:excel:upload_cancel:"),))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

    async def excel_select_edit(self, telegram_id: int) -> Reply:
        """Включает безопасный режим подготовки правок по отредактированной выгрузке."""
        try:
            ctx = self.perms.authorize(telegram_id, Feature.EDIT_ITEMS)
            await asyncio.to_thread(ctx.scope.update_settings, {
                "excel_upload_mode": "edit", "excel_upload_started_at": self.repo.now_iso(),
            })
            return Reply("✏️ Режим правки по Excel включён на 15 минут.\n"
                         "Измените на листе «Товары» только название и/или цену, затем отправьте файл сюда. "
                         "Бот покажет предпросмотр; цены будут добавлены в очередь цен, названия — изменены после подтверждения.\n"
                         "Лимит — 10 карточек за одну операцию. Статус и ID менять нельзя.",
                         (("❌ Отменить режим", "m:excel:upload_cancel:"),))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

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
            candidates, checked, truncated = await self.recreate.find_older_than(
                client, limit, protected_ids, age, ctx=ctx, progress=progress
            )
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
            return Reply("♻️ Товаров со статусом EXPIRED нет.")
        names = "\n".join(f"• {(i['name'] or i['id'])[:50]}" for i in expired[:10])
        first = " (первый запуск: только 1 товар, чтобы проверить результат)" if limit == 1 else ""
        return Reply(f"♻️ EXPIRED-товаров: {len(expired)}{'+' if truncated else ''}\n{names}\n\n"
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
        lines = [f"♻️ Найдено EXPIRED: {rep['found']}. Лимит запуска: {rep['limit']}.",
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

    async def auto_confirm_toggle(self, telegram_id: int, enabled: bool) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_CONFIRM)
            await self.auto_confirm.set_enabled(ctx, enabled)
            qualifier = "включено" if enabled else "выключено"
            return Reply(f"✅ Автоподтверждение {qualifier}. Обычные товары с данными входа в карточке Playerok подтверждаются сразу после оплаты. Для KOSell, лицензий сервиса и одноразового склада бот ждёт подтверждённую выдачу; затем переводит PAID → SENT → CONFIRMED.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("auto_confirm_toggle: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def customer_delivery_add(self, telegram_id: int, item_id: str, payload: str) -> Reply:
        """item_id: один ID, несколько через пробел/запятую/перенос или «*» — общий шаблон для всех товаров."""
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.AUTO_DELIVERY)
            if self.customer_delivery is None:
                return Reply("Автовыдача недоступна.")
            ids = [i for i in re.split(r"[\s,;]+", str(item_id).strip()) if i]
            if len(ids) > 1:
                rep = await self.customer_delivery.add_many(ctx, client, " ".join(ids), payload)
                text = f"✅ Шаблон сохранён для товаров: {len(rep['ok'])}."
                if rep["failed"]:
                    text += f"\n⚠️ Не удалось ({len(rep['failed'])}):\n" + "\n".join(f"• {i}: {why}" for i, why in rep["failed"][:10])
                    if not rep["ok"]:
                        text = text.replace("✅", "🚫", 1)
                return Reply(text, delete_source=True)
            await self.customer_delivery.add_item(ctx, client, item_id, payload)
            kind = "общий шаблон для всех товаров" if str(item_id).strip() == "*" else "шаблон товара"
            return Reply(f"✅ Сохранено: {kind}. Текст в зашифрованном хранилище; сообщение с ним бот удаляет из чата.",
                         delete_source=True)
        except (AccessDenied, CustomerDeliveryError) as error:
            return Reply(f"🚫 {error}", delete_source=True)
        except Exception as error:
            log.error("customer_delivery_add: %s", type(error).__name__)
            return Reply(GENERIC_ERROR, delete_source=True)

    async def customer_delivery_add_by_name(self, telegram_id: int, name_part: str, payload: str) -> Reply:
        """Правило «название товара содержит X → выдать текст/ссылку»."""
        try:
            ctx, _cid, client = await self._api(telegram_id, Feature.AUTO_DELIVERY)
            if self.customer_delivery is None:
                return Reply("Автовыдача недоступна.")
            part = await self.customer_delivery.add_by_name(ctx, client, name_part, payload)
            return Reply(f"✅ Правило сохранено: название содержит «{part}». Текст в зашифрованном хранилище.",
                         delete_source=True)
        except (AccessDenied, CustomerDeliveryError) as error:
            return Reply(f"🚫 {error}", delete_source=True)
        except Exception as error:
            log.error("customer_delivery_add_by_name: %s", type(error).__name__)
            return Reply(GENERIC_ERROR, delete_source=True)

    async def customer_delivery_list(self, telegram_id: int, note: str = "") -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
            if self.customer_delivery is None:
                return Reply("Автовыдача недоступна.")
            rows = await self.customer_delivery.list_items(ctx)
            how = ("📦 Автовыдача: после оплаты бот сам отправит покупателю ваш текст (логин/пароль/ключ).\n"
                   "🌐 «Общий шаблон» работает для всех товаров сразу. «Для товаров» — свой текст для одного или многих ID "
                   "(он важнее общего). Текст хранится зашифрованно.\n")
            add = (("🌐 Общий шаблон", "m:auto:dlg:cdall"),
                   ("➕ Для товаров (по ID)", "m:auto:dlg:cdadd"),
                   ("➕ По части названия", "m:auto:dlg:cdname"),
                   ("🔢 Настроить лимит выдач", "m:auto:dlg:cdlimit"))
            if not rows:
                return Reply((note + "\n\n" if note else "") + how + "\nШаблонов пока нет.", add)
            def stock(r) -> str:
                return "без лимита" if r.get("stock_left") is None else f"осталось выдач: {r['stock_left']}"
            menu = list(add)
            for index, r in enumerate(rows[:8], 1):
                item_id = str(r["item_id"])
                short = "общий" if item_id == "*" else (
                    "название: " + item_id[len(NAME_PREFIX):][:10] if item_id.startswith(NAME_PREFIX) else item_id[:14]
                )
                # Используем короткую ссылку на строку: правила по названию могут быть длиннее лимита callback_data Telegram.
                row_ref = f"_row_{index}"
                menu.append((f"{'⏸ Выключить' if r['enabled'] else '▶️ Включить'} {short}", f"m:auto:cd_tg:{row_ref}"))
                menu.append((f"🗑 Удалить {short}", f"m:auto:cd_del:{row_ref}"))
            intro = (note + "\n\n" if note else "") + how
            return Reply(intro + "\nШаблоны:\n" + "\n".join(
                f"• {'🌐 Общий (все товары)' if r['item_id'] == '*' else ('🔎 название: ' + str(r['item_id'])[len(NAME_PREFIX):] if str(r['item_id']).startswith(NAME_PREFIX) else r['item_id'])} — {'🟢 вкл' if r['enabled'] else '⚪ выкл'}, {stock(r)}" for r in rows), tuple(menu))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

    async def customer_delivery_limit(self, telegram_id: int, args: str) -> Reply:
        """/client_delivery_limit ID N|off [ПОРОГ]: сколько раз можно выдать шаблон; при остатке ≤ порога придёт предупреждение."""
        parts = args.split()
        if not 2 <= len(parts) <= 3:
            return Reply("Формат: /client_delivery_limit ID_ТОВАРА N|off [ПОРОГ_ПРЕДУПРЕЖДЕНИЯ]\nПример: /client_delivery_limit abc123 20 5")
        try:
            left = None if parts[1].lower() == "off" else int(parts[1])
            alert = int(parts[2]) if len(parts) == 3 else None
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
            if self.customer_delivery is None:
                return Reply("Автовыдача недоступна.")
            changed = await self.customer_delivery.set_limit(ctx, parts[0], left, alert)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (CustomerDeliveryError, ValueError):
            return Reply("⚠️ Лимит и порог — целые числа (лимит до 100000), либо off.")
        if not changed:
            return Reply("Шаблон не найден. Сначала: /client_delivery_add ID_ТОВАРА ТЕКСТ")
        return Reply("✅ Лимит снят." if left is None else f"✅ Осталось выдач по {parts[0]}: {left}. При 0 выдача останавливается, придёт предупреждение.")

    async def customer_delivery_toggle(self, telegram_id: int, item_id: str, enabled: bool) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
            changed = await self.customer_delivery.toggle_item(ctx, item_id, enabled)
            return Reply("✅ Настройка изменена." if changed else "Шаблон не найден.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

    async def customer_delivery_remove(self, telegram_id: int, item_id: str) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTO_DELIVERY)
            target_id = item_id
            if item_id.startswith("_row_") and item_id[5:].isdigit():
                rows = await self.customer_delivery.list_items(ctx)
                index = int(item_id[5:]) - 1
                if not 0 <= index < len(rows):
                    return Reply("Шаблон не найден. Обновите список и попробуйте снова.")
                target_id = str(rows[index]["item_id"])
            removed = await self.customer_delivery.remove_item(ctx, target_id)
            return Reply("✅ Шаблон удалён." if removed else "Шаблон не найден.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

    async def automation_add(self, telegram_id: int, interval: str, limit: str = "5") -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
            self.perms.authorize(telegram_id, Feature.RELIST_EXPIRED)
            if self.automation is None:
                return Reply("Планировщик автоматизаций недоступен.")
            task = await self.automation.create_relist_task(ctx, int(interval), int(limit))
            return Reply(f"✅ Задача #{task.id} создана: перевыставление EXPIRED каждые {task.settings['interval_minutes']} мин.")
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
                     "• ♻️ Перевыставление просроченных — возвращает в продажу товары со статусом EXPIRED.\n"
                     "• 🔄 Пересоздание — заменяет одобренные карточки, которым осталось не больше заданного срока.\n")
            can_create_relist = self.perms.allows(ctx, Feature.RELIST_EXPIRED)
            menu: list[tuple[str, str]] = []
            if can_create_relist:
                menu.append(("➕ Создать перевыставление EXPIRED", "m:auto:dlg:autotask"))
            if not tasks:
                empty_note = "Задач пока нет. Для создания перевыставления нужен доступ к EXPIRED." if not can_create_relist else "Задач пока нет."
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

    # --- Excel: безопасный импорт, пересоздание, правка и отчёты ---
    EXCEL_UPLOAD_TTL = timedelta(minutes=15)

    @staticmethod
    def _excel_parse_created_at(value: str):
        return datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))

    async def _excel_store_pending(self, ctx: UserContext, token: str, pending: dict) -> None:
        """Подтверждение хранится в SecretStore, а не в памяти/SQLite: строки могут содержать данные товара."""
        secret_json = json.dumps(pending, ensure_ascii=False, separators=(",", ":"))
        secret_ref = await asyncio.to_thread(self.connections.secrets.put, ctx.user_id, secret_json)
        try:
            settings = await asyncio.to_thread(ctx.scope.get_settings)
            existing = settings.get("excel_pending_confirmations", {})
            pending_refs = dict(existing) if isinstance(existing, dict) else {}
            now = self._excel_parse_created_at(self.repo.now_iso())
            for old_token, meta in list(pending_refs.items()):
                try:
                    expires = self._excel_parse_created_at(meta.get("created_at")) + self.EXCEL_UPLOAD_TTL
                    if now > expires:
                        pending_refs.pop(old_token, None)
                        old_ref = meta.get("secret_ref")
                        if old_ref:
                            try:
                                await asyncio.to_thread(self.connections.secrets.delete, old_ref, ctx.user_id)
                            except SecretStoreError:
                                pass
                except (TypeError, ValueError, AttributeError):
                    pending_refs.pop(old_token, None)
            # Не оставляем неограниченное число ожидающих файлов.
            while len(pending_refs) >= 5:
                oldest = min(pending_refs, key=lambda key: str(pending_refs[key].get("created_at", "")))
                old = pending_refs.pop(oldest)
                if old.get("secret_ref"):
                    try:
                        await asyncio.to_thread(self.connections.secrets.delete, old["secret_ref"], ctx.user_id)
                    except SecretStoreError:
                        pass
            pending_refs[token] = {
                "secret_ref": secret_ref, "created_at": self.repo.now_iso(),
                "telegram_id": int(ctx.telegram_id), "connection_id": int(pending["connection_id"]),
                "mode": str(pending["mode"]),
            }
            await asyncio.to_thread(ctx.scope.update_settings, {"excel_pending_confirmations": pending_refs})
        except BaseException:
            try:
                await asyncio.to_thread(self.connections.secrets.delete, secret_ref, ctx.user_id)
            except SecretStoreError:
                pass
            raise

    async def _excel_read_pending(self, ctx: UserContext, token: str) -> tuple[dict, dict] | None:
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        pending_refs = settings.get("excel_pending_confirmations", {})
        meta = pending_refs.get(token) if isinstance(pending_refs, dict) else None
        if not isinstance(meta, dict) or int(meta.get("telegram_id", 0)) != int(ctx.telegram_id):
            return None
        try:
            created = self._excel_parse_created_at(meta.get("created_at"))
            now = self._excel_parse_created_at(self.repo.now_iso())
            if now - created > self.EXCEL_UPLOAD_TTL:
                await self._excel_drop_pending(ctx, token, meta)
                return None
            secret_json = await asyncio.to_thread(self.connections.secrets.get, meta["secret_ref"], ctx.user_id)
            pending = json.loads(secret_json)
            if not isinstance(pending, dict) or pending.get("mode") != meta.get("mode"):
                await self._excel_drop_pending(ctx, token, meta)
                return None
            return pending, meta
        except (SecretStoreError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            await self._excel_drop_pending(ctx, token, meta)
            return None

    async def _excel_drop_pending(self, ctx: UserContext, token: str, meta: dict) -> None:
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        pending_refs = settings.get("excel_pending_confirmations", {})
        pending_refs = dict(pending_refs) if isinstance(pending_refs, dict) else {}
        current = pending_refs.get(token)
        if current and current.get("secret_ref") == meta.get("secret_ref"):
            pending_refs.pop(token, None)
            await asyncio.to_thread(ctx.scope.update_settings, {"excel_pending_confirmations": pending_refs})
        secret_ref = meta.get("secret_ref")
        if secret_ref:
            try:
                await asyncio.to_thread(self.connections.secrets.delete, secret_ref, ctx.user_id)
            except SecretStoreError:
                pass

    async def excel_write_template(self, telegram_id: int, *, recreate: bool = False, single: bool = False) -> Reply:
        feature = Feature.RECREATE_ITEMS if recreate else Feature.EXCEL_IMPORT_LISTING
        mode = "recreate" if recreate else "create"
        try:
            ctx = self.perms.authorize(telegram_id, feature)
            await asyncio.to_thread(ctx.scope.update_settings, {
                "excel_upload_mode": mode, "excel_upload_started_at": self.repo.now_iso(),
            })
            data = await asyncio.to_thread(build_import_template_workbook, recreate=recreate)
            name = "playerok_recreate_template.xlsx" if recreate else "playerok_import_template.xlsx"
            action = "пересоздания" if recreate else ("одного товара" if single else "импорта новых")
            instruction = ("Заполните одну строку на листе «Импорт» и отправьте файл сюда в течение 15 минут. "
                          if single else "Заполните лист «Импорт» и отправьте файл сюда в течение 15 минут. ")
            return Reply(
                f"📄 Шаблон для {action} готов.\n"
                + instruction
                + "Примеры находятся на отдельных листах и не попадут в обработку.\n"
                + "Не знаете ID категории и способа получения? Возьмите подходящую карточку и используйте /excel_import_from ССЫЛКА_ИЛИ_ID — бот заполнит эти ID автоматически.\n"
                + "Поля «Опции (JSON)» и «Данные товара (JSON)» обычно можно оставить как [] если категория их не требует.\n"
                + "После загрузки будет предпросмотр и кнопки подтверждения/отмены.\n"
                + "Импорт создаёт черновики без публикации. Пересоздание — отдельная операция: новая карточка проверяется до удаления старой.",
                menu=(("❌ Отменить режим загрузки", "m:excel:upload_cancel:"),),
                document=data, document_name=("playerok_single_item.xlsx" if single else name),
            )
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("excel_write_template: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def excel_write_template_from_item(self, telegram_id: int, item_id: str) -> Reply:
        """Заполняет безопасную основу шаблона публичной структурой карточки; ITEM_DATA не читается."""
        stage = "parse_reference"
        try:
            item_id = extract_playerok_item_ref(item_id)
        except ExcelInputError as error:
            return Reply(f"{error}\nФормат: /excel_import_from ID_ТОВАРА_ИЛИ_ССЫЛКА_PLAYEROK")
        try:
            stage = "authorize"
            ctx, _connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            stage = "load_item_structure"
            # Для шаблона всегда читаем только публичную структуру — без полного снимка и ITEM_DATA.
            # Это также позволяет использовать GraphQL fallback, если SDK items.get отвечает HTTP 500.
            snapshot = await client.get_item_structure(item_id)
            raw_attributes = snapshot.get("attributes")
            raw_options = (raw_attributes.get("options") if isinstance(raw_attributes, dict) else raw_attributes)
            options = []
            if isinstance(raw_options, list):
                required = {"id", "group", "label", "type", "field", "value"}
                for option in raw_options:
                    if not isinstance(option, dict) or not required.issubset(option):
                        continue
                    if str(option.get("type", "")).upper() not in {"SELECTOR", "SWITCH"}:
                        continue
                    # Сохраняем только контрактные поля опции; не переносим посторонние поля/API-метаданные.
                    options.append({key: option.get(key) for key in ("id", "group", "label", "type", "field", "value", "value_range_limit") if key in option})
            prefill = {"category_id": str(snapshot.get("category_id") or ""),
                       "obtaining_id": str(snapshot.get("obtaining_id") or ""), "options": options}
            if not prefill["category_id"] or not prefill["obtaining_id"]:
                return Reply("Playerok не вернул категорию или способ получения. Используйте обычный шаблон.")
            await asyncio.to_thread(ctx.scope.update_settings, {
                "excel_upload_mode": "create", "excel_upload_started_at": self.repo.now_iso(),
            })
            data = await asyncio.to_thread(build_import_template_workbook, prefill=prefill)
            note = (" Опции скопированы из карточки." if options else
                    " Описание опций не удалось безопасно преобразовать — заполните их вручную.")
            await asyncio.to_thread(ctx.scope.log, "excel_import_from", "ok", "structure_only=1")
            note += ("\n🔎 Перенесена только структура (категория, способ получения, публичные опции). "
                     "Название, описание, фото, цена и данные товара не читаются — заполните их сами.")
            return Reply("📄 Шаблон на основе вашей карточки готов.\n"
                         "✅ ID категории и способ получения уже заполнены.\n"
                         "🧩 JSON-поля: «Опции» — настройки категории, «Данные товара» — обязательные данные продавца. "
                         "Если поле не требуется, оставьте [] (пустой массив).\n" + note +
                         "\nИзмените название и цену; поля товара (в том числе логины/пароли), фото и секретные данные не копируются. "
                         "Файл действует 15 минут.",
                         menu=(("❌ Отменить режим загрузки", "m:excel:upload_cancel:"),),
                         document=data, document_name="playerok_import_from_item.xlsx")
        except ClientItemNotFound:
            return Reply("Товар не найден. Проверьте ID или ссылку Playerok.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except ClientForbidden:
            return Reply("🚫 Playerok не разрешил проверить эту карточку. Проверьте права подключённого аккаунта.")
        except ClientTransientError as error:
            log.error("excel_import_from stage=%s error=%s", stage, str(error)[:160])
            if "status=500" in str(error):
                return Reply("⚠️ Playerok временно вернул ошибку 500 при чтении карточки. Ничего не создано и шаблон не изменён. Попробуйте ту же ссылку ещё раз немного позже.")
            return await self._api_error(telegram_id, error)
        except Exception as error:
            log.error("excel_import_from stage=%s error=%s", stage, type(error).__name__)
            return await self._api_error(telegram_id, error)

    async def excel_upload_cancel(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize_basic(telegram_id)
            await asyncio.to_thread(ctx.scope.update_settings, {
                "excel_upload_mode": None, "excel_upload_started_at": None,
            })
            return Reply("✅ Режим загрузки Excel отменён. Следующие файлы не будут обработаны как Excel-операция.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

    async def excel_process_upload(self, telegram_id: int, payload: bytes, progress=None) -> Reply:
        try:
            self._ctx(telegram_id)
            basic = self.perms.authorize_basic(telegram_id)
            settings = await asyncio.to_thread(basic.scope.get_settings)
            mode = settings.get("excel_upload_mode")
            started_at = settings.get("excel_upload_started_at")
            if mode in ("create", "recreate", "reconcile", "edit", "rules"):
                try:
                    started = self._excel_parse_created_at(started_at)
                    now = self._excel_parse_created_at(self.repo.now_iso())
                    expired = now - started > self.EXCEL_UPLOAD_TTL
                except (TypeError, ValueError):
                    expired = True
                if expired:
                    await asyncio.to_thread(basic.scope.update_settings, {
                        "excel_upload_mode": None, "excel_upload_started_at": None,
                    })
                    return Reply("⌛ Режим загрузки истёк через 15 минут. Снова выберите действие в меню Excel.")
            if mode is None:
                reply = await self.reconcile_upload(telegram_id, payload, progress=progress)
                if reply.text.startswith("⚠️ Не найден лист «Товары»"):
                    return Reply("Не выбран сценарий Excel. Откройте /excel и выберите импорт, пересоздание, правку или сверку.")
                return reply
            if mode == "reconcile":
                reply = await self.reconcile_upload(telegram_id, payload, progress=progress)
                if reply.text.startswith("🔎 Результат сверки"):
                    await asyncio.to_thread(basic.scope.update_settings, {
                        "excel_upload_mode": None, "excel_upload_started_at": None,
                    })
                return reply
            if mode == "edit":
                return await self._excel_prepare_edits(telegram_id, payload)
            if mode == "rules":
                ctx, connection_id, _client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
                from modules.statistics import _timezone_for
                tz, _tz_name = _timezone_for(ctx.scope)
                rules = await asyncio.to_thread(parse_rules_workbook, payload, tz=tz, now=self.repo.clock())
                self.listing_schedule.check_access(ctx, rules)
                token = secrets.token_hex(6)
                pending = {"telegram_id": int(telegram_id), "user_id": ctx.user_id,
                           "connection_id": connection_id, "mode": "rules", "rules": rules,
                           "created_at": self.repo.now_iso()}
                await self._excel_store_pending(ctx, token, pending)
                await asyncio.to_thread(ctx.scope.update_settings, {
                    "excel_upload_mode": None, "excel_upload_started_at": None,
                })
                lines = ["📋 Предпросмотр правил выставления", f"Правил в файле: {len(rules)}."]
                from modules.statistics import _timezone_for
                lines.extend(self.listing_schedule.preview_lines(rules, tz))
                lines.append("\nНичего ещё не создано. Запуск — только после подтверждения.")
                return Reply("\n".join(lines), (("✅ Подтвердить правила", f"m:excel:confirm:{token}"),
                                                     ("❌ Отмена", f"m:excel:cancel:{token}")))

            feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
            ctx, connection_id, client = await self._api(telegram_id, feature)
            parser = parse_recreation_workbook if mode == "recreate" else parse_creation_workbook
            items = await asyncio.to_thread(parser, payload)
            if mode == "recreate":
                for item in items:
                    await client.get_item(item["old_item_id"])
            token = secrets.token_hex(6)
            pending = {"telegram_id": int(telegram_id), "user_id": ctx.user_id,
                       "connection_id": connection_id, "mode": mode, "items": items,
                       "created_at": self.repo.now_iso()}
            await self._excel_store_pending(ctx, token, pending)
            await asyncio.to_thread(ctx.scope.update_settings, {
                "excel_upload_mode": None, "excel_upload_started_at": None,
            })
            lines = [f"Предпросмотр: {'пересоздание' if mode == 'recreate' else 'создание новых'} карточек.",
                     f"Строк к обработке: {len(items)}.", "Подтвердите кнопкой ниже в течение 15 минут."]
            if mode == "recreate":
                lines.append("Старая карточка будет удалена только после успешной проверки новой.")
                lines += [f"• {x['old_item_id']} → {x['name'][:38]} — {x['price']} ₽" for x in items[:12]]
            else:
                lines.append("Будут созданы черновики. Публикации и удаления не будет.")
                lines += [f"• {x['name'][:42]} — {x['price']} ₽ · опций: {len(x['options'])}, полей: {len(x['data_fields'])}" for x in items[:12]]
            if len(items) > 12:
                lines.append(f"…ещё {len(items) - 12} строк")
            confirm_label = "🔁 Пересоздать" if mode == "recreate" else "✅ Создать"
            return Reply("\n".join(lines), ((confirm_label, f"m:excel:confirm:{token}"),
                                                  ("❌ Отмена", f"m:excel:cancel:{token}")))
        except ExcelInputError as error:
            return Reply(f"⚠️ {error}")
        except PermissionError as error:
            return Reply(f"🚫 {error}")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(telegram_id, error)

    async def _excel_prepare_edits(self, telegram_id: int, payload: bytes) -> Reply:
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
            rows = await asyncio.to_thread(parse_items_edit_workbook, payload,
                                           integrity_key=derive_excel_key(self.config.license_pepper),
                                           user_id=ctx.user_id, connection_id=connection_id,
                                           legacy_integrity_keys=(self.config.license_pepper,))
            changes = []
            for index, row in enumerate(rows, start=2):
                if not row.get("name") or len(str(row["name"])) > 200:
                    raise ExcelInputError(f"Строка {index}: название должно содержать 1–200 символов.")
                if row.get("price") is None:
                    raise ExcelInputError(f"Строка {index}: не указана цена.")
                try:
                    price = Decimal(str(row["price"]))
                    if not price.is_finite() or price <= 0 or price > Decimal("1000000000000") or price != price.to_integral_value():
                        raise InvalidOperation
                except (InvalidOperation, ValueError, TypeError):
                    raise ExcelInputError(f"Строка {index}: цена должна быть положительным целым числом.")
                current = await client.get_item(str(row["id"]))
                if row.get("status") and str(row["status"]).upper() != str(current.get("status") or "").upper():
                    raise ExcelInputError(f"Строка {index}: статус товара изменился после экспорта. Скачайте свежую выгрузку.")
                before_price = Decimal(str(current.get("price"))) if current.get("price") is not None else None
                after_price = int(price)
                before_name, after_name = str(current.get("name") or ""), str(row["name"])
                price_changed = before_price is None or before_price != price
                name_changed = before_name != after_name
                if name_changed or price_changed:
                    changes.append({"row": index, "id": str(row["id"]), "before_name": before_name,
                                    "before_price": str(before_price) if before_price is not None else None,
                                    "after_name": after_name, "after_price": after_price,
                                    "change_name": name_changed, "change_price": price_changed})
            if not changes:
                return Reply("✅ Изменений не найдено: названия и цены совпадают с Playerok.")
            token = secrets.token_hex(6)
            pending = {"telegram_id": int(telegram_id), "user_id": ctx.user_id,
                       "connection_id": connection_id, "mode": "edit", "items": changes,
                       "created_at": self.repo.now_iso()}
            await self._excel_store_pending(ctx, token, pending)
            await asyncio.to_thread(ctx.scope.update_settings, {
                "excel_upload_mode": None, "excel_upload_started_at": None,
            })
            lines = [f"✏️ Предпросмотр правок: {len(changes)} карточек.",
                     "Цены попадут в очередь цен; названия изменятся после повторной проверки карточки.",
                     "Статус и ID не меняются. Подтвердите в течение 15 минут."]
            for item in changes:
                parts = [f"ID {item['id']}"]
                if item["change_name"]:
                    parts.append(f"название: {item['before_name'][:24]} → {item['after_name'][:24]}")
                if item["change_price"]:
                    parts.append(f"цена: {item['before_price'] or '—'} → {item['after_price']} ₽")
                lines.append("• " + " · ".join(parts))
            return Reply("\n".join(lines), (("✅ Применить правки", f"m:excel:edit_confirm:{token}"),
                                                  ("❌ Отмена", f"m:excel:edit_cancel:{token}")))
        except ExcelInputError as error:
            return Reply(f"⚠️ {error}")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(telegram_id, error)

    async def excel_write_confirm(self, telegram_id: int, token: str, progress=None) -> Reply:
        if not token:
            return Reply("Подтверждение не найдено или истекло.")
        if token in self._excel_running:
            return Reply("⏳ Эта операция уже выполняется. Дождитесь её результата.")
        self._excel_running.add(token)
        try:
            basic = self.perms.authorize_basic(telegram_id)
            loaded = await self._excel_read_pending(basic, token)
            if not loaded:
                return Reply("⌛ Подтверждение не найдено, уже использовано или истекло. Загрузите файл заново.")
            pending, meta = loaded
            mode = pending.get("mode")
            if mode not in {"create", "recreate", "edit", "rules"}:
                await self._excel_drop_pending(basic, token, meta)
                return Reply("Подтверждение недействительно. Загрузите файл заново.")
            feature = (Feature.RECREATE_ITEMS if mode == "recreate" else
                       Feature.EDIT_ITEMS if mode == "edit" else Feature.EXCEL_IMPORT_LISTING)
            ctx, connection_id, client = await self._api(telegram_id, feature)
            if (ctx.user_id != pending.get("user_id") or connection_id != int(pending.get("connection_id", 0))
                    or connection_id != int(meta.get("connection_id", 0))):
                await self._excel_drop_pending(ctx, token, meta)
                return Reply("Подключение изменилось. Загрузите файл заново.")
            # Атомарно подтверждаем токен в БД: повторный callback/второй процесс не запустит операцию.
            confirm_event_id = f"{connection_id}:{token}"
            claimed_confirmation = await asyncio.to_thread(ctx.scope.claim_event, "excel_action", confirm_event_id)
            if not claimed_confirmation:
                return Reply("⏳ Это подтверждение уже использовано или выполняется в другом процессе.")
            # Токен и зашифрованный payload потребляются до первого изменяющего запроса.
            await self._excel_drop_pending(ctx, token, meta)
            if mode == "rules":
                try:
                    applied = await self.listing_schedule.apply(ctx, connection_id, list(pending.get("rules") or []))
                    await self.listing_schedule.run_due(ctx, client, connection_id)
                    tasks = await self.listing_schedule.status(ctx)
                    active_keys = {str(t.settings.get("rule_key")) for t in tasks
                                   if int(t.settings.get("connection_id", connection_id)) == int(connection_id)
                                   and str(t.settings.get("rule_key")) in {
                                       str(r.get("key")) for r in pending.get("rules", [])}}
                    lines = ["✅ Правила выставления сохранены."]
                    lines.extend(applied[:20])
                    for rule in pending.get("rules", []):
                        if rule.get("enabled") and rule.get("interval_minutes"):
                            lines.append(f"⏱ {rule.get('key')}: каждые {rule['interval_minutes']} мин")
                    lines.append(f"Активных/сохранённых правил: {len(active_keys)}.")
                    lines.append("Первый запуск выполнен сразу, если время старта уже наступило. Остальные будут идти по расписанию.")
                    return Reply("\n".join(lines), (("📋 Мои правила", "m:listing:rules_status:"),))
                except PermissionError as error:
                    return Reply(f"🚫 {error}")
            if mode in {"create", "recreate"}:
                # Защита в глубину: даже подготовленный ранее файл сверяется с каталогом
                # перед первой изменяющей операцией.
                problems = await self._catalog_row_problems(client, list(pending.get("items") or []))
                if problems:
                    return Reply("❌ " + self._catalog_problems_message(problems)
                                 + "\nФайл не отправлен в Playerok; загрузите его заново.")
            if mode == "recreate":
                rep = await self.recreate.run(ctx, client, pending["items"], progress=progress)
                await asyncio.to_thread(ctx.scope.log, "excel_recreate", "ok" if not rep["failed"] else "fail",
                                        f"done={len(rep['done'])};failed={len(rep['failed'])}")
                lines = [f"Пересоздано: {len(rep['done'])} карточек."]
                lines += [f"• {old}: {why}" for old, why in rep["failed"][:10]]
                if rep["stopped"]:
                    lines.append("⛔ " + rep["stopped"])
                lines.append("Старая карточка удалялась только после подтверждения новой APPROVED и сверки.")
                return Reply("\n".join(lines))
            if mode == "edit":
                return await self._excel_apply_edits(ctx, client, pending["items"], progress=progress)
            report_rows: list[dict] = []
            stopped = False
            event_type = "excel_import_row"
            for index, item in enumerate(pending["items"], start=1):
                if progress:
                    await progress(f"📤 Импортирую строку {index} из {len(pending['items'])}…")
                row_no = int(item.get("_excel_row", index + 1))
                name = str(item.get("name") or "")
                payload_item = {key: value for key, value in item.items() if key != "_excel_row"}
                canonical = json.dumps(payload_item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                row_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                claimed = await asyncio.to_thread(ctx.scope.claim_excel_import_row, connection_id,
                                                   row_hash, row_no, name)
                if not claimed:
                    previous = await asyncio.to_thread(ctx.scope.get_excel_import_row, connection_id, row_hash)
                    status = previous.get("status") if previous else "unknown"
                    if status == "created_verified":
                        report_rows.append({"row": row_no, "name": name, "result": "Ранее обработан — пропущен",
                                            "new_id": previous.get("new_item_id") or "", "error": "Повторное создание заблокировано."})
                    else:
                        report_rows.append({"row": row_no, "name": name, "result": "Неопределённый результат",
                                            "new_id": (previous or {}).get("new_item_id") or "",
                                            "error": "Строка уже была зарезервирована. Повторно не отправлена; проверьте карточку в Playerok."})
                        stopped = True
                        break
                    continue
                new_id = ""
                try:
                    created = await client.create_item(payload_item)
                    new_id = str((created or {}).get("id") or "")
                    if not new_id:
                        await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash,
                                                "unknown", error="Playerok не вернул ID")
                        report_rows.append({"row": row_no, "name": name, "result": "Неопределённый результат",
                                            "new_id": "", "error": "Playerok не вернул ID созданной карточки."})
                        stopped = True
                        break
                    # ID сохраняется до чтения, чтобы после рестарта его можно было найти в отчёте.
                    await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash,
                                            "created_unverified", new_item_id=new_id)
                    actual = await client.get_item(new_id)
                    try:
                        price_ok = Decimal(str(actual.get("price"))) == Decimal(str(payload_item["price"]))
                    except (InvalidOperation, TypeError, ValueError):
                        price_ok = False
                    verified = (str(actual.get("status") or "").upper() == "DRAFT" and
                                str(actual.get("name") or "").strip() == name and price_ok and
                                str(actual.get("description") or "") == str(payload_item.get("description") or ""))
                    if not verified:
                        await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash,
                                                "unknown", new_item_id=new_id, error="draft_verification_mismatch")
                        report_rows.append({"row": row_no, "name": name, "result": "Неопределённый результат",
                                            "new_id": new_id, "error": "Карточка создана, но чтение не подтвердило статус DRAFT и значения из файла."})
                        stopped = True
                        break
                    await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash,
                                            "created_verified", new_item_id=new_id)
                    report_rows.append({"row": row_no, "name": name, "result": "Создан и проверен",
                                        "new_id": new_id, "error": ""})
                except ClientNotSent as error:
                    await asyncio.to_thread(ctx.scope.release_event, event_type, f"{connection_id}:{row_hash}")
                    await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash,
                                            "not_sent", error=type(error).__name__)
                    report_rows.append({"row": row_no, "name": name, "result": "Не отправлено",
                                        "new_id": "", "error": "Запрос не был отправлен; эту строку можно безопасно повторить."})
                except Exception as error:  # noqa: BLE001 — неизвестный исход: claim остаётся и защищает от дубля
                    await asyncio.to_thread(ctx.scope.update_excel_import_row, connection_id, row_hash,
                                            "unknown", new_item_id=new_id or None, error=type(error).__name__)
                    report_rows.append({"row": row_no, "name": name, "result": "Неопределённый результат",
                                        "new_id": new_id, "error": "Результат запроса не подтверждён; повторная отправка заблокирована."})
                    stopped = True
                    break
                if index < len(pending["items"]):
                    await asyncio.sleep(self.api_pause)

            if stopped and len(report_rows) < len(pending["items"]):
                reported_rows = {int(row["row"]) for row in report_rows}
                for fallback_index, item in enumerate(pending["items"], start=1):
                    row_no = int(item.get("_excel_row", fallback_index + 1))
                    if row_no not in reported_rows:
                        report_rows.append({"row": row_no, "name": str(item.get("name") or ""),
                                            "result": "Не выполнялось", "new_id": "",
                                            "error": "Пакет остановлен раньше этой строки из-за неопределённого результата предыдущего запроса."})

            await asyncio.to_thread(ctx.scope.log, "excel_import",
                                    "ok" if all(row["result"] in {"Создан и проверен", "Ранее обработан — пропущен"} for row in report_rows) else "fail",
                                    f"rows={len(pending['items'])};reported={len(report_rows)};stopped={int(stopped)}")
            created_count = sum(row["result"] == "Создан и проверен" for row in report_rows)
            previous_count = sum(row["result"] == "Ранее обработан — пропущен" for row in report_rows)
            unknown_count = sum(row["result"] == "Неопределённый результат" for row in report_rows)
            not_sent_count = sum(row["result"] == "Не отправлено" for row in report_rows)
            not_run_count = sum(row["result"] == "Не выполнялось" for row in report_rows)
            text = (f"📄 Импорт завершён: создано и проверено {created_count}; ранее обработано {previous_count}; "
                    f"не отправлено {not_sent_count}; неопределённый результат {unknown_count}; "
                    f"не запускалось {not_run_count}.\n"
                    "Подробный результат по каждой строке — в приложенном Excel-файле.")
            if stopped:
                text += "\n⚠️ Пакет остановлен на строке с неопределённым результатом. Эта строка и последующие не отправлялись повторно."
            if progress:
                await progress("🧾 Формирую файл с результатами импорта…")
            report = await asyncio.to_thread(build_import_report_workbook, report_rows)
            if progress:
                await progress("✅ Отчёт готов — отправляю файл…")
            return Reply(text, document=report, document_name="playerok_import_result.xlsx")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            return await self._api_error(telegram_id, error)
        finally:
            self._excel_running.discard(token)

    async def _excel_apply_edits(self, ctx: UserContext, client, items: list[dict], progress=None) -> Reply:
        changed_names, queued_prices, skipped, failed = [], [], [], []
        for index, row in enumerate(items, start=1):
            if progress:
                await progress(f"✏️ Проверяю правку {index} из {len(items)}…")
            item_id = str(row["id"])
            try:
                fresh = await client.get_item(item_id)
                try:
                    same_price = Decimal(str(fresh.get("price"))) == Decimal(str(row.get("before_price")))
                except (InvalidOperation, ValueError, TypeError):
                    same_price = fresh.get("price") is None and row.get("before_price") is None
                if str(fresh.get("name") or "") != str(row["before_name"]) or not same_price:
                    skipped.append(f"{item_id}: карточка изменилась после предпросмотра")
                    continue
                if row.get("change_price") and str(fresh.get("status") or "").upper() == "APPROVED":
                    try:
                        raises_published_price = Decimal(str(row["after_price"])) > Decimal(str(fresh["price"]))
                    except (InvalidOperation, ValueError, TypeError, KeyError):
                        skipped.append(f"{item_id}: цену опубликованной карточки не удалось безопасно проверить")
                        continue
                    if raises_published_price:
                        skipped.append(f"{item_id}: повышение цены опубликованной карточки выполняется вручную в Playerok; строка не изменена")
                        continue
                if row.get("change_name"):
                    await client.edit_item(item_id, {"name": row["after_name"]})
                    after = await client.get_item(item_id)
                    if str(after.get("name") or "") != str(row["after_name"]):
                        failed.append(f"{item_id}: название не прошло проверку")
                        break
                    changed_names.append(item_id)
                if row.get("change_price"):
                    change_id = await self.pricing.enqueue(ctx, client, item_id, row["after_price"], reason="manual")
                    queued_prices.append((item_id, change_id))
            except Exception as error:  # noqa: BLE001 — после любого сбоя исход правки может быть неопределённым
                failed.append(f"{item_id}: операция не подтверждена ({type(error).__name__}); оставшиеся строки не отправлялись")
                break
            if len(items) > 1:
                await asyncio.sleep(self.api_pause)
        lines = [f"✏️ Правки завершены: названия изменены {len(changed_names)}, цены поставлены в очередь {len(queued_prices)}."]
        if changed_names:
            lines.append("✅ Названия: " + ", ".join(changed_names[:10]))
        if queued_prices:
            lines.append("🕓 Очередь цен: " + ", ".join(f"{item_id} (№{change_id})" for item_id, change_id in queued_prices[:10]))
            lines.append("Цены применит штатный обработчик очереди после проверки актуальной цены карточки.")
        if skipped:
            lines.append("⏭ Пропущено: " + "; ".join(skipped[:10]))
        if failed:
            lines.append("⚠️ Ошибки: " + "; ".join(failed[:10]))
        await asyncio.to_thread(ctx.scope.log, "excel_edit", "fail" if skipped or failed else "ok",
                                f"names={len(changed_names)};prices={len(queued_prices)};skipped={len(skipped)};failed={len(failed)}")
        return Reply("\n".join(lines))

    async def excel_write_cancel(self, telegram_id: int, token: str) -> Reply:
        try:
            ctx = self.perms.authorize_basic(telegram_id)
            if token in self._excel_running:
                return Reply("⏳ Операция уже выполняется — отменить её сейчас нельзя.")
            loaded = await self._excel_read_pending(ctx, token)
            if not loaded:
                return Reply("Предпросмотр не найден или истёк.")
            _pending, meta = loaded
            connection_id = int(meta.get("connection_id", 0))
            action_event_id = f"{connection_id}:{token}"
            claimed = await asyncio.to_thread(ctx.scope.claim_event, "excel_action", action_event_id)
            if not claimed:
                return Reply("⏳ Подтверждение или отмена уже выполняется в другом процессе.")
            await self._excel_drop_pending(ctx, token, meta)
            return Reply("✅ Предпросмотр отменён. На Playerok ничего не менялось.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

    async def excel_sales_export(self, telegram_id: int, kind: str = "month", status: str = "ALL", progress=None) -> Reply:
        """Финансовая выгрузка сделок из пользовательской БД, с расчётом комиссии по настройкам пользователя."""
        if kind not in {"day", "week", "month"}:
            return Reply("Период сделок: day, week или month.")
        status = str(status or "ALL").upper()
        if status not in {"ALL", "PAID", "SENT", "CONFIRMED", "ROLLED_BACK", "FAILED"}:
            return Reply("Статус сделки должен быть ALL, PAID, SENT, CONFIRMED, ROLLED_BACK или FAILED.")
        try:
            ctx = self.perms.authorize(telegram_id, Feature.PROFIT)
            from modules.statistics import _timezone_for
            from sales_stats import period_bounds
            tz, tz_name = _timezone_for(ctx.scope)
            start_local, end_local = period_bounds(kind, self.repo.clock().astimezone(tz))
            start, end = iso(start_local.astimezone(timezone.utc)), iso(end_local.astimezone(timezone.utc))
            if progress:
                await progress("📚 Собираю сделки из истории…")
            rows = await asyncio.to_thread(ctx.scope.list_deal_financial_rows, start, end)
            if status != "ALL":
                rows = [row for row in rows if str(row.get("status") or "").upper() == status]
            if progress:
                await progress(f"🧾 Найдено {len(rows)} сделок · рассчитываю комиссии и себестоимость…")
            settings = await asyncio.to_thread(ctx.scope.get_settings)
            payload = await asyncio.to_thread(build_deals_workbook, rows, settings, start, end, f"{kind} ({tz_name})")
            if progress:
                await progress("✅ Финансовый Excel готов — отправляю файл…")
            return Reply(f"💰 Финансовая выгрузка: {len(rows)} сделок · {kind} · статус {status}.\n"
                         "Лист «Сделки» содержит фильтр по статусу; суммы, себестоимость, комиссия и прибыль собраны на листе «Итоги».",
                         document=payload, document_name=f"playerok_deals_{kind}_{status.lower()}.xlsx")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("excel_sales_export: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    # --- действия с покупателем из уведомлений Playerok ---
    async def buyer_reply_start(self, telegram_id: int, chat_id: str) -> Reply:
        chat_id = str(chat_id or "").strip()
        if not chat_id or len(chat_id) > 128 or any(ch.isspace() for ch in chat_id):
            return Reply("⚠️ Некорректный ID чата. Откройте новое уведомление Playerok.")
        try:
            _ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
            chat = await client.get_chat(chat_id)
            if str(chat.get("id") or "") != chat_id:
                return Reply("⚠️ Чат не найден в подключённом аккаунте Playerok.")
            self._dialog[int(telegram_id)] = _Dialog(
                "buyer_reply", "text", self.repo.clock() + DIALOG_TTL, {"chat_id": chat_id},
            )
            return self._dialog_reply(
                "✉️ Ответ покупателю\nНапишите текст сообщения (до 2000 символов). "
                "Перед отправкой проверьте текст; сообщение уйдёт сразу после отправки."
            )
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)

    async def buyer_send_message(self, telegram_id: int, chat_id: str, text: str) -> Reply:
        chat_id, text = str(chat_id or "").strip(), str(text or "").strip()
        if not text:
            return Reply("⚠️ Сообщение пустое. Напишите текст ответа.")
        if len(text) > 2000:
            return Reply("⚠️ Максимум 2000 символов. Сократите сообщение.")
        try:
            ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_MESSAGES)
            chat = await client.get_chat(chat_id)
            if str(chat.get("id") or "") != chat_id:
                return Reply("⚠️ Чат не найден в подключённом аккаунте. Сообщение не отправлено.")
            await client.send_message(chat_id, text)
            await asyncio.to_thread(ctx.scope.log, "buyer_reply", "ok", f"chat={chat_id}")
            return Reply("✅ Сообщение покупателю отправлено.")
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)

    async def buyer_confirm(self, telegram_id: int, deal_id: str, progress=None) -> Reply:
        deal_id = str(deal_id or "").strip()
        if not deal_id or len(deal_id) > 128 or any(ch.isspace() for ch in deal_id):
            return Reply("⚠️ Некорректный ID сделки. Откройте актуальное уведомление.")
        event_id = deal_id
        try:
            ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_SALES)
            if progress:
                await progress("🔎 Проверяю актуальный статус сделки в Playerok…")
            deal = await client.get_deal(deal_id)
            if deal.get("direction") != "OUT":
                return Reply("⚠️ Это не исходящая сделка вашего аккаунта.")
            if deal.get("status") == "CONFIRMED":
                return Reply("✅ Сделка уже подтверждена.")
            if deal.get("status") != "SENT":
                return Reply(f"⏳ Сделка сейчас в статусе {deal.get('status') or 'неизвестно'}. Подтвердить можно после передачи товара (SENT).")
            claimed = await asyncio.to_thread(ctx.scope.claim_event, "buyer_confirm", event_id)
            if not claimed:
                return Reply("⏳ Подтверждение этой сделки уже выполнялось. Обновите список сделок и проверьте статус.")
            try:
                if progress:
                    await progress("✅ Передаю подтверждение Playerok…")
                result = await client.confirm_deal(deal_id)
                if result.get("status") != "CONFIRMED":
                    raise RuntimeError("Playerok не подтвердил статус сделки")
            except BaseException:
                await asyncio.to_thread(ctx.scope.release_event, "buyer_confirm", event_id)
                raise
            await asyncio.to_thread(ctx.scope.log, "buyer_confirm", "ok", f"deal={deal_id}")
            return Reply("✅ Сделка подтверждена в Playerok.")
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)

    async def buyer_refund_prepare(self, telegram_id: int, deal_id: str) -> Reply:
        deal_id = str(deal_id or "").strip()
        if not deal_id or len(deal_id) > 128 or any(ch.isspace() for ch in deal_id):
            return Reply("⚠️ Некорректный ID сделки. Откройте актуальное уведомление.")
        try:
            _ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_SALES)
            deal = await client.get_deal(deal_id)
            if deal.get("direction") != "OUT":
                return Reply("⚠️ Это не исходящая сделка вашего аккаунта.")
            if deal.get("status") not in {"PAID", "PENDING", "SENT"}:
                return Reply(f"⚠️ Возврат недоступен для текущего статуса сделки: {deal.get('status') or 'неизвестно'}.")
            # Callback содержит только идентификатор; перед фактической записью статус будет проверен ещё раз.
            yes, no = f"b:refund_yes:{deal_id}", f"b:cancel:{deal_id}"
            if max(len(yes.encode("utf-8")), len(no.encode("utf-8"))) > 64:
                return Reply("⚠️ ID сделки слишком длинный для безопасной кнопки. Откройте сделку в Playerok и проверьте её вручную.")
            return Reply(
                f"↩️ Подтвердите возврат\nСделка: {deal_id}\nТекущий статус: {deal.get('status')}\n\n"
                "Playerok переведёт сделку в статус ROLLED_BACK. Это действие нельзя отменить кнопкой бота.",
                (("↩️ Да, оформить возврат", yes), ("❌ Нет, отменить", no)),
            )
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)

    async def buyer_refund(self, telegram_id: int, deal_id: str, progress=None) -> Reply:
        deal_id = str(deal_id or "").strip()
        if not deal_id or len(deal_id) > 128 or any(ch.isspace() for ch in deal_id):
            return Reply("⚠️ Некорректный ID сделки. Откройте актуальное уведомление.")
        try:
            ctx, _connection_id, client = await self._api(telegram_id, Feature.NEW_SALES)
            if progress:
                await progress("🔎 Повторно проверяю возможность возврата в Playerok…")
            deal = await client.get_deal(deal_id)
            if deal.get("direction") != "OUT":
                return Reply("⚠️ Возврат отклонён: сделка не принадлежит исходящим продажам этого аккаунта.")
            if deal.get("status") == "ROLLED_BACK":
                return Reply("↩️ Эта сделка уже возвращена.")
            if deal.get("status") not in {"PAID", "PENDING", "SENT"}:
                return Reply(f"⚠️ Возврат недоступен: статус сделки изменился на {deal.get('status') or 'неизвестно'}.")
            claimed = await asyncio.to_thread(ctx.scope.claim_event, "buyer_refund", deal_id)
            if not claimed:
                return Reply("⏳ Возврат этой сделки уже выполнялся. Проверьте статус в Playerok.")
            try:
                if progress:
                    await progress("↩️ Отправляю запрос возврата в Playerok…")
                result = await client.rollback_deal(deal_id)
                if result.get("status") != "ROLLED_BACK":
                    raise RuntimeError("Playerok не подтвердил возврат")
            except BaseException:
                await asyncio.to_thread(ctx.scope.release_event, "buyer_refund", deal_id)
                raise
            await asyncio.to_thread(ctx.scope.log, "buyer_refund", "ok", f"deal={deal_id}")
            return Reply("✅ Playerok подтвердил возврат сделки (ROLLED_BACK).")
        except Exception as error:  # noqa: BLE001
            return await self._api_error(telegram_id, error)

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
        return Reply(f"📨 Прочитано чатов: {result['marked']} из {before}.{tail}")

    # --- утренний дайджест ---
    async def digest_set(self, telegram_id: int, arg: str = "") -> Reply:
        """/digest [on [HH:MM]|off|now]. Время — локальное из /timezone."""
        try:
            ctx = self.perms.authorize_basic(telegram_id)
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

    # --- мастер выставления: данные карточки целиком зашифрованы в SecretStore ---
    async def _listing_payload(self, ctx: UserContext, draft: dict) -> dict:
        raw = await asyncio.to_thread(self.connections.secrets.get, draft["secret_ref"], ctx.user_id)
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Повреждён черновик товара.")
        return value

    async def _listing_save_payload(self, ctx: UserContext, draft: dict, payload: dict) -> None:
        new_ref = await asyncio.to_thread(
            self.connections.secrets.put, ctx.user_id,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
        try:
            changed = await asyncio.to_thread(
                ctx.scope.listing_draft_update, draft["id"], secret_ref=new_ref,
                expected_status="draft",
            )
            if not changed:
                raise RuntimeError("Черновик уже изменён или закрыт.")
        except BaseException:
            await asyncio.to_thread(self.connections.secrets.delete, new_ref, ctx.user_id)
            raise
        try:
            await asyncio.to_thread(self.connections.secrets.delete, draft["secret_ref"], ctx.user_id)
        except SecretStoreError:
            log.warning("listing_old_secret_cleanup_failed user_id=%s draft_id=%s", ctx.user_id, draft["id"])

    def _listing_preview(self, payload: dict, draft_id: int) -> Reply:
        photos = list(payload.get("photos") or [])
        fields = list(payload.get("data_fields") or [])
        description = " ".join(str(payload.get("description") or "").split())[:320]
        text = (
            "📝 ПРЕДПРОСМОТР ТОВАРА\n━━━━━━━━━━━━━━━━━━\n"
            f"Название: {str(payload.get('name') or '')[:140]}\n"
            f"Цена: {payload.get('price')} ₽\n"
            f"Игра: {payload.get('game_name') or '—'}\n"
            f"Категория: {payload.get('category_name') or payload.get('game_category_id')}\n"
            f"Способ получения: {payload.get('obtaining_name') or payload.get('obtaining_type_id')}\n"
            f"Фото: {len(photos)}\n"
            f"Опции: {len(payload.get('options') or [])}; поля товара: {len(fields)}\n"
            + (f"Закупка: {payload.get('catalog_cost_display') or 'не задана'}\n" if payload.get("catalog_source") else "")
            + (f"Описание: {description}{'…' if len(str(payload.get('description') or '')) > 320 else ''}\n" if description else "")
            + "\nСекретные значения полей не выводятся в чат.\n"
            "Бот не публикует новое объявление автоматически: завершите размещение вручную на Playerok."
        )
        photo = None
        if photos and isinstance(photos[0], str):
            try:
                photo = base64.b64decode(photos[0], validate=True)
            except (ValueError, TypeError):
                photo = None
        menu = (("📝 Создать черновик", "m:listing:confirm:"),
                ("🚀 Выставить сейчас", "m:listing:publish:"),
                ("📷 Добавить фото", "m:listing:photos:"))
        return self._dialog_reply(text, menu) if photo is None else Reply(
            text, menu + _CANCEL, photo=photo,
        )

    def _listing_clone_preview(self, snapshot: dict, draft_id: int) -> Reply:
        """Предпросмотр безопасной копии собственной карточки без вывода полей выдачи в чат."""
        description = " ".join(str(snapshot.get("description") or "").split())[:300]
        text = (
            "📋 ПРЕДПРОСМОТР КОПИИ МОЕЙ КАРТОЧКИ\n━━━━━━━━━━━━━━━━━━\n"
            f"Источник: {snapshot.get('id')}\n"
            f"Название: {str(snapshot.get('name') or '')[:140]}\n"
            f"Цена: {snapshot.get('price')} ₽\n"
            f"Фото: {len(snapshot.get('photo_urls') or [])} · полей товара: {len(snapshot.get('fields') or [])}\n"
            + (f"Описание: {description}{'…' if len(str(snapshot.get('description') or '')) > 300 else ''}\n" if description else "")
            + "\nСекретные значения полей не показываются. Перед публикацией проверьте, что это отдельный уникальный товар: дубликаты объявлений запрещены правилами Playerok."
        )
        urls = snapshot.get("photo_urls") or []
        photo = str(urls[0]) if urls and isinstance(urls[0], str) and urls[0].startswith(("https://", "http://")) else None
        menu = (("📝 Создать черновик", "m:listing:confirm:"),
                ("🚀 Выставить сейчас", "m:listing:publish:"))
        return Reply(text, menu + _CANCEL, photo=photo)

    def _listing_picker_reply(self, state: _Dialog) -> Reply:
        items = list(state.data.get("items") or [])
        if not items:
            return self._dialog_reply("В подключённом аккаунте не найдено товаров для копирования.")
        lines = ["📋 ВЫБЕРИТЕ СВОЮ КАРТОЧКУ", "Нажмите на товар — ID и JSON вводить не нужно.", ""]
        buttons: list[tuple[str, str]] = []
        for index, item in enumerate(items):
            name = str(item.get("name") or "Без названия").strip()
            status = str(item.get("status") or "").upper()
            price = item.get("price")
            lines.append(f"{index + 1}. {name[:48]} · {price} ₽ · {status or '—'}")
            buttons.append((f"{index + 1}. {name[:28]} · {price} ₽", f"m:listing:copy_pick:{index}"))
        if state.data.get("has_next"):
            buttons.append(("➡️ Следующие товары", "m:listing:copy_page:next"))
        buttons.append(("✍️ Ввести ссылку/ID вручную", "m:listing:copy_manual:"))
        return self._dialog_reply("\n".join(lines), tuple(buttons))

    async def listing_copy_start(self, telegram_id: int) -> Reply:
        """Показывает собственные товары кнопками; ручной ввод ID оставлен как запасной путь."""
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            active = await asyncio.to_thread(ctx.scope.listing_draft_latest, ("draft",))
            if active:
                return self._dialog_reply(
                    f"Сначала завершите или продолжите черновик #{active['id']}. Чтобы начать заново, откройте обычный мастер и нажмите «Начать заново».",
                    (("▶️ Продолжить черновик", "m:listing:resume:"),),
                )
            page = await client.list_my_items(None, None, 20)
            items = list(page.get("items") or [])
            self._dialog[int(telegram_id)] = _Dialog(
                "listing_picker", "pick", self.repo.clock() + DIALOG_TTL,
                {"connection_id": int(connection_id), "items": items,
                 "cursor": page.get("end_cursor"), "has_next": bool(page.get("has_next"))},
            )
            return self._listing_picker_reply(self._dialog[int(telegram_id)])
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except ConnectionNotFound as error:
            # Отсутствие подключения — ожидаемое состояние пользователя, не авария сервиса.
            reason = "missing_secret" if "секрет" in str(error).lower() else "not_configured"
            log.info("listing_copy_start: connection_unavailable reason=%s", reason)
            return await self._api_error(telegram_id, error)
        except Exception as error:
            log.error("listing_copy_start: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)

    async def listing_copy_page(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing_picker" or not state.data.get("has_next"):
            return Reply("Список товаров устарел. Откройте копирование заново.")
        try:
            ctx, connection_id, client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state.data.get("connection_id", 0)):
                return Reply("Активное подключение изменилось. Откройте выбор товаров заново.")
            page = await client.list_my_items(None, state.data.get("cursor"), 20)
            state.data["items"] = list(page.get("items") or [])
            state.data["cursor"] = page.get("end_cursor")
            state.data["has_next"] = bool(page.get("has_next"))
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._listing_picker_reply(state)
        except Exception as error:
            return await self._api_error(tid, error)

    async def listing_copy_manual(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing_picker":
            return Reply("Сеанс выбора товара закончился. Откройте копирование заново.")
        try:
            ctx, connection_id, _client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state.data.get("connection_id", 0)):
                return Reply("Активное подключение изменилось. Откройте копирование заново.")
            payload = {"mode": "copy", "step": "copy_reference"}
            ref = await asyncio.to_thread(self.connections.secrets.put, ctx.user_id,
                                          json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            draft_id = await asyncio.to_thread(ctx.scope.listing_draft_create, connection_id, "", ref)
            self._dialog[tid] = _Dialog("listing", "copy_reference", self.repo.clock() + DIALOG_TTL,
                                        {"draft_id": draft_id, "connection_id": connection_id})
            return self._dialog_reply("Пришлите ссылку или ID своей карточки Playerok. Карточка должна принадлежать подключённому аккаунту.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_copy_manual: %s", type(error).__name__)
            return await self._api_error(tid, error)

    async def listing_copy_pick(self, telegram_id: int, index: str) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing_picker" or not self.dialog_active(tid):
            return Reply("Список товаров устарел. Откройте копирование заново.")
        try:
            position = int(index)
            items = list(state.data.get("items") or [])
            if not 0 <= position < len(items):
                return Reply("Кнопка устарела. Выберите товар из обновлённого списка.")
            ctx, connection_id, client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state.data.get("connection_id", 0)):
                return Reply("Активное подключение изменилось. Откройте выбор товаров заново.")
            item_id = str(items[position].get("id") or "")
            if not item_id:
                return Reply("Playerok не вернул ID карточки. Выберите другую.")
            snapshot = await client.get_recreate_snapshot(item_id)  # повторная проверка владения внутри адаптера
            blockers = [str(x) for x in (snapshot.get("blockers") or [])
                        if str(x) not in {"нет даты approvalDate", "у товара нет доступных фотографий"}]
            if blockers:
                return self._dialog_reply(
                    "Эту карточку пока нельзя безопасно копировать: " + "; ".join(blockers[:5]) +
                    ". Выберите другую карточку."
                )
            snapshot["blockers"] = []
            state.step = "action"
            state.data.update({"source_item_id": item_id, "snapshot": snapshot})
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._dialog_reply(
                f"📦 {str(snapshot.get('name') or 'Без названия')[:100]}\n"
                f"Цена: {snapshot.get('price')} ₽ · фото: {len(snapshot.get('photo_urls') or [])}\n\n"
                "Что сделать?\n• Одна копия — обычный черновик.\n• Массово — несколько копий сразу или по интервалу."
                , (("📋 Создать одну копию", "m:listing:copy_one:"),
                   ("📦 Массово / по расписанию", "m:listing:copy_bulk:"))
            )
        except (ValueError, TypeError):
            return Reply("Некорректный выбор. Откройте список товаров заново.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_copy_pick: %s", type(error).__name__)
            return await self._api_error(tid, error)

    async def listing_copy_one(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing_picker" or state.step != "action":
            return Reply("Выбор товара устарел. Откройте копирование заново.")
        try:
            ctx, connection_id, _client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state.data.get("connection_id", 0)):
                return Reply("Активное подключение изменилось. Откройте выбор заново.")
            snapshot = state.data.get("snapshot")
            if not isinstance(snapshot, dict):
                return Reply("Снимок карточки не найден. Выберите товар заново.")
            draft_id = await self._listing_create_copy_draft(ctx, connection_id, snapshot)
            self._dialog[tid] = _Dialog("listing", "copy_preview", self.repo.clock() + DIALOG_TTL,
                                        {"draft_id": draft_id, "connection_id": connection_id})
            return self._listing_clone_preview(snapshot, draft_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_copy_one: %s", type(error).__name__)
            return await self._api_error(tid, error)

    async def _listing_create_copy_draft(self, ctx: UserContext, connection_id: int, snapshot: dict) -> int:
        payload = {"mode": "copy", "step": "copy_preview", "source_item_id": str(snapshot.get("id") or ""),
                   "clone_snapshot": snapshot}
        ref = await asyncio.to_thread(self.connections.secrets.put, ctx.user_id,
                                      json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        return await asyncio.to_thread(ctx.scope.listing_draft_create, connection_id,
                                       str(snapshot.get("id") or ""), ref)

    async def listing_copy_bulk_start(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing_picker" or state.step != "action":
            return Reply("Выбор товара устарел. Откройте копирование заново.")
        self._dialog[tid] = _Dialog("listing_bulk", "count", self.repo.clock() + DIALOG_TTL,
                                    {"connection_id": int(state.data["connection_id"]),
                                     "snapshot": state.data["snapshot"]})
        return self._dialog_reply(
            "📦 МАССОВОЕ КОПИРОВАНИЕ\nСколько копий создавать за один запуск? Введите число от 1 до 50.\n"
            "Каждая копия будет отдельной новой карточкой в черновиках. Автопубликации пока не будет."
        )

    async def listing_bulk_input(self, telegram_id: int, text: str) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing_bulk" or not self.dialog_active(tid):
            return Reply("Диалог массового копирования завершён. Начните его из раздела выставления.")
        value = str(text or "").strip()
        if state.step == "count":
            if not value.isdigit() or not 1 <= int(value) <= 50:
                return self._dialog_reply("Введите целое число от 1 до 50.")
            state.data["count"] = int(value)
            state.step = "interval"
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._dialog_reply(
                f"Количество за запуск: {value}.\nВыберите режим:",
                (("▶️ Один раз", "m:listing:bulk_interval:0"),
                 ("⏱ Каждые 15 минут", "m:listing:bulk_interval:15"),
                 ("⏱ Каждые 30 минут", "m:listing:bulk_interval:30"),
                 ("⏱ Каждый час", "m:listing:bulk_interval:60"),
                 ("⏱ Каждые 3 часа", "m:listing:bulk_interval:180"),
                 ("⏱ Каждые 6 часов", "m:listing:bulk_interval:360"))
            )
        return self._dialog_reply("Используйте кнопки выбора периода ниже.")

    async def listing_bulk_interval(self, telegram_id: int, value: str) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing_bulk" or state.step != "interval" or not self.dialog_active(tid):
            return Reply("Настройка массового копирования устарела. Начните заново.")
        try:
            interval = int(value)
            if interval not in {0, 15, 30, 60, 180, 360}:
                raise ValueError
            if interval:
                self.perms.authorize(tid, Feature.AUTOMATION_REPEAT)
            ctx, connection_id, _client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state.data.get("connection_id", 0)):
                return Reply("Активное подключение изменилось. Начните настройку заново.")
            snapshot = state.data.get("snapshot")
            count = int(state.data.get("count", 0))
            if not isinstance(snapshot, dict) or not 1 <= count <= 50:
                return Reply("Не удалось восстановить выбранный товар или количество. Начните заново.")
            state.data["interval"] = interval or None
            state.step = "confirm"
            interval_text = "один раз" if not interval else f"каждые {interval} мин, до остановки вручную (максимум 1000 запусков)"
            state.expires = self.repo.clock() + DIALOG_TTL
            state.step = "publish"
            return self._dialog_reply(
                f"Количество: {count} копий за запуск.\nПериод: {interval_text}.\n\n"
                "Что делать с каждой созданной карточкой?",
                (("📝 Оставлять черновиком", "m:listing:bulk_publish:0"),
                 ("🚀 Сразу выставлять на Playerok", "m:listing:bulk_publish:1"))
            )
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except (TypeError, ValueError):
            return Reply("Не удалось прочитать настройки. Начните массовое копирование заново.")
        except Exception as error:
            log.error("listing_bulk_interval: %s", type(error).__name__)
            return await self._api_error(tid, error)

    async def listing_bulk_publish(self, telegram_id: int, value: str) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing_bulk" or state.step != "publish" or not self.dialog_active(tid):
            return Reply("Выбор режима публикации устарел. Начните массовое копирование заново.")
        if value not in {"0", "1"}:
            return Reply("Некорректный режим публикации.")
        try:
            ctx, connection_id, _client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state.data.get("connection_id", 0)):
                return Reply("Активное подключение изменилось. Начните настройку заново.")
            publish = value == "1"
            interval = state.data.get("interval")
            if publish:
                self.listing_schedule.check_access(ctx, [{
                    "key": "telegram_bulk", "enabled": True, "publish": True,
                    "interval_minutes": interval,
                }])
            state.data["publish"] = publish
            state.expires = self.repo.clock() + DIALOG_TTL
            # Опция Playerok keepInSale применима только к опубликованной карточке.
            # При режиме черновиков оставляем её выключенной и сразу показываем подтверждение.
            state.step = "keep_sale"
            if publish:
                return self._dialog_reply(
                    "После продажи оставлять эту карточку активной на Playerok?\n"
                    "При включении площадка сможет принимать следующие заказы по этому лоту.",
                    (("✅ Да, оставлять при продаже", "m:listing:bulk_keep_sale:1"),
                     ("Нет, снимать после продажи", "m:listing:bulk_keep_sale:0"))
                )
            return await self.listing_bulk_keep_sale(tid, "0")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except PermissionError as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_bulk_publish: %s", type(error).__name__)
            return await self._api_error(tid, error)

    async def listing_bulk_keep_sale(self, telegram_id: int, value: str) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing_bulk" or state.step != "keep_sale" or not self.dialog_active(tid):
            return Reply("Настройка массового копирования устарела. Начните заново.")
        if value not in {"0", "1"}:
            return Reply("Некорректный выбор опции после продажи.")
        state.data["keep_in_sale"] = value == "1"
        state.step = "confirm"
        snapshot = state.data.get("snapshot") or {}
        count = int(state.data.get("count", 0))
        interval = state.data.get("interval")
        interval_text = "один раз" if not interval else f"каждые {interval} мин, до остановки вручную (максимум 1000 запусков)"
        publish_text = "сразу выставлять на Playerok" if state.data.get("publish") else "создавать черновики"
        keep_text = "включено: лот остаётся доступным после продажи" if state.data["keep_in_sale"] else "выключено"
        state.expires = self.repo.clock() + DIALOG_TTL
        return self._dialog_reply(
            f"🔎 ПРОВЕРЬТЕ НАСТРОЙКИ\nТовар: {str(snapshot.get('name') or '')[:80]}\n"
            f"Копий за запуск: {count}\nПериод: {interval_text}\nДействие: {publish_text}.\n"
            f"Опция «Оставлять при продаже»: {keep_text}.\n"
            "При неопределённом ответе Playerok задача остановится, повторный запрос не отправится.",
            (("✅ Запустить", "m:listing:bulk_confirm:"),)
        )

    async def listing_bulk_confirm(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        if tid in self._listing_bulk_running:
            return Reply("⏳ Массовое выставление уже запускается. Дождитесь результата.")
        self._listing_bulk_running.add(tid)
        try:
            return await self._listing_bulk_confirm_once(tid)
        finally:
            self._listing_bulk_running.discard(tid)

    async def _listing_bulk_confirm_once(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing_bulk" or state.step != "confirm" or not self.dialog_active(tid):
            return Reply("Подтверждение массового копирования устарело или уже обрабатывается. Проверьте «Мои правила».")
        # Состояние меняется до первого I/O: повторный callback не создаст вторую задачу с новым ключом.
        state.step = "processing"
        try:
            ctx, connection_id, client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state.data.get("connection_id", 0)):
                return Reply("Активное подключение изменилось. Задача не создана.")
            snapshot = state.data.get("snapshot")
            count = int(state.data.get("count", 0))
            if not isinstance(snapshot, dict) or not 1 <= count <= 50:
                return Reply("Не удалось восстановить выбранный товар или количество.")
            interval = state.data.get("interval")
            key = "tg_" + secrets.token_hex(8)
            base_name = str(snapshot.get("name") or "Копия")[:115].rstrip()
            rule = {
                "enabled": True, "key": key,
                # Не меняем название карточки служебными номерами запуска/копии.
                # Для различающихся названий пользователь может задать шаблон через Excel.
                "name": base_name,
                "description": str(snapshot.get("description") or ""),
                "game_category_id": str(snapshot.get("category_id") or ""),
                "obtaining_type_id": str(snapshot.get("obtaining_id") or ""),
                "price": int(Decimal(str(snapshot.get("price")))), "options": [], "data_fields": [],
                "variants": None, "quantity": count, "per_run": count, "publish": bool(state.data.get("publish", False)),
                "interval_minutes": interval, "keep_in_sale": bool(state.data.get("keep_in_sale", False)), "start_at": None, "stop_at": None,
                "max_runs": 1000 if interval else None, "source_snapshot": snapshot,
            }
            results = await self.listing_schedule.apply(ctx, connection_id, [rule])
            # Первую партию выполняем сразу; следующие — фоновым расписанием.
            await self.listing_schedule.run_due(ctx, client, connection_id)
            tasks = await self.listing_schedule.status(ctx)
            task = next((t for t in tasks if t.settings.get("rule_key") == key
                         and int(t.settings.get("connection_id", connection_id)) == int(connection_id)), None)
            st = task.settings if task else {}
            created = sum(int(h.get("created", 0)) for h in st.get("history", []) if isinstance(h, dict))
            self._dialog.pop(tid, None)
            interval_text = "одноразовое" if not interval else f"повтор каждые {interval} мин"
            return Reply(
                f"✅ Массовое копирование настроено.\nСоздано карточек в первом запуске: {created}/{count}.\n"
                f"Режим: {interval_text}.\nПубликация: {'включена' if state.data.get('publish') else 'выключена (черновики)'}.\n"
                f"Оставлять при продаже: {'включено' if state.data.get('keep_in_sale') else 'выключено'}.\n"
                f"Метка задачи: {key}\nУправление: раздел «Выставление» → «Мои правила»."
                , (("📋 Мои правила", "m:listing:rules_status:"),)
            )
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except PermissionError as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_bulk_confirm: %s", type(error).__name__)
            return await self._api_error(tid, error)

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

    @staticmethod
    def _catalog_cache_key(kind: str, *parts: str | None) -> str:
        raw = "|".join([kind, *(str(part or "") for part in parts)])
        return kind + ":" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]

    @staticmethod
    def _catalog_cost_key(game_id: str, category_id: str, obtaining_id: str,
                          options: list[dict] | None = None) -> str:
        variant = sorted(
            (str(row.get("field") or ""), str(row.get("id") or ""), str(row.get("value") or ""))
            for row in (options or []) if isinstance(row, dict)
        )
        canonical = json.dumps(variant, ensure_ascii=False, separators=(",", ":"))
        raw = "|".join((str(game_id), str(category_id), str(obtaining_id), canonical))
        return "catalog:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()

    async def _catalog_cached(self, scope, key: str, loader, ttl: int = 900) -> dict:
        cached = await asyncio.to_thread(scope.catalog_cache_get, key, ttl)
        if isinstance(cached, dict):
            return cached
        value = await loader()
        if isinstance(value, dict):
            await asyncio.to_thread(scope.catalog_cache_put, key, value)
        return value

    def listing_catalog_popular(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            rows = ctx.scope.catalog_usage_popular(12)
            if not rows:
                return Reply("🔥 Популярное пока пусто. Создайте несколько карточек через каталог Playerok — часто используемые позиции появятся здесь.",
                             (("📚 Открыть каталог", "m:listing:catalog:"),))
            self._catalog_state[int(telegram_id)] = {
                "connection_id": ctx.connection_id, "popular_rows": rows,
            }
            lines = ["🔥 ПОПУЛЯРНЫЕ ПОЗИЦИИ", "━━━━━━━━━━━━━━━━━━",
                     "Список формируется по реально созданным вами карточкам в этом подключении."]
            menu = []
            for index, row in enumerate(rows):
                try:
                    option_rows = json.loads(row.get("options_json") or "[]")
                except (TypeError, json.JSONDecodeError):
                    option_rows = []
                option_label = " · ".join(
                    f"{option.get('label') or option.get('field')}: {option.get('value')}"
                    for option in option_rows if isinstance(option, dict) and option.get("value")
                )
                name = f"{row['game_name']} · {row['category_name']} · {row['obtaining_name']}"
                if option_label:
                    name += " · " + option_label
                lines.append(f"\n{index + 1}. {name[:150]} · использовано {row['selected_count']} раз")
                menu.append((f"{index + 1}. {name[:42]}", f"m:listing:catalog_popular_pick:{index}"))
            menu.extend((("🔎 Поиск в каталоге", "m:listing:catalog_search:"),
                         ("‹ К каталогу", "m:listing:catalog:")))
            return Reply("\n".join(lines), tuple(menu))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

    async def listing_catalog_popular_pick(self, telegram_id: int, index_value: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id)) or {}
        rows = state.get("popular_rows") or []
        try:
            index = int(index_value)
            row = rows[index]
        except (ValueError, IndexError, TypeError):
            return Reply("Эта позиция устарела. Откройте популярное заново.")
        try:
            _ctx, connection_id, _client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state.get("connection_id") or 0):
                return Reply("Активное подключение изменилось. Откройте популярное заново.")
            try:
                popular_options = json.loads(row.get("options_json") or "[]")
            except (TypeError, json.JSONDecodeError):
                popular_options = []
            if not isinstance(popular_options, list):
                popular_options = []
            self._catalog_state[int(telegram_id)] = {
                "connection_id": connection_id, "query": "Популярное",
                "pages": [{"games": [{"id": str(row["game_id"]), "name": str(row["game_name"]), "type": "GAME"}],
                           "has_next": False, "total": 1}],
                "page_index": 0, "offset": 0,
                "game": {"id": str(row["game_id"]), "name": str(row["game_name"])},
                "categories": [{"id": str(row["category_id"]), "name": str(row["category_name"]), "parent_id": None}],
                "category_path": [], "popular_selected_options": popular_options,
            }
            return await self.listing_catalog_category(telegram_id, str(row["category_id"]))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_popular_pick: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)

    async def listing_catalog_start(self, telegram_id: int, query: str | None = None) -> Reply:
        """Открывает каталог Playerok; API отдаёт только одну страницу, следующие загружаются по кнопке."""
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            normalized = str(query or "").strip()[:100]
            if normalized and len(normalized) < 2:
                return Reply("Для поиска введите хотя бы 2 символа.")
            cache_key = self._catalog_cache_key("games", normalized.casefold(), None)
            page = await self._catalog_cached(
                ctx.scope, cache_key,
                lambda: client.search_catalog_games(normalized or None, None, 24), 600,
            )
            self._catalog_state[int(telegram_id)] = {
                "connection_id": connection_id, "query": normalized,
                "pages": [page], "page_index": 0, "offset": 0,
                "game": None, "categories": [], "category_path": [],
            }
            return self._listing_catalog_render_games(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_start: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)

    def listing_catalog_search_start(self, telegram_id: int) -> Reply:
        try:
            self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        self._dialog[int(telegram_id)] = _Dialog(
            "catalog_search", "query", self.repo.clock() + DIALOG_TTL, {},
        )
        return self._dialog_reply("🔎 Поиск по каталогу Playerok\nВведите название игры или приложения (от 2 до 100 символов).")

    def _listing_catalog_render_games(self, telegram_id: int) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return Reply("Каталог закрыт. Откройте его заново.")
        page = state["pages"][state["page_index"]]
        games = page.get("games") or []
        offset = int(state.get("offset", 0))
        visible = games[offset:offset + 8]
        query = state.get("query") or "весь каталог"
        total = page.get("total")
        count_label = f"Всего совпадений по данным Playerok: {total}" if isinstance(total, int) else f"В этой странице API: {len(games)}"
        lines = ["📚 КАТАЛОГ PLAYEROK", "━━━━━━━━━━━━━━━━━━",
                 f"Поиск: {query}", count_label,
                 f"Страница {state['page_index'] + 1} · показано {len(visible)}"]
        menu = [("🔎 Поиск", "m:listing:catalog_search:"),
                ("🔥 Популярное у меня", "m:listing:catalog_popular:")]
        for game in visible:
            kind = "📱" if str(game.get("type")) in {"APPLICATION", "1"} else "🎮"
            name = str(game.get("name") or "Без названия")[:48]
            lines.append(f"\n{kind} {name}")
            menu.append((f"{kind} {name}", f"m:listing:catalog_game:{game['id']}"))
        nav = []
        if offset > 0 or state["page_index"] > 0:
            nav.append(("‹ Назад", "m:listing:catalog_page:prev"))
        if offset + 8 < len(games) or bool(page.get("has_next")):
            nav.append(("Далее ›", "m:listing:catalog_page:next"))
        menu.extend(nav)
        menu.append(("‹ К выставлению", "m:listing:wizard:"))
        return Reply("\n".join(lines), tuple(menu))

    async def listing_catalog_page(self, telegram_id: int, direction: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return await self.listing_catalog_start(telegram_id)
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state["connection_id"]):
                return Reply("Активное подключение изменилось. Откройте каталог заново.")
            if direction == "prev":
                if int(state["offset"]) > 0:
                    state["offset"] = max(0, int(state["offset"]) - 8)
                elif int(state["page_index"]) > 0:
                    state["page_index"] -= 1
                    prev_page = state["pages"][state["page_index"]]
                    state["offset"] = max(0, ((len(prev_page.get("games") or []) - 1) // 8) * 8)
                return self._listing_catalog_render_games(telegram_id)
            page = state["pages"][state["page_index"]]
            if int(state["offset"]) + 8 < len(page.get("games") or []):
                state["offset"] = int(state["offset"]) + 8
                return self._listing_catalog_render_games(telegram_id)
            if not page.get("has_next") or not page.get("end_cursor"):
                return self._listing_catalog_render_games(telegram_id)
            query, cursor = state.get("query") or "", str(page["end_cursor"])
            cache_key = self._catalog_cache_key("games", query.casefold(), cursor)
            next_page = await self._catalog_cached(
                ctx.scope, cache_key,
                lambda: client.search_catalog_games(query or None, cursor, 24), 600,
            )
            state["pages"].append(next_page)
            state["page_index"] += 1
            state["offset"] = 0
            return self._listing_catalog_render_games(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_page: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)

    async def listing_catalog_game(self, telegram_id: int, game_id: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return Reply("Каталог закрыт. Откройте его заново.")
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state["connection_id"]):
                return Reply("Активное подключение изменилось. Откройте каталог заново.")
            key = self._catalog_cache_key("game", str(game_id))
            game = await self._catalog_cached(ctx.scope, key, lambda: client.get_catalog_game(str(game_id)), 86400)
            categories = list(game.get("categories") or [])
            if not categories:
                return Reply("У этой игры Playerok пока не вернул категории. Выберите другую игру.",
                             (("‹ К каталогу", "m:listing:catalog_page:prev"),))
            state.update({"game": game, "categories": categories, "category_path": []})
            return self._listing_catalog_render_categories(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_game: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)

    def _listing_catalog_render_categories(self, telegram_id: int) -> Reply:
        state = self._catalog_state.get(int(telegram_id)) or {}
        game = state.get("game") or {}
        categories = state.get("categories") or []
        path = list(state.get("category_path") or [])
        parent_id = path[-1] if path else None
        ids = {str(row.get("id")) for row in categories}
        rows = [row for row in categories if (str(row.get("parent_id")) if row.get("parent_id") else None) == parent_id]
        if not path:
            rows = [row for row in categories if not row.get("parent_id") or str(row.get("parent_id")) not in ids]
        menu = []
        lines = [f"🎮 {str(game.get('name') or 'Игра')[:150]}", "Выберите категорию Playerok:"]
        for row in rows[:30]:
            title = str(row.get("name") or "Категория")[:48]
            children = any(str(other.get("parent_id") or "") == str(row.get("id")) for other in categories)
            mark = "📁" if children else "🗂"
            lines.append(f"\n{mark} {title}")
            menu.append((f"{mark} {title}", f"m:listing:catalog_category:{row['id']}"))
        if path:
            menu.append(("‹ Назад к категориям", "m:listing:catalog_cat_back:"))
        else:
            menu.append(("‹ К каталогу", "m:listing:catalog_page:prev"))
        return Reply("\n".join(lines), tuple(menu))

    def listing_catalog_category_back(self, telegram_id: int) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return Reply("Каталог закрыт. Откройте его заново.")
        path = list(state.get("category_path") or [])
        if path:
            path.pop()
        state["category_path"] = path
        return self._listing_catalog_render_categories(telegram_id)

    async def listing_catalog_category(self, telegram_id: int, category_id: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return Reply("Каталог закрыт. Откройте его заново.")
        categories = state.get("categories") or []
        selected = next((row for row in categories if str(row.get("id")) == str(category_id)), None)
        if selected is None:
            return Reply("Категория устарела. Откройте каталог заново.")
        children = [row for row in categories if str(row.get("parent_id") or "") == str(category_id)]
        if children:
            state.setdefault("category_path", []).append(str(category_id))
            return self._listing_catalog_render_categories(telegram_id)
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state["connection_id"]):
                return Reply("Активное подключение изменилось. Откройте каталог заново.")
            key = self._catalog_cache_key("category", str(category_id))
            category = await self._catalog_cached(ctx.scope, key,
                lambda: client.get_catalog_category(str(category_id)), 86400)
            obt_key = self._catalog_cache_key("obtaining", str(category_id))
            obt_page = await asyncio.to_thread(ctx.scope.catalog_cache_get, obt_key, 86400)
            if not isinstance(obt_page, dict):
                obt_page = {"items": await client.get_catalog_obtaining_types(str(category_id))}
                await asyncio.to_thread(ctx.scope.catalog_cache_put, obt_key, obt_page)
            obtaining = list(obt_page.get("items") or [])
            if not obtaining:
                return Reply("Для этой категории Playerok не вернул способы получения.",
                             (("‹ К категориям", "m:listing:catalog_cat_back:"),))
            # Список опций содержит допустимые значения; по одному варианту каждой группы выбираем автоматически.
            grouped: dict[str, list[dict]] = {}
            for option in category.get("options") or []:
                key_name = str(option.get("field") or option.get("group") or option.get("id") or "option")
                grouped.setdefault(key_name, []).append(option)
            option_groups = list(grouped.values())
            available_option_ids = {str(option.get("id")) for option in category.get("options") or []}
            selected_options = [
                option for option in (state.get("popular_selected_options") or [])
                if str(option.get("id") or "") in available_option_ids
            ]
            selected_fields = {str(option.get("field") or "") for option in selected_options}
            ambiguous = []
            for group in option_groups:
                group_field = str(group[0].get("field") or group[0].get("group") or "")
                if group_field and group_field in selected_fields:
                    continue
                if len(group) == 1:
                    selected_options.append(group[0])
                else:
                    ambiguous.append(group)
            state.update({"category": category, "selected_category": selected,
                          "obtaining": obtaining, "option_groups": ambiguous,
                          "option_group_index": 0, "selected_options": selected_options})
            if ambiguous:
                return self._listing_catalog_option_prompt(telegram_id)
            return self._listing_catalog_render_obtaining(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_category: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)

    def _listing_catalog_option_prompt(self, telegram_id: int) -> Reply:
        state = self._catalog_state.get(int(telegram_id)) or {}
        groups = state.get("option_groups") or []
        index = int(state.get("option_group_index", 0))
        if index >= len(groups):
            return self._listing_catalog_render_obtaining(telegram_id)
        group = groups[index]
        title = str(group[0].get("group") or group[0].get("label") or "Параметр")[:80]
        menu = []
        for option_index, option in enumerate(group[:12]):
            label = str(option.get("value") or option.get("label") or f"Вариант {option_index + 1}")[:48]
            menu.append((label, f"m:listing:catalog_option:{option_index}"))
        menu.append(("‹ К категориям", "m:listing:catalog_cat_back:"))
        return Reply(f"⚙️ Выберите параметр {index + 1}/{len(groups)}\n{title}", tuple(menu))

    def listing_catalog_option(self, telegram_id: int, option_index: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id)) or {}
        groups = state.get("option_groups") or []
        group_index = int(state.get("option_group_index", 0))
        if group_index >= len(groups):
            return Reply("Выбор параметров завершён или устарел.")
        try:
            index = int(option_index)
            option = groups[group_index][index]
        except (ValueError, IndexError, TypeError):
            return Reply("Вариант устарел. Откройте категорию заново.")
        state.setdefault("selected_options", []).append(option)
        state["option_group_index"] = group_index + 1
        return self._listing_catalog_option_prompt(telegram_id)

    def _listing_catalog_render_obtaining(self, telegram_id: int) -> Reply:
        state = self._catalog_state.get(int(telegram_id)) or {}
        category = state.get("selected_category") or {}
        obtaining = state.get("obtaining") or []
        menu = []
        lines = [f"🗂 {category.get('name') or 'Категория'}", "Выберите способ получения:"]
        for row in obtaining[:24]:
            name = str(row.get("name") or "Способ получения")[:48]
            lines.append(f"\n• {name}")
            menu.append((name, f"m:listing:catalog_obtaining:{row['id']}"))
        menu.append(("‹ К категориям", "m:listing:catalog_cat_back:"))
        return Reply("\n".join(lines), tuple(menu))

    async def listing_catalog_obtaining(self, telegram_id: int, obtaining_id: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return Reply("Каталог закрыт. Откройте его заново.")
        selected = next((row for row in state.get("obtaining") or [] if str(row.get("id")) == str(obtaining_id)), None)
        if selected is None:
            return Reply("Способ получения устарел. Выберите категорию заново.")
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state["connection_id"]):
                return Reply("Активное подключение изменилось. Откройте каталог заново.")
            category = state.get("category") or {}
            category_row = state.get("selected_category") or {}
            cache_key = self._catalog_cache_key("fields", str(category.get("id") or category_row.get("id")), str(obtaining_id))
            cached = await asyncio.to_thread(ctx.scope.catalog_cache_get, cache_key, 86400)
            if isinstance(cached, dict):
                fields = list(cached.get("fields") or [])
            else:
                fields = await client.get_catalog_data_fields(str(category.get("id") or category_row.get("id")), str(obtaining_id))
                await asyncio.to_thread(ctx.scope.catalog_cache_put, cache_key, {"fields": fields})
            active = await asyncio.to_thread(ctx.scope.listing_draft_latest, ("draft",))
            if active:
                return Reply(f"Сначала завершите или отмените черновик #{active['id']}. Каталог не изменил его.",
                             (("▶️ Продолжить", "m:listing:resume:"), ("❌ Отменить черновик", "m:listing:cancel:")))
            game = state.get("game") or {}
            game_id = str(game.get("id") or "")
            game_category_id = str(category.get("id") or category_row.get("id") or "")
            chosen_options = list(state.get("selected_options") or [])
            catalog_cost_key = self._catalog_cost_key(game_id, game_category_id, str(obtaining_id), chosen_options)
            saved_cost = await asyncio.to_thread(ctx.scope.catalog_item_cost, catalog_cost_key)
            payload = {
                "step": "name", "photos": [], "options": chosen_options,
                "data_fields": [], "catalog_source": True, "catalog_cost_key": catalog_cost_key,
                "catalog_existing_cost": saved_cost,
                "game_id": game_id, "game_name": str(game.get("name") or "")[:160],
                "category_name": str(category_row.get("name") or category.get("name") or "")[:160],
                "game_category_id": game_category_id,
                "obtaining_type_id": str(obtaining_id), "obtaining_name": str(selected.get("name") or "")[:160],
                "catalog_fields": fields[:30],
            }
            if saved_cost:
                payload.update({
                    "catalog_cost_rub": float(saved_cost["cost_price_rub"]),
                    "catalog_cost_amount": float(saved_cost["source_amount"]),
                    "catalog_cost_currency": str(saved_cost["source_currency"]),
                    "catalog_cost_rate": float(saved_cost["fx_rate"]) if saved_cost.get("fx_rate") is not None else None,
                })
                payload["catalog_cost_display"] = (
                    f"{saved_cost['source_amount']} {saved_cost['source_currency']}"
                    + (f" × {saved_cost['fx_rate']} = {saved_cost['cost_price_rub']} RUB"
                       if saved_cost["source_currency"] == "USDT" else "")
                )
            payload["name"] = " · ".join(part for part in (payload["game_name"], payload["category_name"], payload["obtaining_name"]) if part)[:140]
            secret_ref = await asyncio.to_thread(self.connections.secrets.put, ctx.user_id,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            draft_id = await asyncio.to_thread(ctx.scope.listing_draft_create, connection_id, "", secret_ref)
            self._dialog[int(telegram_id)] = _Dialog(
                "listing", "name", self.repo.clock() + DIALOG_TTL,
                {"draft_id": draft_id, "connection_id": connection_id},
            )
            self._catalog_state.pop(int(telegram_id), None)
            fields_note = (
                (f"\nПолей для заполнения продавцом: {len(fields)}." if fields else
                 "\nДополнительные данные продавца не требуются.")
                + "\nПоля типа OBTAINING_DATA покупатель заполняет на Playerok при оформлении."
            )
            return self._dialog_reply(
                f"✅ Товар выбран: {payload['name']}\nТип: {payload['obtaining_name']}{fields_note}\n\n"
                "Пришлите название (или `-`, чтобы оставить предложенное)."
            )
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_obtaining: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)

    async def listing_start(self, telegram_id: int, *, new: bool = False) -> Reply:
        try:
            ctx, connection_id, _client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            active = await asyncio.to_thread(ctx.scope.listing_draft_latest, ("draft",))
            if active and not new:
                return self._dialog_reply(
                    f"У вас уже есть сохранённый черновик #{active['id']}. Продолжить его или начать заново?",
                    (("▶️ Продолжить", "m:listing:resume:"), ("➕ Начать заново", "m:listing:new:")),
                )
            if active and new:
                # Нажатие «Начать заново» явно подтверждает отказ от текущего черновика.
                if await asyncio.to_thread(ctx.scope.listing_draft_cancel, active["id"]):
                    try:
                        await asyncio.to_thread(self.connections.secrets.delete, active["secret_ref"], ctx.user_id)
                    except SecretStoreError:
                        log.warning("listing_abandoned_secret_cleanup_failed user_id=%s draft_id=%s", ctx.user_id, active["id"])
            payload = {"step": "reference", "photos": [], "options": [], "data_fields": []}
            ref = await asyncio.to_thread(
                self.connections.secrets.put, ctx.user_id,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            )
            draft_id = await asyncio.to_thread(ctx.scope.listing_draft_create, connection_id, "", ref)
            self._dialog[int(telegram_id)] = _Dialog(
                "listing", "reference", self.repo.clock() + DIALOG_TTL,
                {"draft_id": draft_id, "connection_id": connection_id},
            )
            return self._dialog_reply(
                "📝 СОЗДАНИЕ ТОВАРА · ШАГ 1/6\n"
                "Пришлите ссылку или ID своей существующей карточки-образца либо карточки с нужной категорией.\n"
                "Бот возьмёт только структуру категории и способ получения; логины, пароли и данные продавца не копируются."
            )
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_start: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)

    async def listing_resume(self, telegram_id: int) -> Reply:
        try:
            ctx, connection_id, _client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            draft = await asyncio.to_thread(ctx.scope.listing_draft_latest, ("draft",))
            if not draft:
                return Reply("Сохранённых незавершённых черновиков нет. Нажмите «Создать одиночный товар».")
            if int(draft["connection_id"]) != int(connection_id):
                return Reply("Черновик сохранён для другого подключения Playerok. Переключите прежнее подключение или начните новый черновик.")
            payload = await self._listing_payload(ctx, draft)
            self._dialog[int(telegram_id)] = _Dialog(
                "listing", str(payload.get("step") or "reference"), self.repo.clock() + DIALOG_TTL,
                {"draft_id": int(draft["id"]), "connection_id": connection_id},
            )
            step = payload.get("step")
            prompts = {
                "reference": "Пришлите ссылку или ID карточки-образца.",
                "copy_reference": "Пришлите ссылку или ID своей карточки для копирования.",
                "name": "Пришлите название товара (до 140 символов). «-» — использовать название карточки-образца.",
                "price": "Пришлите целую цену в рублях (больше нуля). «-» — оставить цену карточки-образца, если она доступна.",
                "description": "Пришлите описание. «-» — оставить описание образца, пустое значение — без описания.",
                "data_fields": "Пришлите JSON-массив полей товара ITEM_DATA. Если поля не требуются — отправьте []. Значения шифруются при сохранении.",
                "catalog_cost": "Укажите себестоимость: 100 RUB или 1 USDT x 90 (курс RUB за USDT). «-» — без себестоимости.",
                "photos": "Пришлите фотографии товара (до 10) или нажмите «Фото готовы». Черновик сохраняется после каждого шага.",
                "preview": "Черновик готов к проверке.",
            }
            if step == "catalog_cost" and payload.get("catalog_existing_cost"):
                saved_display = payload.get("catalog_cost_display") or "сохранена"
                return self._dialog_reply(
                    f"↩️ Продолжаем черновик #{draft['id']}\nДля этой позиции закупка уже задана: {saved_display}.\n"
                    "Отправьте «-», чтобы оставить её, или введите новую: `100 RUB` / `1 USDT x 90`."
                )
            if step == "preview":
                return self._listing_preview(payload, int(draft["id"]))
            if step == "copy_preview" and isinstance(payload.get("clone_snapshot"), dict):
                return self._listing_clone_preview(payload["clone_snapshot"], int(draft["id"]))
            if step == "catalog_field":
                index = int(payload.get("catalog_field_index", 0))
                fields = payload.get("catalog_fields") or []
                if 0 <= index < len(fields):
                    field = fields[index]
                    return self._dialog_reply(
                        f"↩️ Продолжаем черновик #{draft['id']}\nПоле {index + 1}/{len(fields)}: {field.get('label')}\n"
                        f"Тип: {field.get('input_type') or 'INPUT'} · {'обязательное' if field.get('required') else 'необязательное'}. "
                        + ("Значение будет храниться зашифрованно. " if field.get('hidden') else "")
                        + ("Отправьте значение или '-' для пропуска." if not field.get('required') else "Отправьте значение."))
            return self._dialog_reply(f"↩️ Продолжаем черновик #{draft['id']}\n{prompts.get(step, prompts['reference'])}")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_resume: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    def listing_active(self, telegram_id: int) -> bool:
        state = self._dialog.get(int(telegram_id))
        return bool(state and state.kind == "listing" and self.dialog_active(telegram_id))

    async def listing_input(self, telegram_id: int, text: str) -> Reply:
        tid, value = int(telegram_id), str(text or "").strip()
        state = self._dialog.get(tid)
        if not state or state.kind != "listing" or not self.dialog_active(tid):
            return Reply("Сеанс создания карточки завершён. Откройте «Выставление товаров» и продолжите черновик.")
        stage = "authorize"
        try:
            ctx, connection_id, client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state.data["connection_id"]):
                return self._dialog_reply("Активное подключение изменилось. Верните прежнее подключение или отмените этот черновик.")
            draft = await asyncio.to_thread(ctx.scope.listing_draft_get, state.data["draft_id"])
            if not draft or draft["status"] != "draft":
                self._dialog.pop(tid, None)
                return Reply("Этот черновик уже закрыт или его создание началось. Откройте раздел и проверьте статус.")
            payload = await self._listing_payload(ctx, draft)
            step = payload.get("step", state.step)
            if step == "copy_reference":
                stage = "parse_copy_reference"
                try:
                    item_id = extract_playerok_item_ref(value)
                except ExcelInputError as error:
                    return self._dialog_reply(str(error))
                stage = "load_copy_snapshot"
                snapshot = await client.get_recreate_snapshot(item_id)
                item_id = str(snapshot.get("id") or item_id)
                blockers = [str(item) for item in (snapshot.get("blockers") or [])
                            if str(item) != "нет даты approvalDate"]
                if blockers:
                    return self._dialog_reply(
                        "Не удалось безопасно скопировать карточку: " + "; ".join(blockers[:6]) +
                        ". Выберите другую свою карточку или воспользуйтесь обычным мастером."
                    )
                snapshot["blockers"] = []
                payload.update({"source_item_id": item_id, "clone_snapshot": snapshot,
                                "mode": "copy", "step": "copy_preview"})
                await self._listing_save_payload(ctx, draft, payload)
                await asyncio.to_thread(ctx.scope.listing_draft_update, draft["id"], source_item_id=item_id)
                state.step = "copy_preview"
                state.expires = self.repo.clock() + DIALOG_TTL
                return self._listing_clone_preview(snapshot, int(draft["id"]))
            if step == "copy_preview":
                snapshot = payload.get("clone_snapshot")
                if not isinstance(snapshot, dict):
                    return self._dialog_reply("Не удалось восстановить карточку. Отмените этот черновик и начните копирование заново.")
                return self._listing_clone_preview(snapshot, int(draft["id"]))
            if step == "reference":
                stage = "parse_reference"
                try:
                    item_id = extract_playerok_item_ref(value)
                except ExcelInputError as error:
                    return self._dialog_reply(str(error))
                stage = "load_item_structure"
                structure = await client.get_item_structure(item_id)
                item_id = str(structure.get("item_id") or item_id)
                category_id = str(structure.get("category_id") or "")
                obtaining_id = str(structure.get("obtaining_id") or "")
                if not category_id or not obtaining_id:
                    return self._dialog_reply("Playerok не вернул категорию или способ получения. Пришлите другую карточку-образец.")
                payload.update({"source_item_id": item_id, "game_category_id": category_id,
                                "obtaining_type_id": obtaining_id,
                                "options": (structure.get("attributes") or {}).get("options") or []})
                # Если это карточка текущего аккаунта — подставляем только безопасные поля карточки.
                try:
                    own = await client.get_item(item_id)
                except Exception:
                    own = None
                if own:
                    payload.update({"name": str(own.get("name") or "")[:140],
                                    "description": str(own.get("description") or "")[:5000],
                                    "price": own.get("price")})
                payload["step"] = "name"
                await asyncio.to_thread(ctx.scope.listing_draft_update, draft["id"], source_item_id=item_id)
                state.step = "name"
                text_out = "✅ Категория и способ получения получены.\nПришлите название (до 140 символов). «-» — оставить название образца."
            elif step == "name":
                name = str(payload.get("name") or "") if value == "-" else value
                if not name or len(name) > 140:
                    return self._dialog_reply("Название должно содержать от 1 до 140 символов.")
                payload["name"], payload["step"] = name, "price"
                state.step = "price"
                text_out = "✅ Название сохранено. Пришлите целую цену в рублях (больше нуля)."
            elif step == "price":
                if value == "-" and payload.get("price"):
                    payload["price"] = int(payload["price"])
                else:
                    try:
                        amount = Decimal(value.replace(" ", "").replace(",", "."))
                        if not amount.is_finite() or amount <= 0 or amount != amount.to_integral_value():
                            raise InvalidOperation
                        payload["price"] = int(amount)
                    except (InvalidOperation, ValueError):
                        return self._dialog_reply("Цена должна быть целым числом больше нуля. Например: 350. «-» оставляет цену образца, если она была получена.")
                if payload.get("catalog_source"):
                    payload["step"], state.step = "catalog_cost", "catalog_cost"
                    saved = payload.get("catalog_existing_cost")
                    if saved:
                        saved_display = payload.get("catalog_cost_display") or "сохранена"
                        text_out = (f"✅ Цена продажи сохранена. Для этой позиции уже задана закупка: {saved_display}.\n"
                                    "Отправьте «-», чтобы оставить её, или введите новую: `100 RUB` / `1 USDT x 90`.")
                    else:
                        text_out = ("✅ Цена продажи сохранена. Укажите закупку для расчёта прибыли: `100 RUB` "
                                    "или `1 USDT x 90` (последнее число — курс RUB за 1 USDT). «-» — пока не задавать.")
                else:
                    payload["step"], state.step = "description", "description"
                    text_out = "✅ Цена сохранена. Пришлите описание или «-», чтобы оставить описание образца."
            elif step == "catalog_cost":
                saved_cost = payload.get("catalog_existing_cost")
                if value in {"-", "—", "нет"}:
                    if saved_cost:
                        payload.update({
                            "catalog_cost_rub": float(saved_cost["cost_price_rub"]),
                            "catalog_cost_amount": float(saved_cost["source_amount"]),
                            "catalog_cost_currency": str(saved_cost["source_currency"]),
                            "catalog_cost_rate": float(saved_cost["fx_rate"]) if saved_cost.get("fx_rate") is not None else None,
                            "catalog_cost_display": payload.get("catalog_cost_display") or str(saved_cost["cost_price_rub"]) + " RUB",
                        })
                    else:
                        payload.pop("catalog_cost_rub", None)
                else:
                    normalized = value.upper().replace("Х", "X").replace("×", "X").replace("@", "X")
                    rub_match = re.fullmatch(r"\s*(\d+(?:[.,]\d{1,4})?)\s*(?:RUB|РУБ|₽)\s*", normalized)
                    usdt_match = re.fullmatch(r"\s*(\d+(?:[.,]\d{1,6})?)\s*USDT\s*X\s*(\d+(?:[.,]\d{1,4})?)\s*", normalized)
                    try:
                        if rub_match:
                            amount = Decimal(rub_match.group(1).replace(",", "."))
                            if not amount.is_finite() or amount < 0 or amount > Decimal("1000000000"):
                                raise InvalidOperation
                            payload.update({"catalog_cost_rub": float(amount), "catalog_cost_amount": float(amount),
                                            "catalog_cost_currency": "RUB", "catalog_cost_rate": None,
                                            "catalog_cost_display": f"{amount} RUB"})
                        elif usdt_match:
                            amount = Decimal(usdt_match.group(1).replace(",", "."))
                            rate = Decimal(usdt_match.group(2).replace(",", "."))
                            if (not amount.is_finite() or not rate.is_finite() or amount < 0 or
                                    amount > Decimal("1000000000") or rate <= 0 or rate > Decimal("1000000")):
                                raise InvalidOperation
                            total_rub = amount * rate
                            payload.update({"catalog_cost_rub": float(total_rub), "catalog_cost_amount": float(amount),
                                            "catalog_cost_currency": "USDT", "catalog_cost_rate": float(rate),
                                            "catalog_cost_display": f"{amount} USDT × {rate} = {total_rub} RUB"})
                        else:
                            return self._dialog_reply("Формат: `100 RUB` или `1 USDT x 90`. Для USDT обязательно укажите курс. «-» — без себестоимости.")
                    except (InvalidOperation, ValueError):
                        return self._dialog_reply("Не удалось разобрать закупку. Пример: `1.25 USDT x 90` или `100 RUB`.")
                payload["step"], state.step = "description", "description"
                text_out = "✅ Себестоимость сохранена. Пришлите описание товара или «-», чтобы оставить пустым."
            elif step == "description":
                desc = str(payload.get("description") or "") if value == "-" else ("" if value in {"—", "нет"} else value)
                if len(desc) > 5000:
                    return self._dialog_reply("Описание не должно превышать 5000 символов.")
                payload["description"] = desc
                catalog_fields = list(payload.get("catalog_fields") or []) if payload.get("catalog_source") else []
                if catalog_fields:
                    payload["step"], payload["catalog_field_index"] = "catalog_field", 0
                    state.step = "catalog_field"
                    field = catalog_fields[0]
                    text_out = (f"✅ Описание сохранено.\nПоле 1/{len(catalog_fields)}: {field.get('label')}\n"
                                f"Тип: {field.get('input_type') or 'INPUT'} · {'обязательное' if field.get('required') else 'необязательное'}. "
                                + ("Значение будет храниться зашифрованно. " if field.get("hidden") else "")
                                + ("Отправьте значение или '-' для пропуска." if not field.get("required") else "Отправьте значение."))
                else:
                    payload["step"] = "photos" if payload.get("catalog_source") else "data_fields"
                    state.step = payload["step"]
                    if payload.get("catalog_source"):
                        text_out = "✅ Описание сохранено. Отправьте до 10 фотографий или нажмите «Фото готовы»."
                    else:
                        text_out = ("✅ Описание сохранено.\nПришлите JSON-массив полей товара ITEM_DATA. «[]» — если категория не требует данных продавца.\n"
                                    '[{"id":"ID_ПОЛЯ","label":"Логин","type":"ITEM_DATA","input_type":"INPUT","copyable":true,"hidden":false,"required":true,"value":"значение"}]')
            elif step == "catalog_field":
                fields = list(payload.get("catalog_fields") or [])
                index = int(payload.get("catalog_field_index", 0))
                if not 0 <= index < len(fields):
                    payload["step"] = "photos"
                    state.step = "photos"
                    text_out = "Все поля заполнены. Отправьте до 10 фотографий или нажмите «Фото готовы»."
                else:
                    field = fields[index]
                    field_value = "" if value in {"-", "—", "нет"} and not field.get("required") else value
                    if field.get("required") and value in {"-", "—", "нет", ""}:
                        return self._dialog_reply(f"Поле «{field.get('label')}» обязательное. Пришлите значение.")
                    if len(field_value) > 4000:
                        return self._dialog_reply("Значение не должно превышать 4000 символов.")
                    payload.setdefault("data_fields", []).append({**field, "value": field_value})
                    index += 1
                    payload["catalog_field_index"] = index
                    if index < len(fields):
                        next_field = fields[index]
                        payload["step"] = "catalog_field"
                        state.step = "catalog_field"
                        text_out = (f"✅ Поле сохранено.\nПоле {index + 1}/{len(fields)}: {next_field.get('label')}\n"
                                    f"Тип: {next_field.get('input_type') or 'INPUT'} · {'обязательное' if next_field.get('required') else 'необязательное'}. "
                                    + ("Значение будет храниться зашифрованно. " if next_field.get("hidden") else "")
                                    + ("Отправьте значение или '-' для пропуска." if not next_field.get("required") else "Отправьте значение."))
                    else:
                        payload["step"] = "photos"
                        state.step = "photos"
                        text_out = "✅ Все поля заполнены и сохранены зашифрованно. Отправьте до 10 фотографий или нажмите «Фото готовы»."
            elif step == "photos":
                return self._dialog_reply("📷 Сейчас ожидаю фотографии как изображения Telegram. Отправьте фото или нажмите «Фото готовы».",
                                          (("📷 Фото готовы", "m:listing:photos_done:"),))
            elif step == "data_fields":
                try:
                    fields = json.loads(value)
                except json.JSONDecodeError:
                    return self._dialog_reply("Нужен корректный JSON-массив. Для категории без полей отправьте [].")
                if not isinstance(fields, list) or len(fields) > 30 or any(not isinstance(row, dict) for row in fields):
                    return self._dialog_reply("Поле должно быть JSON-массивом объектов (до 30), например [] .")
                required = {"id", "label", "type", "input_type", "copyable", "hidden", "required", "value"}
                for index, row in enumerate(fields, 1):
                    if not required.issubset(row) or str(row.get("type", "")).upper() != "ITEM_DATA":
                        return self._dialog_reply(f"Поле №{index}: требуются id, label, type=ITEM_DATA, input_type, copyable, hidden, required и value.")
                    if len(str(row.get("value") or "")) > 4000:
                        return self._dialog_reply(f"Значение поля №{index} слишком длинное.")
                payload["data_fields"], payload["step"] = fields, "photos"
                state.step = "photos"
                text_out = "✅ Поля сохранены зашифрованно. Теперь отправьте до 10 фотографий (каждое фото до 5 МБ) или нажмите «Фото готовы»."
                return_value = None
            else:
                return self._listing_preview(payload, int(draft["id"]))
            await self._listing_save_payload(ctx, draft, payload)
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._dialog_reply(text_out, (("📷 Фото готовы", "m:listing:photos_done:"),) if payload.get("step") == "photos" else ())
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except ClientItemNotFound:
            return self._dialog_reply("Карточка не найдена. Проверьте URL/ID и пришлите ещё раз.")
        except Exception as error:
            status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
            log.error("listing_input stage=%s error=%s status=%s", stage, type(error).__name__, status or "-")
            if stage in {"load_item_structure", "load_copy_snapshot"} and isinstance(error, ClientTransientError) and "status=500" in str(error):
                return self._dialog_reply("⚠️ Playerok временно не отдаёт структуру этой карточки (500). Черновик сохранён, товар не создавался. Пришлите ту же ссылку ещё раз чуть позже.")
            return await self._api_error(tid, error)

    async def listing_add_photo(self, telegram_id: int, image_bytes: bytes) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing" or state.step != "photos" or not self.dialog_active(tid):
            return Reply("Сейчас бот не ожидает фотографию товара.")
        if not isinstance(image_bytes, bytes) or not image_bytes or len(image_bytes) > 5 * 1024 * 1024:
            return Reply("Фото должно быть не больше 5 МБ.")
        signatures = (image_bytes.startswith(b"\xff\xd8\xff"), image_bytes.startswith(b"\x89PNG\r\n\x1a\n"),
                      image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP")
        if not any(signatures):
            return Reply("Поддерживаются JPEG, PNG и WEBP. Отправьте изображение как фото.")
        try:
            ctx, connection_id, _client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            draft = await asyncio.to_thread(ctx.scope.listing_draft_get, state.data["draft_id"])
            if not draft or draft["status"] != "draft" or connection_id != int(draft["connection_id"]):
                return Reply("Черновик недоступен для этого подключения.")
            payload = await self._listing_payload(ctx, draft)
            photos = list(payload.get("photos") or [])
            if len(photos) >= 10:
                return self._dialog_reply("Достигнут лимит 10 фото. Нажмите «Фото готовы».", (("📷 Фото готовы", "m:listing:photos_done:"),))
            photos.append(base64.b64encode(image_bytes).decode("ascii"))
            payload["photos"] = photos
            await self._listing_save_payload(ctx, draft, payload)
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._dialog_reply(f"✅ Фото сохранено ({len(photos)}/10). Отправьте ещё или нажмите «Фото готовы».",
                                      (("📷 Фото готовы", "m:listing:photos_done:"),))
        except Exception as error:
            log.error("listing_add_photo: %s", type(error).__name__)
            return Reply("Не удалось сохранить фотографию. Попробуйте ещё раз.")

    async def listing_photos_more(self, telegram_id: int) -> Reply:
        """Возвращает сохранённый черновик из предпросмотра на шаг загрузки фото."""
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing" or not self.dialog_active(tid):
            return Reply("Откройте сохранённый черновик через «Выставление товаров» → «Продолжить черновик».")
        try:
            ctx, connection_id, _client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            draft = await asyncio.to_thread(ctx.scope.listing_draft_get, state.data["draft_id"])
            if not draft or draft["status"] != "draft" or connection_id != int(draft["connection_id"]):
                return Reply("Черновик недоступен для текущего подключения.")
            payload = await self._listing_payload(ctx, draft)
            payload["step"] = "photos"
            await self._listing_save_payload(ctx, draft, payload)
            state.step = "photos"
            state.expires = self.repo.clock() + DIALOG_TTL
            return self._dialog_reply(
                f"📷 Отправьте дополнительные фотографии (сейчас {len(payload.get('photos') or [])}/10) или завершите загрузку.",
                (("📷 Фото готовы", "m:listing:photos_done:"),),
            )
        except Exception as error:
            log.error("listing_photos_more: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def listing_photos_done(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing" or state.step != "photos" or not self.dialog_active(tid):
            return Reply("Мастер создания товара не активен. Нажмите «Создать одиночный товар».")
        try:
            ctx, connection_id, _client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            draft = await asyncio.to_thread(ctx.scope.listing_draft_get, state.data["draft_id"])
            if not draft or connection_id != int(draft["connection_id"]):
                return Reply("Черновик недоступен для текущего подключения.")
            payload = await self._listing_payload(ctx, draft)
            if not payload.get("name") or not payload.get("price") or not payload.get("game_category_id"):
                return self._dialog_reply("Не заполнены обязательные поля. Продолжите мастер с начала или нажмите «Отмена».")
            payload["step"] = "preview"
            await self._listing_save_payload(ctx, draft, payload)
            state.step = "preview"
            return self._listing_preview(payload, int(draft["id"]))
        except Exception as error:
            log.error("listing_photos_done: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)

    async def listing_confirm(self, telegram_id: int, *, force_duplicate: bool = False, publish: bool = False) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.get(tid)
        if not state or state.kind != "listing" or not self.dialog_active(tid):
            return Reply("Черновик не найден. Откройте «Выставление товаров» и продолжите сохранённый черновик.")
        try:
            ctx, connection_id, client = await self._api(tid, Feature.EXCEL_IMPORT_LISTING)
            draft = await asyncio.to_thread(ctx.scope.listing_draft_get, state.data["draft_id"])
            if not draft or draft["status"] != "draft" or connection_id != int(draft["connection_id"]):
                return Reply("Этот черновик уже обрабатывается, закрыт или привязан к другому подключению.")
            payload = await self._listing_payload(ctx, draft)
            expected_step = "copy_preview" if payload.get("mode") == "copy" else "preview"
            if payload.get("step") != expected_step:
                return Reply("Сначала завершите заполнение и проверьте предпросмотр.")
            clone_snapshot = payload.get("clone_snapshot") if payload.get("mode") == "copy" else None
            fingerprint_payload = payload
            if isinstance(clone_snapshot, dict):
                fingerprint_payload = {
                    "game_category_id": clone_snapshot.get("category_id"),
                    "obtaining_type_id": clone_snapshot.get("obtaining_id"),
                    "name": clone_snapshot.get("name"),
                    "price": clone_snapshot.get("price"),
                    "description": clone_snapshot.get("description"),
                    "options": (clone_snapshot.get("attributes") or {}).get("options") or [],
                    "data_fields": clone_snapshot.get("fields") or [],
                    "photos": clone_snapshot.get("photo_urls") or [],
                }
            fingerprint = self.listing_manager.fingerprint(fingerprint_payload)
            since = iso(self.repo.clock() - timedelta(hours=24))
            duplicate = await asyncio.to_thread(ctx.scope.listing_recent_duplicate, fingerprint, since, draft["id"])
            if duplicate and not force_duplicate:
                old_id = duplicate.get("playerok_item_id") or "ID не подтверждён"
                force_action = "force_publish" if publish else "force_confirm"
                action_label = "⚠️ Всё равно создать и выставить" if publish else "⚠️ Всё равно создать черновик"
                return Reply(
                    "⚠️ Похоже, такой товар уже создавался за последние 24 часа.\n"
                    f"Черновик #{duplicate['id']} · статус: {duplicate['status']} · Playerok ID: {old_id}\n"
                    "Проверьте список товаров на площадке. Повтор разрешается только отдельным подтверждением.",
                    ((action_label, f"m:listing:{force_action}:"), ("❌ Отмена", "m:listing:cancel:")),
                )
            changed = await asyncio.to_thread(
                ctx.scope.listing_draft_update, draft["id"], fingerprint=fingerprint,
                status="creating", expected_status="draft",
            )
            if not changed:
                return Reply("Этот черновик уже был отправлен. Повторная отправка заблокирована.")
            try:
                if isinstance(clone_snapshot, dict):
                    created = await client.create_recreated_item(clone_snapshot)
                else:
                    photos = [base64.b64decode(value, validate=True) for value in payload.get("photos", [])]
                    request = {
                        "game_category_id": payload["game_category_id"],
                        "obtaining_type_id": payload["obtaining_type_id"],
                        "name": payload["name"], "price": int(payload["price"]),
                        "description": payload.get("description") or "",
                        "options": payload.get("options") or [],
                        "data_fields": payload.get("data_fields") or [],
                        "attachments": photos,
                    }
                    created = await client.create_item(request)
            except ClientValidationError:
                await asyncio.to_thread(ctx.scope.listing_draft_update, draft["id"], status="draft", safe_error="validation_rejected")
                raise
            except (ClientForbidden, ClientRateLimited):
                await asyncio.to_thread(ctx.scope.listing_draft_update, draft["id"], status="draft", safe_error="request_rejected")
                raise
            except Exception:
                await asyncio.to_thread(ctx.scope.listing_draft_update, draft["id"], status="unknown", safe_error="result_unknown")
                self._dialog.pop(tid, None)
                return Reply("⚠️ Playerok не подтвердил создание. Возможен созданный черновик. Проверьте товары на площадке; повторная отправка заблокирована, чтобы не создать дубль.")
            item_id = str(created.get("id") or "")
            if not item_id:
                await asyncio.to_thread(ctx.scope.listing_draft_update, draft["id"], status="unknown", safe_error="missing_item_id")
                self._dialog.pop(tid, None)
                return Reply("⚠️ Playerok не вернул ID. Проверьте товары на площадке; повторная отправка заблокирована.")
            await asyncio.to_thread(
                ctx.scope.listing_draft_update, draft["id"], status="created", playerok_item_id=item_id,
                safe_error="",
            )
            if payload.get("catalog_source"):
                try:
                    await asyncio.to_thread(
                        ctx.scope.catalog_usage_record,
                        game_id=str(payload.get("game_id") or ""),
                        game_name=str(payload.get("game_name") or ""),
                        category_id=str(payload.get("game_category_id") or ""),
                        category_name=str(payload.get("category_name") or ""),
                        obtaining_type_id=str(payload.get("obtaining_type_id") or ""),
                        obtaining_name=str(payload.get("obtaining_name") or ""),
                        options=list(payload.get("options") or []),
                    )
                except Exception as usage_error:
                    log.error("catalog_usage_record: %s", type(usage_error).__name__)
            cost_warning = ""
            if payload.get("catalog_source") and payload.get("catalog_cost_rub") is not None:
                try:
                    cost_args = (
                        float(payload["catalog_cost_rub"]), float(payload.get("catalog_cost_amount", 0)),
                        str(payload.get("catalog_cost_currency") or "RUB"),
                        float(payload["catalog_cost_rate"]) if payload.get("catalog_cost_rate") is not None else None,
                    )
                    await asyncio.to_thread(ctx.scope.set_catalog_item_cost_default, item_id, *cost_args)
                    catalog_cost_key = str(payload.get("catalog_cost_key") or "")
                    if catalog_cost_key:
                        await asyncio.to_thread(ctx.scope.set_catalog_item_cost_default, catalog_cost_key, *cost_args)
                except Exception as cost_error:
                    cost_warning = "\n⚠️ Карточка создана, но себестоимость не сохранилась. Укажите её в разделе прибыли."
                    log.error("catalog_item_cost_save: %s", type(cost_error).__name__)
            publish_result = ""
            if publish:
                try:
                    free_id = await client.free_priority_status(item_id, payload.get("price") or (clone_snapshot or {}).get("price"))
                    if not free_id:
                        publish_result = "⚠️ Бесплатный обычный тариф не найден. Карточка создана как черновик; платные тарифы не выбирал."
                    else:
                        await client.publish_item(item_id, free_id)
                        after_publish = await client.get_item(item_id)
                        status = str(after_publish.get("status") or "").upper()
                        if status in {"DRAFT", "CREATED", "UNPUBLISHED"}:
                            publish_result = "⚠️ Запрос публикации отправлен, но статус пока черновик. Проверь карточку на Playerok; повторно не отправляю."
                        else:
                            await asyncio.to_thread(ctx.scope.listing_draft_update, draft["id"], status="published")
                            publish_result = f"🚀 Публикация подтверждена (статус: {status})."
                except Exception as error:
                    # Карточка уже создана; публикацию не повторяем автоматически во избежание дублей.
                    publish_result = f"⚠️ Карточка создана (ID {item_id}), результат публикации не подтверждён ({type(error).__name__}). Проверь её на Playerok."
            self._dialog.pop(tid, None)
            try:
                await asyncio.to_thread(self.connections.secrets.delete, draft["secret_ref"], ctx.user_id)
            except SecretStoreError:
                log.warning("listing_created_secret_cleanup_failed user_id=%s draft_id=%s", ctx.user_id, draft["id"])
            await asyncio.to_thread(
                ctx.scope.log, "listing_create", "ok", f"draft_id={draft['id']};item_id={item_id};publish={int(publish)}",
            )
            created_name = (clone_snapshot or {}).get("name") or payload.get("name") or "Без названия"
            if not publish:
                publish_result = "📝 Черновик подготовлен и создан."
            return Reply(f"{publish_result}\nНазвание: {created_name}\nID: {item_id}{cost_warning}")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_confirm: %s", type(error).__name__)
            return await self._api_error(tid, error)

    async def listing_cancel(self, telegram_id: int) -> Reply:
        tid = int(telegram_id)
        state = self._dialog.pop(tid, None)
        try:
            ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            draft_id = state.data.get("draft_id") if state and state.kind == "listing" else None
            if draft_id:
                draft = await asyncio.to_thread(ctx.scope.listing_draft_get, draft_id)
                if draft and await asyncio.to_thread(ctx.scope.listing_draft_cancel, draft_id):
                    try:
                        await asyncio.to_thread(self.connections.secrets.delete, draft["secret_ref"], ctx.user_id)
                    except SecretStoreError:
                        pass
            return Reply("Черновик сохранён в истории либо отменён. На Playerok ничего не отправлено.")
        except AccessDenied as error:
            return Reply(f"🚫 {error}")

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

    async def items_analytics(self, telegram_id: int) -> Reply:
        try:
            ctx, _connection_id, client = await self._api(telegram_id, Feature.ITEMS_LIST)
            items = await self._fetch_all_items(client, None)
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
                     f"Отношение сделок к просмотрам: {ratio:.2f}% (ориентировочно)" if ratio is not None
                     else "Отношение сделок к просмотрам: нет данных",
                     f"Дата создания доступна: {dates_known}/{len(items)} карточек",
                     "\nТОП ПО ПРОСМОТРАМ"]
            ranked = sorted(metric_rows, key=lambda row: row[1] if row[1] is not None else -1, reverse=True)
            for item, views, deals in ranked[:12]:
                old = previous.get(str(item.get("id")))
                trend = ""
                old_views = _safe_metric_int(old.get("views")) if old else None
                if views is not None and old_views is not None:
                    delta = views - old_views
                    trend = f" · просмотры {delta:+d} с прошлого замера"
                views_label = str(views) if views is not None else "—"
                deals_label = str(deals) if deals is not None else "—"
                lines.append(f"• {str(item.get('name') or 'Без названия')[:46]} — {views_label} просмотров, {deals_label} сделок{trend}")
            if not items:
                lines.append("Товаров не найдено.")
            lines.append("\n🧠 РЕКОМЕНДАЦИИ")
            if high_views_no_deals:
                lines.append(f"• У {len(high_views_no_deals)} карточек 30+ просмотров и пока нет сделок. Проверьте цену, первые строки описания и соответствие предложения спросу.")
            if expired_count:
                lines.append(f"• Истекло {expired_count} карточек. Перед перевыставлением проверьте актуальность цены и наличие товара.")
            if dates_known < len(items):
                lines.append(f"• Для {len(items) - dates_known} карточек Playerok не вернул дату создания. Не используйте возраст этих карточек для автоматических решений.")
            if not high_views_no_deals and not expired_count and dates_known == len(items):
                lines.append("• Явных проблем по доступным счётчикам не найдено. Продолжайте собирать контрольные точки.")
            lines.append("\nПовторное открытие экрана собирает следующую контрольную точку для сравнения динамики. Рекомендации основаны только на счётчиках и статусах Playerok.")
            return Reply("\n".join(lines)[:3900])
        except Exception as error:
            return await self._api_error(telegram_id, error)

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
                return Reply("Список наблюдений пуст. Нажмите «Добавить карточку конкурента».")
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

    async def competitor_prices_once(self) -> None:
        """Плановая проверка только публичных полей; уведомление — один раз при пересечении порога."""
        for connection_id, _user_id, telegram_id in self.repo.list_retryable_connections():
            try:
                ctx = self.perms.authorize(telegram_id, Feature.COMPETITOR_PRICES).for_connection(connection_id)
                watches = await asyncio.to_thread(ctx.scope.competitor_watches, 50)
                if not watches:
                    continue
                client = await self.connections.get_client(ctx, connection_id)
                for watch in watches:
                    if not watch.get("enabled"):
                        continue
                    try:
                        summary = await client.get_public_item_summary(str(watch["item_id"]))
                        current = float(summary.get("price"))
                        if current <= 0:
                            continue
                    except Exception as error:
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
                        # This baseline is independent from Telegram delivery. A failed notification
                        # must never cause the same automatic reduction to be queued again.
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
                            except Exception as error:  # noqa: BLE001 — preserve baseline to retry transient errors
                                log.warning("competitor_auto_reprice: %s", type(error).__name__)
                                auto_result = {"status": "error"}
                            if auto_result and auto_result.get("status") != "error":
                                auto_price_marker = current
                        else:
                            # Successful poll: keep the next comparison anchored to the latest observed price.
                            auto_price_marker = current
                    # Keep the repricing baseline separate from notification delivery retries.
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
                            # Сохраняем совместимость с ранее переданными callback на два аргумента.
                            # В штатном main.notify поддерживается silent, в нём учитываем настройку.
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
                continue
            except Exception as error:
                log.warning("competitor_prices_once: %s", type(error).__name__)

    def listing_from_start(self, telegram_id: int) -> Reply:
        """Открывает ввод ID/URL карточки-образца для шаблона выставления товаров."""
        try:
            self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        if self.awaiting_input(telegram_id):
            return Reply("Сейчас идёт подключение аккаунта. Завершите его или отправьте /cancel.")
        self._dialog[int(telegram_id)] = _Dialog(
            "listing_from", "reference", self.repo.clock() + DIALOG_TTL, {}
        )
        return self._dialog_reply(
            "🔗 Отправьте ссылку Playerok вида https://playerok.com/products/ID-название "
            "или короткий ID карточки. Я подготовлю Excel-шаблон с категорией и способом получения."
        )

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
        first = {"edit": "item", "price": "item", "cost": "deal", "age": "days", "bulk": "ids",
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
                   "costdef": "💵 Общая себестоимость — для всех продаж, где своя не указана.\nПришлите число (например 150) или off, чтобы убрать. Себестоимость товара или сделки важнее общей.",
                   "wdfee": "🏦 Комиссия вывода зависит от карты и страны. Пришлите процент (например 3 или 1.5); 0 — без комиссии.",
                   "recreate_ack": "⚠️ Снятие блокировки неизвестной операции\nПришлите ID СТАРОЙ карточки. Продолжить можно только после проверки на Playerok: копии (черновика) не должно быть."}
        if kind in prompts:
            return self._dialog_reply(prompts[kind])
        if kind in ("edit", "price"):
            title = "✏️ Изменить карточку" if kind == "edit" else "💲 Изменить цену"
            return self._dialog_reply(f"{title}\nПришлите полный ID товара из строки 🆔 в разделе «📋 Список».")
        if kind == "cost":
            sales = await asyncio.to_thread(self.profit_sales, telegram_id)
            return self._dialog_reply(f"{sales.text}\n\n💵 Пришлите ID сделки из списка.")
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
            reply = await asyncio.to_thread(self.set_deal_cost, tid, state.data["id"], value)
        if reply.text.startswith("✅"):
            self._dialog.pop(tid, None)
            amount = value.replace(",", ".")
            if kind == "cost" and state.data.get("pk") and state.data.get("item_id") and re.fullmatch(r"\d{1,12}(\.\d{1,6})?", amount):
                return Reply(reply.text, (("📌 Для всех продаж этого товара", f"m:profit:cost_item:{state.data['pk']}_{amount}"),))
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

    async def disconnect(self, telegram_id: int) -> Reply:
        try:
            ctx = self._team_operator_ctx(telegram_id)
            current = self._active_conn(ctx)
            if current is None:
                return Reply("У вас нет подключённого аккаунта Playerok.")
            if self.listeners is not None:
                await self.listeners.stop_connection(current.id)
            await self.connections.disconnect(ctx, current.id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except ConnectionNotFound:
            return Reply("У вас нет подключённого аккаунта Playerok.")
        except Exception as error:   # noqa: BLE001
            log.error("disconnect: %s", type(error).__name__)
            return Reply(GENERIC_ERROR)
        left = len(self.repo.scope(ctx.user_id).list_connections())
        return Reply("✅ Активный аккаунт Playerok отключён, сохранённый доступ удалён."
                     + (" Остальные аккаунты продолжают работать: /accounts." if left else ""))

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
