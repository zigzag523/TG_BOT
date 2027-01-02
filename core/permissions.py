"""Права доступа. Единственное место, где решается «можно ли этому Telegram-пользователю это действие».

Проверка выполняется в серверной логике каждой операции: обработчик получает UserContext
только из authorize(); контекст содержит UserScope, привязанный к user_id, поэтому передать
чужой идентификатор в запрос данных невозможно.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum

from config import Config
from database.models import DEFAULT_FEATURES_BY_PLAN, Plan, User
from database.repository import Repository, UserScope


class Feature(str, Enum):
    # START
    ITEMS_LIST = "items_list"
    RELIST_EXPIRED = "relist_expired"
    SALES_STATS = "sales_stats"
    NEW_SALES = "new_sales"                         # уведомления о новых продажах
    NEW_MESSAGES = "new_messages"                   # уведомления о новых сообщениях
    # PRO
    AUTOREPLY = "autoreply"
    EXCEL_EXPORT = "excel_export"
    EXCEL_IMPORT_LISTING = "excel_import_listing"   # импорт новых карточек из Excel
    EDIT_ITEMS = "edit_items"
    RECONCILE = "reconcile"
    PROFIT = "profit"
    AUTO_CONFIRM = "auto_confirm"
    # ULTRA
    BULK_MANAGE = "bulk_manage"
    AUTOMATION_REPEAT = "automation_repeat"
    AUTO_DELIVERY = "auto_delivery"                 # автовыдача товаров клиента; не выдача лицензий сервиса
    RECREATE_ITEMS = "recreate_items"               # пересоздание карточек
    COMPETITOR_PRICES = "competitor_prices"         # мониторинг публичных цен конкурентов
    OPERATIONS_HEALTH = "operations_health"         # состояние очередей и незавершённых операций
    PLUGINS = "plugins"                              # внешние сервисы: KOSell и интеграции


def _build_feature_min_plan() -> dict[Feature, Plan]:
    """Минимальный тариф выводится из состава пакетов в database.models."""
    result: dict[Feature, Plan] = {}
    for feature in Feature:
        eligible = [plan for plan in Plan if feature.value in DEFAULT_FEATURES_BY_PLAN[plan]]
        if eligible:
            result[feature] = min(eligible, key=lambda plan: plan.rank)
    if set(result) != set(Feature):
        missing = sorted(feature.value for feature in set(Feature) - set(result))
        raise RuntimeError(f"Для функций не задан тариф: {', '.join(missing)}")
    if not (set(DEFAULT_FEATURES_BY_PLAN[Plan.START]) <= set(DEFAULT_FEATURES_BY_PLAN[Plan.PRO])
            <= set(DEFAULT_FEATURES_BY_PLAN[Plan.ULTRA])):
        raise RuntimeError("Состав тарифов должен быть вложенным: START <= PRO <= ULTRA")
    return result


FEATURE_MIN_PLAN: dict[Feature, Plan] = _build_feature_min_plan()


class AccessDenied(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class UserContext:
    user_id: int
    telegram_id: int
    plan: Plan | None
    is_owner: bool
    scope: UserScope
    enabled_features: frozenset[Feature] = frozenset()
    team_role: str | None = None

    def for_connection(self, connection_id: int | None) -> "UserContext":
        """Тот же пользователь, но scope привязан к одному аккаунту Playerok (фоновые задачи, слушатели)."""
        return dataclasses.replace(self, scope=self.scope.bind(connection_id))


class PermissionService:
    DENIAL_LOG_COOLDOWN = timedelta(seconds=60)

    def __init__(self, repo: Repository, config: Config):
        self.repo = repo
        self.config = config

    def _scope(self, user_id: int):
        """Scope пользователя, привязанный к его активному аккаунту Playerok (если подключён)."""
        return self.repo.scope(user_id, self.repo.active_connection_id(user_id))

    def _is_owner(self, telegram_id: int) -> bool:
        return int(telegram_id) == self.config.owner_telegram_id

    def _deny(self, user: User, operation: str, code: str, message: str) -> AccessDenied:
        since = self.repo.clock() - self.DENIAL_LOG_COOLDOWN
        if self.repo.count_recent(user.id, operation, "denied", since) == 0:  # не засоряем журнал повторами
            self.repo.log(user.id, operation, "denied", code)
        return AccessDenied(code, message)

    def _resolve_identity(self, telegram_id: int, *, audit: bool = True) -> tuple[User, str | None]:
        """Resolve team members server-side; never accepts an owner ID from the request.

        Personal data always wins: an accepted team invitation must never shadow an
        existing seller account, its subscription or its Playerok connections. Pending
        or declined invitations are ignored (see migration 048 / team consent flow).
        """
        personal = self.repo.find_user_by_telegram_id(telegram_id)
        if personal is not None and personal.status != "active":
            if not audit:  # Read-only authorization may run under an existing SQLite write lock.
                raise AccessDenied("blocked", "Доступ заблокирован.")
            raise self._deny(personal, "access", "blocked", "Доступ заблокирован.")
        if personal is not None and self.repo.user_has_personal_account(personal.id):
            return personal, None
        if not self._is_owner(telegram_id):
            membership = self.repo.find_team_member_by_telegram_id(telegram_id)
            if membership is not None:
                owner = self.repo.get_user(int(membership["owner_user_id"]))
                if owner is None:
                    raise AccessDenied("team_owner_missing", "Владелец команды больше недоступен.")
                return owner, str(membership.get("role") or "")
        if personal is None:
            raise AccessDenied("unknown_user", "Пользователь не зарегистрирован.")
        return personal, None

    @staticmethod
    def _analyst_feature_allowed(feature: Feature) -> bool:
        return feature in {Feature.ITEMS_LIST, Feature.SALES_STATS, Feature.OPERATIONS_HEALTH}

    def team_role_for(self, telegram_id: int) -> str | None:
        """Role lookup consistent with _resolve_identity's personal-account precedence."""
        if self._is_owner(telegram_id):
            return None
        personal = self.repo.find_user_by_telegram_id(telegram_id)
        if personal is not None:
            if personal.status != "active":
                return None
            if self.repo.user_has_personal_account(personal.id):
                return None
        membership = self.repo.find_team_member_by_telegram_id(telegram_id)
        return str(membership["role"]) if membership else None

    def _effective_features(self, sub, team_role: str | None) -> frozenset[Feature]:
        """Context capabilities must be actual grants, not raw subscription flags.

        Recovery and composed operations may authorize one feature and then use
        another only when it remains enabled under the same policy.
        """
        if sub is None:
            return frozenset()
        return frozenset(feature for feature in Feature
                         if feature.value in sub.enabled_features
                         and sub.plan.rank >= FEATURE_MIN_PLAN[feature].rank
                         and feature.value not in self.config.disabled_features
                         and (team_role != "analyst" or self._analyst_feature_allowed(feature)))

    def authorize_basic(self, telegram_id: int) -> UserContext:
        """Активный аккаунт продавца или сотрудник его команды; подписка не требуется для UI."""
        user, team_role = self._resolve_identity(telegram_id)
        if user.status != "active":
            raise self._deny(user, "access", "blocked", "Доступ заблокирован.")
        owner = self._is_owner(telegram_id)
        sub = None if owner else self.repo.current_subscription(user.id)
        enabled = frozenset(Feature) if owner else self._effective_features(sub, team_role)
        return UserContext(user.id, int(telegram_id), Plan.ULTRA if owner else (sub.plan if sub else None),
                           owner, self._scope(user.id), enabled, team_role)

    def authorize(self, telegram_id: int, feature: Feature, *, audit: bool = True) -> UserContext:
        user, team_role = self._resolve_identity(telegram_id, audit=audit)
        op = f"feature:{feature.value}"
        deny = (lambda code, msg: self._deny(user, op, code, msg)) if audit \
            else (lambda code, msg: AccessDenied(code, msg))
        if user.status != "active":
            raise deny("blocked", "Доступ заблокирован.")
        owner = self._is_owner(telegram_id)
        if owner:  # владелец сервиса работает со своим аккаунтом без ограничений тарифа и флагов
            return UserContext(user.id, int(telegram_id), Plan.ULTRA, True, self._scope(user.id), frozenset(Feature))
        if team_role == "analyst" and not self._analyst_feature_allowed(feature):
            raise deny("team_role_restricted", "Роль аналитика разрешает только просмотр товаров, продаж и состояния операций.")
        if feature.value in self.config.disabled_features:
            raise deny("feature_disabled", "Функция временно отключена.")
        sub = self.repo.current_subscription(user.id)
        if sub is None:
            raise deny("no_subscription", "Нет действующей подписки.")
        if sub.plan.rank < FEATURE_MIN_PLAN[feature].rank:
            raise deny("plan_too_low",
                             f"Функция доступна с тарифа {FEATURE_MIN_PLAN[feature].value}.")
        if feature.value not in sub.enabled_features:
            raise deny("feature_not_enabled", "Функция не включена для вашей подписки.")
        enabled = self._effective_features(sub, team_role)
        return UserContext(user.id, int(telegram_id), sub.plan, False, self._scope(user.id), enabled, team_role)

    def allows(self, ctx: UserContext, feature: Feature) -> bool:
        """Только для интерфейса (какие кнопки показать). Решение о доступе принимает authorize()."""
        if ctx.is_owner:
            return True
        if ctx.team_role == "analyst" and not self._analyst_feature_allowed(feature):
            return False
        if feature.value in self.config.disabled_features or ctx.plan is None:
            return False
        return ctx.plan.rank >= FEATURE_MIN_PLAN[feature].rank and feature in ctx.enabled_features

    def require_owner(self, telegram_id: int) -> User:
        user = self.repo.find_user_by_telegram_id(telegram_id)
        if user is None or not self._is_owner(telegram_id) or user.status != "active":
            raise AccessDenied("not_owner", "Операция доступна только владельцу сервиса.")
        return user

    def has_access(self, user_id: int) -> bool:
        """Есть ли у пользователя право на работу прямо сейчас (для фоновых задач и подключений)."""
        user = self.repo.get_user(user_id)
        if user is None or user.status != "active":
            return False
        return self._is_owner(user.telegram_id) or self.repo.current_subscription(user_id) is not None
