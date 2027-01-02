"""Доступ к данным.

Правило изоляции: данные пользователя доступны ТОЛЬКО через UserScope, а каждый его SQL-запрос
содержит условие по user_id (это проверяет тест). Repository содержит лишь системные операции
(пользователи, лицензии, подписки), которые вызываются сервисами core/, а не обработчиками.
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable

from .engine import Database
from .models import (  # noqa: F401  реэкспорт прежнего API database.repository
    Connection,
    Deal,
    License,
    Plan,
    Subscription,
    Task,
    User,
)

from .repositories.account_settings import RepositoryAccountMixin
from .repositories.delivery_queue import RepositoryDeliveryMixin
from .repositories.maintenance import RepositoryMaintenanceMixin
from .repositories.owner_panel import RepositoryOwnerMixin
from .repositories.plugins import RepositoryPluginsMixin
from .repositories.scope_catalog import ScopeCatalogMixin
from .repositories.scope_competitors import ScopeCompetitorsMixin
from .repositories.scope_connections import ScopeConnectionsMixin
from .repositories.scope_customer_delivery import ScopeCustomerDeliveryMixin
from .repositories.scope_deals import ScopeDealsMixin
from .repositories.scope_deal_reports import ScopeDealReportsMixin
from .repositories.scope_procurement import ScopeProcurementMixin
from .repositories.scope_events import ScopeEventsMixin
from .repositories.scope_health import ScopeHealthMixin
from .repositories.scope_key_lifecycle import ScopeKeyLifecycleMixin
from .repositories.scope_listing import ScopeListingMixin
from .repositories.scope_metrics import ScopeMetricsMixin
from .repositories.scope_operations import ScopeOperationsMixin
from .repositories.scope_profit import ScopeProfitMixin
from .repositories.scope_provider import ScopeProviderMixin
from .repositories.scope_recovery import ScopeRecoveryMixin
from .repositories.scope_reviews import ScopeReviewsMixin
from .repositories.scope_saved_views import ScopeSavedViewsMixin
from .repositories.scope_event_calendar import ScopeEventCalendarMixin
from .repositories.scope_sku_review_journal import ScopeSkuReviewJournalMixin
from .repositories.scope_settings import ScopeSettingsMixin
from .repositories.scope_tasks import ScopeTasksMixin
from .repositories.system_users import RepositoryUsersMixin
from .repositories.support import (  # noqa: F401  публичный API database.repository
    ACCOUNT_KEYS,
    MAX_LOG_DETAILS,
    MAX_SETTINGS_BYTES,
    ConnectionConflictError,
    ConnectionLimitError,
    DealNotFound,
    DealCostScopeChanged,
    DeliveryStockEmpty,
    DeliveryBindingChanged,
    DeliveryTemplateChanged,
    LicenseAlreadyUsed,
    LicenseError,
    LicenseNotFound,
    LicenseRevoked,
    UserBlockedError,
    _conn,
    _deal,
    _license,
    _normalise_event_time,
    _safe_metric_counter,
    _sub,
    _task,
    _user,
    account_label,
    iso,
    parse_iso,
    redact,
    utcnow,
)


class Repository(
    RepositoryUsersMixin,
    RepositoryOwnerMixin,
    RepositoryDeliveryMixin,
    RepositoryMaintenanceMixin,
    RepositoryAccountMixin,
    RepositoryPluginsMixin,
):
    """Системные операции (не привязаны к одному пользователю)."""

    def __init__(self, db: Database, clock: Callable[[], datetime] = utcnow):
        self.db = db
        self.clock = clock

    def now_iso(self) -> str:
        return iso(self.clock())

    def scope(self, user_id: int, connection_id: int | None = None) -> "UserScope":
        return UserScope(self, user_id, connection_id)


class UserScope(
    ScopeSettingsMixin,
    ScopeReviewsMixin,
    ScopeDealsMixin,
    ScopeDealReportsMixin,
    ScopeProcurementMixin,
    ScopeEventsMixin,
    ScopeProfitMixin,
    ScopeCatalogMixin,
    ScopeSavedViewsMixin,
    ScopeEventCalendarMixin,
    ScopeSkuReviewJournalMixin,
    ScopeCustomerDeliveryMixin,
    ScopeTasksMixin,
    ScopeConnectionsMixin,
    ScopeKeyLifecycleMixin,
    ScopeOperationsMixin,
    ScopeProviderMixin,
    ScopeHealthMixin,
    ScopeListingMixin,
    ScopeCompetitorsMixin,
    ScopeMetricsMixin,
    ScopeRecoveryMixin,
):
    """Все данные ОДНОГО пользователя. user_id задаётся при создании и не принимается в методах."""

    def __init__(self, repo: Repository, user_id: int, connection_id: int | None = None):
        self._repo = repo
        self._db = repo.db
        self.user_id = int(user_id)
        self.connection_id = int(connection_id) if connection_id is not None else None

    def bind(self, connection_id: int | None) -> "UserScope":
        """Тот же пользователь, но данные одного аккаунта Playerok (сделки, товары, баланс, история)."""
        return UserScope(self._repo, self.user_id, connection_id)

    @property
    def _cxp(self) -> tuple[int | None, int | None]:
        """Параметры условия `(? IS NULL OR connection_id = ?)`: без аккаунта — все данные пользователя."""
        return (self.connection_id, self.connection_id)

    def account_tag(self) -> str:
        """Подпись аккаунта для уведомлений; пустая, если у пользователя один аккаунт."""
        rows = self.list_connections()
        if len(rows) < 2 or self.connection_id is None:
            return ""
        for index, row in enumerate(rows, 1):
            if row.id == self.connection_id:
                return account_label(row, index)
        return ""

    def set_active_connection(self, connection_id: int) -> bool:
        conn = self.get_connection(connection_id)
        if conn is None or conn.status == "disabled":
            return False
        self.update_settings({"active_connection_id": int(connection_id)})
        return True

    def _now(self) -> str:
        return self._repo.now_iso()

    def now_iso(self) -> str:
        """UTC timestamp for persisted user-scoped scheduling and audit records."""
        return self._repo.now_iso()
