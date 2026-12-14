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
    "items": Hub("📦 ТОВАРЫ\n━━━━━━━━━━━━━━━━━━\nКарточки, дубли, цены и таблицы. Полный ID можно скопировать из списка.", (
        (_b("📋 Список", "items", "list", "", F.ITEMS_LIST), _b("🔎 Дубли", "items", "dups", "", F.RECONCILE)),
        (_b("✏️ Изменить", "items", "dlg", "edit", F.EDIT_ITEMS), _b("🧰 Массово", "items", "dlg", "bulk", F.BULK_MANAGE)),
        (_b("📄 Excel", "excel", "open", "", F.EXCEL_EXPORT, F.EXCEL_IMPORT_LISTING, F.RECONCILE, F.RECREATE_ITEMS), _b("💲 Цены", "price", "open", "", F.EDIT_ITEMS)),
        (_b("📊 Аналитика карточек", "items", "analytics", "", F.ITEMS_LIST),
         _b("🧠 Рекомендации", "items", "recommendations", "", F.ITEMS_LIST)),
        (_b("📉 Цены конкурентов", "competitors", "open", "", F.COMPETITOR_PRICES),),
        (_b("⭐ Избранное", "items", "favorites", "", F.ITEMS_LIST),
         _b("🏷️ Категории и теги", "items", "organized", "", F.ITEMS_LIST)),
    )),
    "listing": Hub(
        "🛒 ВЫСТАВЛЕНИЕ ТОВАРОВ\n━━━━━━━━━━━━━━━━━━\n"
        "Создавайте товары прямо в Telegram: выберите свою карточку, задайте число копий и период. Excel оставлен для сложных вариантов и нескольких разных правил.", (
            (_b("📚 Каталог Playerok · поиск и категории", "listing", "catalog", "", F.EXCEL_IMPORT_LISTING),),
            (_b("📝 Выставить одиночный товар", "listing", "wizard", "", F.EXCEL_IMPORT_LISTING),),
            (_b("📋 Дублировать товар (одна / много копий)", "listing", "copy", "", F.EXCEL_IMPORT_LISTING),),
            (_b("▶️ Продолжить сохранённый черновик", "listing", "resume", "", F.EXCEL_IMPORT_LISTING),),
            (_b("➕ Новый черновик", "listing", "new", "", F.EXCEL_IMPORT_LISTING),),
            (_b("📄 Массовые правила из Excel", "listing", "rules_template", "", F.EXCEL_IMPORT_LISTING),),
            (_b("📋 Мои правила выставления", "listing", "rules_status", "", F.EXCEL_IMPORT_LISTING),),
            (_b("🔗 Шаблон по ссылке или ID", "listing", "from", "", F.EXCEL_IMPORT_LISTING),),
            (_b("📄 Расширенный Excel", "excel", "open", "", F.EXCEL_EXPORT, F.EXCEL_IMPORT_LISTING, F.RECONCILE, F.RECREATE_ITEMS),),
        )),
    "competitors": Hub("📉 МОНИТОРИНГ ЦЕН КОНКУРЕНТОВ\n━━━━━━━━━━━━━━━━━━\nДобавьте публичную карточку Playerok. Бот проверяет цену раз в 15 минут и уведомляет при изменении на 5% или больше.", (
        (_b("➕ Добавить карточку конкурента", "watch", "add", "", F.COMPETITOR_PRICES),),
        (_b("📋 Мои наблюдения", "watch", "list", "", F.COMPETITOR_PRICES),),
    )),
    "excel": Hub(
        "📄 EXCEL · ТОВАРЫ И ТАБЛИЦЫ\n━━━━━━━━━━━━━━━━━━\n"
        "⬇️ Экспорт — выберите статус и получите .xlsx-файл в чат. Во время работы видны этапы и время.\n"
        "🔎 Сверка сравнивает файл с той же выборкой Playerok и ничего не меняет.\n"
        "⬆️ Импорт и ✏️ правка сначала покажут предпросмотр; запись — только после подтверждения.", (
            (_b("⬇️ Все товары (ALL)", "excel", "export", "ALL", F.EXCEL_EXPORT),
             _b("🟢 Активные (APPROVED)", "excel", "export", "APPROVED", F.EXCEL_EXPORT)),
            (_b("💰 Проданные (SOLD)", "excel", "export", "SOLD", F.EXCEL_EXPORT),
             _b("⌛ Истёкшие (EXPIRED)", "excel", "export", "EXPIRED", F.EXCEL_EXPORT)),
            (_b("📝 Черновики (DRAFT)", "excel", "export", "DRAFT", F.EXCEL_EXPORT),
             _b("⏳ Ожидают проверки", "excel", "export", "PENDING_APPROVAL", F.EXCEL_EXPORT)),
            (_b("🛠 Проверка изменений", "excel", "export", "PENDING_MODERATION", F.EXCEL_EXPORT),
             _b("🚫 Отклонённые", "excel", "export", "DECLINED", F.EXCEL_EXPORT)),
            (_b("⛔ Заблокированные", "excel", "export", "BLOCKED", F.EXCEL_EXPORT),
             _b("🔎 Сверка с Playerok", "excel", "reconcile", "", F.RECONCILE)),
            (_b("⬆️ Импорт новых — шаблон", "excel", "tpl_new", "", F.EXCEL_IMPORT_LISTING),
             _b("🔁 Пересоздать из Excel", "recreate", "tpl", "", F.RECREATE_ITEMS)),
            (_b("✏️ Правка из Excel", "excel", "edit_select", "", F.EDIT_ITEMS),
             _b("🧩 Шаблон из моей карточки", "excel", "hint", "import_from", F.EXCEL_IMPORT_LISTING)),
            (_b("🔢 N товаров / по расписанию", "excel", "tpl_rules", "", F.EXCEL_IMPORT_LISTING),
             _b("📋 Мои правила", "excel", "rules_status", "", F.EXCEL_IMPORT_LISTING)),
            (_b("💰 Сделки за месяц", "excel", "sales_export", "month_ALL", F.PROFIT),
             _b("🗓 Сделки за неделю", "excel", "sales_export", "week_ALL", F.PROFIT)),
            (_b("✅ Подтверждённые", "excel", "sales_export", "month_CONFIRMED", F.PROFIT),
             _b("↩️ Возвраты", "excel", "sales_export", "month_ROLLED_BACK", F.PROFIT)),
        )),
    "price": Hub("💲 ЦЕНЫ И СКИДКИ\n━━━━━━━━━━━━━━━━━━\nРазовая или постепенная скидка. Цена читается с Playerok; снижение подтверждается отдельно.", (
        (_b("🕓 Очередь изменений", "price", "queue", "", F.EDIT_ITEMS),),
        (_b("✏️ Изменить цену", "price", "dlg", "price", F.EDIT_ITEMS),),
        (_b("🏷 Разовая скидка", "price", "sale", "", F.EDIT_ITEMS),),
        (_b_all("⏱ Настроить автоскидку", "price", "discount", "", F.EDIT_ITEMS, F.AUTOMATION_REPEAT),),
        (_b_all("📋 Мои скидки", "price", "discounts", "", F.EDIT_ITEMS, F.AUTOMATION_REPEAT),),
    )),
    "profit": Hub("💰 ПРИБЫЛЬ\n━━━━━━━━━━━━━━━━━━\nВыручка, себестоимость, комиссии и сумма к получению.", (
        (_b("📈 Отчёт за месяц", "profit", "report", "", F.PROFIT), _b("🧾 Продажи и себестоимость", "profit", "sales", "", F.PROFIT)),
        (_b("🏦 Комиссии и вывод", "profit", "fees", "", F.PROFIT), _b("💵 Общая себестоимость", "profit", "dlg", "costdef", F.PROFIT)),
    )),
    "recreate": Hub("🔁 ПЕРЕСОЗДАНИЕ · ULTRA\n━━━━━━━━━━━━━━━━━━\n"
                    "Выберите карточки, у которых ориентировочно осталось не больше заданного числа дней\n"
                    "(расчётная модель: 30 дней от approvalDate, не гарантия даты EXPIRED).\n"
                    "Сначала предпросмотр. Старая карточка удаляется только после проверки новой.", (
        tuple(_b(f"🔍 {n}", "recreate", "scan", str(n), F.RECREATE_ITEMS) for n in (1, 5, 10, 15)),
        (_b("📄 Из Excel (шаблон)", "recreate", "tpl", "", F.RECREATE_ITEMS),),
        (_b("🔄 Повторить неудачные", "recreate", "retry", "", F.RECREATE_ITEMS),),
        (_b("⚠️ Закрыть неизвестную операцию", "recreate", "dlg", "recreate_ack", F.RECREATE_ITEMS),),
        (_b("⏳ До окончания (1–29 дн.)", "recreate", "dlg", "age", F.RECREATE_ITEMS), _b("🗓 Авто-режим", "recreate", "auto", "", F.RECREATE_ITEMS)),
    )),
    "auto": Hub("🤖 АВТОМАТИЗАЦИЯ\n━━━━━━━━━━━━━━━━━━\nНастройте автоответы, автовыдачу и задачи по расписанию.", (
        (_b("💬 Автоответы", "auto", "replies", "", F.AUTOREPLY), _b("📦 Автовыдача", "auto", "delivery", "", F.AUTO_DELIVERY)),
        (_b("⏱ Задачи", "auto", "tasks", "", F.AUTOMATION_REPEAT), _b("✅ Автоподтверждение", "auto", "hint", "autoconfirm", F.AUTO_CONFIRM)),
    )),
    "conn": Hub("🔗 ПОДКЛЮЧЕНИЕ PLAYEROK\n━━━━━━━━━━━━━━━━━━\nУправление безопасным подключением к вашему аккаунту.", (
        (_b("ℹ️ Статус", "conn", "status"), _b("🔌 Подключить", "conn", "connect")),
        (_b("👥 Аккаунты", "acc", "list"),),
        (_b("⛔ Отключить", "disc"),),
    )),
    "disc": Hub("⛔ Отключить аккаунт Playerok?\nУведомления и автоматизации перестанут работать.", (
        (_b("✅ Да, отключить", "conn", "disconnect"), _b("↩️ Нет", "conn")),
    )),
    "settings": Hub("⚙️ НАСТРОЙКИ\n━━━━━━━━━━━━━━━━━━\nУведомления, часовой пояс, дайджест и профиль.", (
        (_b("🔔 Уведомления", "settings", "nt"), _b("🕒 Часовой пояс", "settings", "tz")),
        (_b("☀️ Дайджест", "settings", "digest"), _b("👤 Профиль", "settings", "profile")),
        (_b("📜 Подписка", "settings", "status"), _b("🔑 Ввести ключ", MAIN, "activate")),
    )),
    "admin": Hub("👑 АДМИН-ПАНЕЛЬ\n━━━━━━━━━━━━━━━━━━\nУправление лицензиями и доступом.", (
        (_b("🎫 Коды", "admin", "licenses"), _b("📊 Сводка", "admin", "stats")),
        (_b("➕ Создать коды", "admin", "generate"), _b("👥 Найти пользователя", "admin", "user")),
        (_b("💬 Обратная связь", "admin", "feedback"),),
        (_b("🚪 Воронка входа и ключей", "admin", "funnel"),),
    )),
    "feedback": Hub("💬 ОБРАТНАЯ СВЯЗЬ\n━━━━━━━━━━━━━━━━━━\nМожно отправить жалобу, предложение по новой функции или любое замечание. Ответ не обязателен — обращение сохранится у владельца сервиса.", (
        (_b("🚩 Жалоба", "feedback", "send", "complaint"), _b("💡 Предложить функцию", "feedback", "send", "suggestion")),
        (_b("✍️ Другое сообщение", "feedback", "send", "other"),),
    )),
}

