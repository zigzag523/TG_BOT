"""Дерево экранов и клавиатуры. Видимость кнопок — только UI; доступ решает PermissionService в сервисе.

main ─ stats | profit | items | listing | relist | recreate | auto | conn | settings | admin
"""
from __future__ import annotations

from dataclasses import dataclass

from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from bot.keyboards.callbacks import MenuCb
from bot.telegram_style import button_visuals
from core.permissions import Feature as F

MAIN = "main"


@dataclass(frozen=True)
class Btn:
    text: str
    section: str
    action: str = "open"
    arg: str = ""
    any_of: tuple[F, ...] = ()          # достаточно любой указанной возможности
    all_of: tuple[F, ...] = ()          # для чувствительных пунктов нужны все указанные возможности


@dataclass(frozen=True)
class Hub:
    text: str
    rows: tuple[tuple[Btn, ...], ...]


def _b(text, section, action="open", arg="", *features):
    return Btn(text, section, action, arg, tuple(features))


def _b_all(text, section, action="open", arg="", *features):
    return Btn(text, section, action, arg, (), tuple(features))


HUBS: dict[str, Hub] = {
    "items": Hub("📦 Мои товары\n"
                 "Карточки, цены, дубли и таблицы. Полный ID можно скопировать из списка — он пригодится в командах и диалогах.", (
        (_b("📋 Список товаров", "items", "list", "", F.ITEMS_LIST), _b("🔎 Дубли и совпадения", "items", "dups", "", F.RECONCILE)),
        (_b("✏️ Изменить товар", "items", "dlg", "edit", F.EDIT_ITEMS), _b("🧰 Массовое изменение", "items", "dlg", "bulk", F.BULK_MANAGE)),
        (_b("📄 Excel: товары и таблицы", "excel", "open", "", F.EXCEL_EXPORT, F.EXCEL_IMPORT_LISTING, F.RECONCILE, F.RECREATE_ITEMS), _b("💲 Цены и скидки", "price", "open", "", F.EDIT_ITEMS)),
        (_b("📊 Аналитика карточек", "items", "analytics", "", F.ITEMS_LIST),
         _b("🧠 Рекомендации", "items", "recommendations", "", F.ITEMS_LIST)),
        (_b("📉 Конкуренты", "competitors", "open", "", F.COMPETITOR_PRICES),),
        (_b("⭐ Избранное", "items", "favorites", "", F.ITEMS_LIST),
         _b("🏷️ Категории и теги", "items", "organized", "", F.ITEMS_LIST)),
    )),
    "listing": Hub(
        "🛒 Выставление товаров\n"
        "Создавайте товары прямо в Telegram: выберите карточку, задайте число копий и период. Excel нужен для сложных случаев и нескольких правил.", (
            (_b("📚 Каталог Playerok: поиск и категории", "listing", "catalog", "", F.EXCEL_IMPORT_LISTING),),
            (_b("📝 Выставить один товар", "listing", "wizard", "", F.EXCEL_IMPORT_LISTING),),
            (_b("📋 Дублировать товар", "listing", "copy", "", F.EXCEL_IMPORT_LISTING),),
            (_b("▶️ Продолжить черновик", "listing", "resume", "", F.EXCEL_IMPORT_LISTING),),
            (_b("➕ Новый черновик", "listing", "new", "", F.EXCEL_IMPORT_LISTING),),
            (_b("📄 Массовые правила из Excel", "listing", "rules_template", "", F.EXCEL_IMPORT_LISTING),),
            (_b("📋 Мои правила", "listing", "rules_status", "", F.EXCEL_IMPORT_LISTING),),
            (_b("🔗 Шаблон по ссылке или ID", "listing", "from", "", F.EXCEL_IMPORT_LISTING),),
            (_b("📄 Расширенный Excel", "excel", "open", "", F.EXCEL_EXPORT, F.EXCEL_IMPORT_LISTING, F.RECONCILE, F.RECREATE_ITEMS),),
        )),
    "competitors": Hub("📉 Конкуренты\n"
                       "Добавьте публичную карточку Playerok. Бот проверяет цену раз в 15 минут и сообщает об изменении на 5% и больше.", (
        (_b("➕ Добавить конкурента", "watch", "add", "", F.COMPETITOR_PRICES),),
        (_b("📋 Мои наблюдения", "watch", "list", "", F.COMPETITOR_PRICES),),
    )),
    "excel": Hub(
        "📄 Excel: товары и таблицы\n"
        "Экспорт выгружает таблицу в чат, сверка сравнивает её с Playerok и ничего не меняет. Импорт и правка сначала показывают предпросмотр, запись начинается только после подтверждения.", (
            (_b("⬇️ Все товары", "excel", "export", "ALL", F.EXCEL_EXPORT),
             _b("🟢 Активные", "excel", "export", "APPROVED", F.EXCEL_EXPORT)),
            (_b("💰 Проданные", "excel", "export", "SOLD", F.EXCEL_EXPORT),
             _b("⌛ Истёкшие", "excel", "export", "EXPIRED", F.EXCEL_EXPORT)),
            (_b("📝 Черновики", "excel", "export", "DRAFT", F.EXCEL_EXPORT),
             _b("⏳ Ожидают проверки", "excel", "export", "PENDING_APPROVAL", F.EXCEL_EXPORT)),
            (_b("🛠 На проверке изменений", "excel", "export", "PENDING_MODERATION", F.EXCEL_EXPORT),
             _b("🚫 Отклонённые", "excel", "export", "DECLINED", F.EXCEL_EXPORT)),
            (_b("⛔ Заблокированные", "excel", "export", "BLOCKED", F.EXCEL_EXPORT),
             _b("🔎 Сверка с Playerok", "excel", "reconcile", "", F.RECONCILE)),
            (_b("⬆️ Шаблон для импорта", "excel", "tpl_new", "", F.EXCEL_IMPORT_LISTING),
             _b("🔁 Пересоздать из Excel", "recreate", "tpl", "", F.RECREATE_ITEMS)),
            (_b("✏️ Правка из Excel", "excel", "edit_select", "", F.EDIT_ITEMS),
             _b("🧩 Шаблон из моей карточки", "excel", "hint", "import_from", F.EXCEL_IMPORT_LISTING)),
            (_b("🔢 Серия товаров по расписанию", "excel", "tpl_rules", "", F.EXCEL_IMPORT_LISTING),
             _b("📋 Мои правила", "excel", "rules_status", "", F.EXCEL_IMPORT_LISTING)),
            (_b("💰 Сделки за месяц", "excel", "sales_export", "month_ALL", F.PROFIT),
             _b("🗓 Сделки за неделю", "excel", "sales_export", "week_ALL", F.PROFIT)),
            (_b("✅ Подтверждённые", "excel", "sales_export", "month_CONFIRMED", F.PROFIT),
             _b("↩️ Возвраты", "excel", "sales_export", "month_ROLLED_BACK", F.PROFIT)),
        )),
    "price": Hub("💲 Цены и скидки\n"
                 "Разовое или постепенное снижение цены. Цена читается с Playerok, а перед записью бот показывает предпросмотр.", (
        (_b("🕓 Очередь изменений", "price", "queue", "", F.EDIT_ITEMS),),
        (_b("✏️ Изменить цену", "price", "dlg", "price", F.EDIT_ITEMS),),
        (_b("🏷 Разовая скидка", "price", "sale", "", F.EDIT_ITEMS),),
        (_b_all("⏱ Настроить автоскидку", "price", "discount", "", F.EDIT_ITEMS, F.AUTOMATION_REPEAT),),
        (_b_all("📋 Мои скидки", "price", "discounts", "", F.EDIT_ITEMS, F.AUTOMATION_REPEAT),),
    )),
    "profit": Hub("💰 Прибыль\n"
                  "Выручка, себестоимость, комиссии и сумма к получению. Отчёт строится по подтверждённым продажам.", (
        (_b("📈 Отчёт за месяц", "profit", "report", "", F.PROFIT), _b("🧾 Продажи и себестоимость", "profit", "sales", "", F.PROFIT)),
        (_b("🏦 Комиссии и вывод", "profit", "fees", "", F.PROFIT), _b("💵 Общая себестоимость", "profit", "dlg", "costdef", F.PROFIT)),
    )),
    "recreate": Hub("🔁 Пересоздание\n"
                    "Бот берёт карточки, у которых по расчётной модели осталось не больше заданного числа дней (30 дней с даты одобрения — это оценка, а не гарантия истечения). Сначала покажет предпросмотр, а старую карточку удалит только после проверки новой.", (
        tuple(_b(f"🔍 За {n} дн.", "recreate", "scan", str(n), F.RECREATE_ITEMS) for n in (1, 5, 10, 15)),
        (_b("📄 Шаблон из Excel", "recreate", "tpl", "", F.RECREATE_ITEMS),),
        (_b("🔄 Повторить неудачные", "recreate", "retry", "", F.RECREATE_ITEMS),),
        (_b("⚠️ Закрыть неизвестную операцию", "recreate", "dlg", "recreate_ack", F.RECREATE_ITEMS),),
        (_b("⏳ Порог до окончания", "recreate", "dlg", "age", F.RECREATE_ITEMS), _b("🗓 Автопересоздание", "recreate", "auto", "", F.RECREATE_ITEMS)),
    )),
    "auto": Hub("🤖 Автоматизации\n"
                "Автоответы, автовыдача, проверка статуса и задачи по расписанию. Автоподтверждение приостановлено.", (
        (_b("💬 Автоответы", "auto", "replies", "", F.AUTOREPLY), _b("📦 Автовыдача", "auto", "delivery", "", F.AUTO_DELIVERY)),
        (_b("⏱ Задачи по расписанию", "auto", "tasks", "", F.AUTOMATION_REPEAT), _b("✅ Проверка статуса", "auto", "hint", "autoconfirm", F.AUTO_CONFIRM)),
    )),
    "conn": Hub("🔗 Подключение\n"
                "Статус и безопасное подключение к аккаунту Playerok. Пароль не сохраняется, код из письма живёт только до входа.", (
        (_b("ℹ️ Статус", "conn", "status"), _b("🔌 Подключить", "conn", "connect")),
        (_b("👥 Аккаунты", "acc", "list"),),
        (_b("⛔ Отключить", "disc"),),
    )),
    "disc": Hub("⛔ Отключить аккаунт Playerok?\n"
                "Уведомления и автоматизации по нему перестанут работать. Подключить аккаунт можно снова в любой момент.", (
        (_b("✅ Да, отключить", "conn", "disconnect"), _b("↩️ Нет", "conn")),
    )),
    "settings": Hub("⚙️ Аккаунт и настройки\n"
                    "Уведомления, часовой пояс, дайджест, профиль и подписка.", (
        (_b("🔔 Уведомления", "settings", "nt"), _b("🕒 Часовой пояс", "settings", "tz")),
        (_b("☀️ Дайджест", "settings", "digest"), _b("👤 Профиль", "settings", "profile")),
        (_b("📜 Подписка", "settings", "status"), _b("🔑 Ввести ключ", MAIN, "activate")),
    )),
    "admin": Hub("👑 Админ\n"
                 "Лицензии, коды доступа, пользователи и обращения. Раздел доступен только владельцу сервиса.", (
        (_b("🎫 Коды", "admin", "licenses"), _b("📊 Сводка", "admin", "stats")),
        (_b("➕ Создать коды", "admin", "generate"), _b("👥 Найти пользователя", "admin", "user")),
        (_b("💬 Обратная связь", "admin", "feedback"),),
        (_b("🚪 Воронка входа и ключей", "admin", "funnel"),),
    )),
    "feedback": Hub("💬 Обратная связь\n"
                    "Жалоба, предложение или просто замечание — обращение сохранится у владельца сервиса. Ответ не обязателен.", (
        (_b("🚩 Жалоба", "feedback", "send", "complaint"), _b("💡 Предложить функцию", "feedback", "send", "suggestion")),
        (_b("✍️ Другое сообщение", "feedback", "send", "other"),),
    )),
}

