"""Каталог модулей и тарифов. Реализация модуля подключается отдельно."""
from __future__ import annotations
from dataclasses import dataclass
from database.models import Plan
from core.permissions import Feature


@dataclass(frozen=True)
class ModuleSpec:
    key: str
    title: str
    feature: Feature
    min_plan: Plan
    status: str
    description: str


MODULES = (
    ModuleSpec("sales_stats", "Статистика продаж", Feature.SALES_STATS, Plan.START, "foundation", "Сводка по сделкам и выручке"),
    ModuleSpec("operations_health", "Центр состояния операций", Feature.OPERATIONS_HEALTH, Plan.START, "foundation", "Очереди, незавершённые операции и ошибки без раскрытия секретов"),
    ModuleSpec("items", "Товары и аналитика карточек", Feature.ITEMS_LIST, Plan.START, "foundation", "Просмотр, поиск и аналитика собственных карточек: просмотры, сделки и динамика показателей"),
    ModuleSpec("relist_expired", "Перевыставление EXPIRED", Feature.RELIST_EXPIRED, Plan.START, "foundation", "Повторная публикация той же карточки с проверкой результата"),
    ModuleSpec("auto_replies", "Автоответы", Feature.AUTOREPLY, Plan.PRO, "foundation", "Правила ответа на входящие сообщения с защитой от дублей"),
    ModuleSpec("excel", "Excel экспорт и сверка", Feature.EXCEL_EXPORT, Plan.PRO, "foundation", "Экспорт собственных товаров и отчёт сверки без изменений на площадке"),
    ModuleSpec("excel_import_listing", "Выставление товаров", Feature.EXCEL_IMPORT_LISTING, Plan.PRO, "foundation", "Импорт Excel и мастер одиночного товара: автосохранение, фото, копирование своей карточки и защита от дублей"),
    ModuleSpec("recreate_items", "Пересоздание карточек", Feature.RECREATE_ITEMS, Plan.ULTRA, "foundation", "Предпросмотр карточек по расчётному остатку срока от approvalDate; пересоздание с проверкой копии"),
    ModuleSpec("edit_items", "Редактирование товаров", Feature.EDIT_ITEMS, Plan.PRO, "foundation", "Изменение названия, цены и описания одной собственной карточки"),
    ModuleSpec("reconciliation", "Сверка товаров", Feature.RECONCILE, Plan.PRO, "foundation", "Сопоставление товаров по ID, цене, названию и статусу"),
    ModuleSpec("profit", "Учёт прибыли", Feature.PROFIT, Plan.PRO, "foundation", "Себестоимость и валовая прибыль по подтверждённым сделкам"),
    ModuleSpec("auto_confirm", "Автоподтверждение", Feature.AUTO_CONFIRM, Plan.PRO, "foundation", "Подтверждение после успешной выдачи товара: PAID → SENT → CONFIRMED; восстановление после пропущенных событий"),
    ModuleSpec("auto_delivery", "Автовыдача цифровых товаров", Feature.AUTO_DELIVERY, Plan.ULTRA, "foundation", "Зашифрованные шаблоны и выдача покупателю; отдельно от лицензий сервиса"),
    ModuleSpec("bulk_manage", "Массовое управление", Feature.BULK_MANAGE, Plan.ULTRA, "foundation", "Пакетное изменение до 50 собственных карточек с предпросмотром"),
    ModuleSpec("automation", "Повторные автоматизации", Feature.AUTOMATION_REPEAT, Plan.ULTRA, "foundation", "Периодические задачи перевыставления EXPIRED через scheduler"),
    ModuleSpec("competitor_prices", "Мониторинг и авторепрайсинг конкурентов", Feature.COMPETITOR_PRICES, Plan.ULTRA, "foundation", "Мониторинг публичных цен, рекомендации и необязательное автоматическое снижение с защитой прибыли и очередью проверки"),
    ModuleSpec("plugins", "Внешние плагины", Feature.PLUGINS, Plan.ULTRA, "foundation", "Подключение KOSell и внешних сервисов через изолированный Plugin Manager"),
)


class ModuleRegistry:
    def __init__(self, specs=MODULES):
        self._specs = {spec.key: spec for spec in specs}

    def get(self, key: str) -> ModuleSpec | None:
        return self._specs.get(key)

    def for_plan(self, plan: Plan | None) -> list[ModuleSpec]:
        if plan is None:
            return []
        return [spec for spec in self._specs.values() if spec.min_plan.rank <= plan.rank]

    def all(self) -> list[ModuleSpec]:
        return list(self._specs.values())


registry = ModuleRegistry()