MAIN_ROWS: tuple[tuple[Btn, ...], ...] = (
    (_b("📊 Статистика", "stats", "open", "", F.SALES_STATS), _b("💰 Прибыль", "profit", "open", "", F.PROFIT)),
    (_b("📦 Товары", "items", "open", "", F.ITEMS_LIST), _b("♻️ EXPIRED", "relist", "open", "", F.RELIST_EXPIRED)),
    (_b("🛒 Выставление товаров", "listing", "open", "", F.EXCEL_IMPORT_LISTING),
     _b("🔁 Пересоздание", "recreate", "open", "", F.RECREATE_ITEMS)),
    (_b("🤖 Автоматизация", "auto", "open", "", F.AUTOREPLY, F.AUTO_DELIVERY, F.AUTOMATION_REPEAT, F.AUTO_CONFIRM),),
    (_b("🛡 Состояние операций", "operations", "open", "", F.OPERATIONS_HEALTH),),
    (_b("🔗 Подключение", "conn"), _b("⚙️ Настройки", "settings")),
)

PARENT = {"stats": MAIN, "profit": MAIN, "items": MAIN, "listing": MAIN, "relist": MAIN, "recreate": MAIN, "auto": MAIN, "conn": MAIN,
          "settings": MAIN, "admin": MAIN, "help": MAIN, "feedback": MAIN, "operations": MAIN,
          "excel": "items", "price": "items", "disc": "conn", "acc": "conn", "competitors": "items", "watch": "competitors"}