MAIN_ROWS: tuple[tuple[Btn, ...], ...] = (
    (_b("📊 Статистика", "stats", "open", "", F.SALES_STATS), _b("💰 Прибыль", "profit", "open", "", F.PROFIT)),
    (_b("📦 Мои товары", "items", "open", "", F.ITEMS_LIST), _b("♻️ Истёкшие", "relist", "open", "", F.RELIST_EXPIRED)),
    (_b("🛒 Выставление товаров", "listing", "open", "", F.EXCEL_IMPORT_LISTING),
     _b("🔁 Пересоздание", "recreate", "open", "", F.RECREATE_ITEMS)),
    (_b("🤖 Автоматизации", "auto", "open", "", F.AUTOREPLY, F.AUTO_DELIVERY, F.AUTOMATION_REPEAT, F.AUTO_CONFIRM),),
    (_b("🛡 Состояние операций", "operations", "open", "", F.OPERATIONS_HEALTH),),
    (_b("🔗 Подключение", "conn"), _b("⚙️ Аккаунт и настройки", "settings")),
)

PARENT = {"stats": MAIN, "profit": MAIN, "items": MAIN, "listing": MAIN, "relist": MAIN, "recreate": MAIN, "auto": MAIN, "conn": MAIN,
          "settings": MAIN, "admin": MAIN, "help": MAIN, "feedback": MAIN, "operations": MAIN,
          "excel": "items", "price": "items", "disc": "conn", "acc": "conn", "competitors": "items", "watch": "competitors"}

HINTS = {
    "edit": "✏️ Изменить товар\nСкопируйте полный ID из раздела «📋 Список товаров».\n/edit_item ID name|price|description ЗНАЧЕНИЕ\nПоля: name — название, price — цена, description — описание.\nПример: /edit_item abc123 price 250",
    "bulk": "🧰 Массовое изменение (до 50 карточек)\n/bulk_edit ID1,ID2 FIELD VALUE\nСначала предпросмотр, затем подтверждение.",
    "reconcile": "🔎 Сверка\nСкачайте товары нужного статуса в Excel, нажмите «Сверка с Playerok» и отправьте файл следующим сообщением. Бот сравнит только выбранный статус и ничего не меняет на площадке. Режим действует 15 минут.",
    "import_from": "📄 Шаблон из существующей карточки\nВ разделе «🛒 Выставление товаров» нажмите «Шаблон по ссылке или ID» и отправьте ссылку вида https://playerok.com/products/ID-название либо короткий ID.\nБот подставит ID категории, способ получения и доступные опции.\nДва JSON-поля: «Опции» и «Данные товара». Если категория не требует их, оставьте [] (пустой массив). Примеры — на листе «Примеры JSON».",
    "price_set": "✏️ Изменить цену\nСкопируйте полный ID из раздела «📋 Список товаров».\n/price_set ID ЦЕНА",
    "discount": "🏷 Автоматическая скидка\nВ меню «Цены и скидки» выберите «Настроить автоскидку»: товар, шаг снижения в процентах, интервал в часах и минимальную цену.\nКоманда: /discount_add ID % ЧАСОВ МИН",
    "cost": "💵 Себестоимость: «🧾 Продажи и себестоимость» → нажмите продажу → число.",
    "commission": "🏦 Комиссии: «🏦 Комиссии и вывод» в разделе «Прибыль».",
    "autoconfirm": "✅ Автоподтверждение приостановлено. «Автоматизации» → «Проверка статуса вкл/выкл». Завершайте выполненные заказы вручную в Playerok.",
    "notify": "🔔 Уведомления\n/notify sales on|off — новые продажи с кнопками подтверждения и возврата.\n"
               "/notify messages on|off — сообщения покупателей с кнопкой ответа.\n"
               "Ответ проверяется через подключённый аккаунт Playerok.",
    "tz": "🕒 Часовой пояс\n/timezone Europe/Moscow",
    "activate": "🔑 Нажмите «Активировать подписку», затем отправьте ключ следующим сообщением. Ключ будет удалён после проверки.",
    "generate": "🎫 Создать коды\n/generate ТАРИФ ДНЕЙ КОЛИЧЕСТВО\nПример: /generate PRO 30 5",
    "block": "👥 Доступ\n/block ID или /unblock ID",
}