HINTS = {
    "edit": "✏️ Изменить карточку\nСкопируйте полный 🆔 из раздела «📋 Список».\n/edit_item ID name|price|description ЗНАЧЕНИЕ\nПример: /edit_item abc123 price 250",
    "bulk": "🧰 Массовое изменение (до 50 карточек)\n/bulk_edit ID1,ID2 FIELD VALUE\nСначала предпросмотр, затем подтверждение.",
    "reconcile": "🔎 Сверка\nСкачайте товары нужного статуса в Excel, нажмите «Сверка с Playerok» и отправьте файл следующим сообщением. Бот сравнит только выбранный статус и ничего не меняет на площадке. Режим действует 15 минут.",
    "import_from": "📄 Шаблон из существующей карточки\nВ разделе «🛒 Выставление товаров» нажмите «Шаблон по ссылке или ID» и отправьте ссылку вида https://playerok.com/products/ID-название либо короткий ID.\nБот подставит ID категории, способ получения и доступные опции.\nДва JSON-поля: «Опции» и «Данные товара». Если категория не требует их, оставьте [] (пустой массив). Примеры — на листе «Примеры JSON».",
    "price_set": "✏️ Изменить цену\nСкопируйте полный 🆔 из раздела «📋 Список».\n/price_set ID ЦЕНА",
    "discount": "🏷 Автоматическая скидка\nВыберите «Настроить автоскидку» в меню «Цены и скидки». Выберите активный товар, шаг снижения в процентах, интервал в часах и минимальную цену.\nКоманда: /discount_add ID % ЧАСОВ МИН",
    "cost": "💵 Себестоимость: «🧾 Продажи и себестоимость» → нажмите продажу → число.",
    "commission": "🏦 Комиссии: «🏦 Комиссии и вывод» в разделе «Прибыль».",
    "autoconfirm": "✅ Автоподтверждение: 🤖 Автоматизация → «Автоподтверждение вкл/выкл».",
    "notify": "🔔 Уведомления\n/notify sales on|off — новые продажи с кнопками подтверждения/возврата.\n"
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
        rows.insert(0, [InlineKeyboardButton(text="🚀 Открыть Cyber Panel", web_app=WebAppInfo(url=mini_app_url))])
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