def _p(section: str, action: str = "open", arg: str = "") -> str:
    return MenuCb(section=section, action=action, arg=arg).pack()


def _visible(btn: Btn, allowed: frozenset[F]) -> bool:
    return (not btn.any_of or any(f in allowed for f in btn.any_of)) and all(f in allowed for f in btn.all_of)


def _rows(rows, allowed) -> list[list[InlineKeyboardButton]]:
    out = [[InlineKeyboardButton(**button_visuals(
                b.text, style=("success" if b.action in {"export", "tpl_new", "tpl_rules"} else None)),
                callback_data=_p(b.section, b.action, b.arg))
            for b in row if _visible(b, allowed)] for row in rows]
    return [r for r in out if r]


def nav_rows(parent: str) -> list[list[InlineKeyboardButton]]:
    """«Назад» + «Главное меню»; в разделах первого уровня «Назад» совпадает с главным меню — одна кнопка."""
    home = InlineKeyboardButton(**button_visuals("🏠 Главное меню", style="primary"), callback_data=_p(MAIN))
    if parent in ("", MAIN):
        return [[home]]
    back = InlineKeyboardButton(**button_visuals("⬅️ Назад", style="primary"), callback_data=_p(parent))
    return [[back, home]]


def nav_markup(parent: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=nav_rows(parent))


def hub_markup(key: str, allowed: frozenset[F]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=_rows(HUBS[key].rows, allowed) + nav_rows(PARENT.get(key, MAIN)))


def main_markup(allowed: frozenset[F], *, has_plan: bool, is_owner: bool, mini_app_url: str = "") -> InlineKeyboardMarkup:
    if is_owner:
        rows = _rows(MAIN_ROWS, allowed) + [[InlineKeyboardButton(
            **button_visuals("👑 Админ", style="primary"), callback_data=_p("admin"))]]
    elif has_plan:
        rows = _rows(MAIN_ROWS, allowed)
    else:
        rows = [[InlineKeyboardButton(**button_visuals("🔑 Активировать подписку", style="success"),
                                       callback_data=_p(MAIN, "activate"))]]
    if mini_app_url:
        rows.insert(0, [InlineKeyboardButton(text="📱 Открыть приложение", web_app=WebAppInfo(url=mini_app_url))])
    rows.append([InlineKeyboardButton(**button_visuals("❓ Помощь", style="primary"),
                                      callback_data=_p("help"))])
    rows.append([InlineKeyboardButton(**button_visuals("💬 Обратная связь", style="primary"),
                                      callback_data=_p("feedback"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reply_markup(menu: tuple[tuple[str, str], ...], parent: str) -> InlineKeyboardMarkup:
    """Кнопки ответа сервиса. copy:<text> создаёт кнопку копирования ровно одного значения."""
    rows: list[list[InlineKeyboardButton]] = []
    for label, value in menu:
        if value.startswith("copy:"):
            rows.append([InlineKeyboardButton(
                **button_visuals(label, style="primary"),
                copy_text=CopyTextButton(text=value[5:]),
            )])
        else:
            rows.append([InlineKeyboardButton(**button_visuals(label), callback_data=value)])
    return InlineKeyboardMarkup(inline_keyboard=rows + nav_rows(parent))


def legacy_parent(key: str) -> str:
    """Куда ведёт «Назад» для старых callback_data из Reply.menu."""
    for prefix, parent in (("items_", "items"), ("products", "items"), ("bulk_", "items")):
        if key.startswith(prefix):
            return parent
    return MAIN
