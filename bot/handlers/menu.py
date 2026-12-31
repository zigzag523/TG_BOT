"""Меню: экран редактируется на месте. Новое сообщение — только для файлов и итога долгой операции.

Права проверяет сервис (PermissionService.authorize внутри каждого метода); видимость кнопок — только UI.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message)

from bot.handlers.ephemeral import clear_prompts, forget_prompts, remember_prompt
from bot.keyboards import (HINTS, HUBS, MAIN, PARENT, MenuCb, hub_markup, main_markup, nav_markup, nav_rows, reply_markup)
from bot.service import GENERIC_ERROR, BotService, Reply
from bot.telegram_style import answer_document, answer_text, button_visuals, custom_emoji_entities, edit_text

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")

HELP_INDEX = "❓ Помощь\nВыберите тему. Все команды есть в меню (/start) — запоминать их не нужно."
HELP_TOPICS: dict[str, tuple[str, str]] = {
    "start": ("🚀 С чего начать",
              "1. Откройте Mini App → «Аккаунт и настройки» и укажите API-ключ Playerok (plk_…) или отправьте /connect и пришлите ключ в этот чат. Сообщение с ключом бот удалит сам.\n"
              "2. После подключения бот несколько минут загружает историю сделок — статистика заполнится автоматически.\n"
              "3. Дальше всё кнопками: «Статистика», «Прибыль», «Мои товары», «Автоматизации».\n"
              "Если кнопка не реагирует или устарела — откройте меню заново командой /start."),
    "stats": ("📊 Как читать статистику",
              "• «Продано» — сделки, которые покупатель подтвердил. Период (1, 7 или 30 дней) считается по дате подтверждения.\n"
              "• «Оплачено, ждёт подтверждения» — покупатель заплатил, но ещё не принял товар. Это текущее состояние, оно не зависит от периода; "
              "деньги придут после подтверждения.\n"
              "• Возвраты и неудачные сделки считаются отдельно и в выручку не входят.\n"
              "• Баланс: «Можно вывести сейчас» — что доступно к выводу; «Придёт позже» — деньги, которые ещё удерживаются до подтверждения покупателем.\n"
              "• Это выручка, а не прибыль. Прибыль — в разделе «💰 Прибыль»."),
    "profit": ("💰 Прибыль и комиссии",
               "Прибыль = цена − комиссия Playerok − себестоимость.\n"
               "• Себестоимость: «🧾 Продажи и себестоимость» → нажмите продажу → пришлите число. ID вводить не нужно; "
               "кнопка «📌 Для всех продаж этого товара» запомнит сумму для остальных продаж и будущих.\n"
               "• Комиссия продажи — 10% или 20% в зависимости от товара. Значение по умолчанию задаётся в «🏦 Комиссии и вывод», "
               "для отдельного товара — /commission ID 10|20.\n"
               "• Комиссия вывода зависит от карты и страны: введите свой процент, и бот покажет, сколько придёт на карту."),
    "auto": ("🤖 Автоответы и автовыдача",
             "Всё включается в разделе «🤖 Автоматизации» — кнопками вкл/выкл.\n"
             "• Автоответы: правило — фраза в сообщении покупателя → ваш ответ. Добавить: «➕ Добавить правило».\n"
             "• Автовыдача: «📦 Автовыдача» → «➕ Новый шаблон» → ID товара → текст выдачи. "
             "После оплаты бот отправит его покупателю; текст хранится в зашифрованном виде.\n"
             "• Проверка статуса: автоматическое изменение статуса приостановлено до проверки прав. Завершайте фактически выполненные заказы вручную в Playerok; получение подтверждает покупатель.\n"
             "Если пункта нет в меню — он не входит в ваш тариф."),
    "items": ("📦 Мои товары и Excel",
              "📋 Список товаров — карточки, цена, статус и полный ID под названием.\n"
              "🔎 Дубли и совпадения — отдельные группы: сильные совпадения по логину и возможные по названию и цене.\n"
              "📄 Excel — выгрузка, сверка, импорт и правка таблиц; во время долгих операций виден прогресс.\n"
              "💲 Цены и скидки — очередь изменений и временные скидки. Перед записью бот показывает предпросмотр."),
    "recreate": ("🔁 Пересоздание и истёкшие",
                 "♻️ «Истёкшие» — повторная публикация просроченных карточек.\n"
                 "• «Пересоздание» создаёт копию старой одобренной карточки и удаляет старую только после проверки новой. "
                 "Выберите, сколько карточек взять; сначала будет предпросмотр.\n"
                 "• «Порог до окончания» — за сколько дней до истечения начинать пересоздание (1–29).\n"
                 "• «Автопересоздание» — то же самое по расписанию и понемногу; при любой ошибке останавливается. "
                 "Включайте после одного успешного ручного пересоздания.\n"
                 "• «Исход неизвестен» — Playerok не ответил. Проверьте черновики на сайте и нажмите «Повторить неудачные»."),
    "operations": ("🛡 Состояние операций",
                   "/start → «🛡 Состояние операций» показывает очереди, незавершённые действия и ошибки за сутки. "
                   "«📜 Журнал событий» выводит только тип действия и результат — без технических деталей и секретов. "
                   "Сводка локальная и не заменяет проверку актуального статуса на Playerok."),
    "fix": ("🛠 Если что-то не работает",
            "• Статистика пустая — дождитесь загрузки истории (сверху будет отметка). Если она загружена частично, показатели могут быть неполными, пока синхронизация не завершится.\n"
            "• Ошибка 429 — Playerok ограничил частоту запросов, подождите минуту.\n"
            "• «Доступ отклонён» — если старый API-ключ отозван/изменён, удалите его в Playerok (Settings → API), затем подключите новый: «🔗 Подключение» → «Подключить». Старый ключ в боте заменится.\n"
            "• Кнопка устарела — откройте меню заново командой /start."),
}


def help_markup() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(**button_visuals(title, style="primary"),
                                  callback_data=MenuCb(section="help", action="topic", arg=key).pack())]
            for key, (title, _text) in HELP_TOPICS.items()]
    return InlineKeyboardMarkup(inline_keyboard=rows + nav_rows(MAIN))


HELP = HELP_INDEX
Run = Callable[[BotService, int, str], Awaitable[Reply]]

def _sales_export(s: BotService, telegram_id: int, arg: str, progress=None) -> Awaitable[Reply]:
    # CallbackData uses ':' as its field separator, so arg itself must not contain it.
    # '_' keeps the period/status pair inside the single arg field.
    raw = arg or "month_ALL"
    kind, separator, status = raw.partition("_")
    if not separator:  # Backward compatibility for callbacks created by older builds.
        kind, _, status = raw.partition(":")
    return s.excel_sales_export(telegram_id, kind or "month", status or "ALL", progress=progress)


async def _auto_reply_delete(service: BotService, telegram_id: int, arg: str) -> Reply:
    result = await service.auto_reply_remove(telegram_id, arg)
    return await service.auto_reply_list(telegram_id, result.text)


async def _delivery_delete(service: BotService, telegram_id: int, arg: str) -> Reply:
    result = await service.customer_delivery_remove(telegram_id, arg)
    return await service.customer_delivery_list(telegram_id, result.text)


async def _automation_change(service: BotService, telegram_id: int, arg: str, *, enabled: bool | None = None) -> Reply:
    result = (await service.automation_delete(telegram_id, arg) if enabled is None
              else await service.automation_toggle(telegram_id, arg, enabled))
    return await service.automation_list(telegram_id, result.text)


async def _price_cancel(service: BotService, telegram_id: int, arg: str) -> Reply:
    result = await service.price_cancel(telegram_id, arg)
    refreshed = await service.price_queue_list(telegram_id)
    return Reply(result.text + ("\n\n" if refreshed.text else "") + refreshed.text, refreshed.menu)


async def _admin_user_flag(service: BotService, telegram_id: int, arg: str, *, blocked: bool) -> Reply:
    changed = await asyncio.to_thread(service.set_blocked, telegram_id, arg, blocked)
    refreshed = await asyncio.to_thread(service.owner_user, telegram_id, arg)
    return Reply(changed.text + "\n\n" + refreshed.text, refreshed.menu)


RUN: dict[tuple[str, str], Run] = {
    ("operations", "open"): lambda s, t, a: s.operations_status(t),
    ("operations", "logs"): lambda s, t, a: s.operations_history(t),
    ("operations", "diagnose"): lambda s, t, a: s.operations_diagnose(t, a),
    ("stats", "open"): lambda s, t, a: s.callback_async(t, "stats"),
    ("stats", "toggle"): lambda s, t, a: asyncio.to_thread(s.stats_toggle, t),
    ("profit", "report"): lambda s, t, a: s.callback_async(t, "profit"),
    ("profit", "sales"): lambda s, t, a: s.profit_sales_async(t),
    ("profit", "fees"): lambda s, t, a: asyncio.to_thread(s.commission_menu, t),
    ("profit", "fee"): lambda s, t, a: asyncio.to_thread(s.fee_set, t, a),
    ("profit", "cost_deal"): lambda s, t, a: asyncio.to_thread(s.cost_deal_start, t, a),
    ("profit", "cost_item"): lambda s, t, a: asyncio.to_thread(s.cost_item_apply, t, a),
    ("auto", "open"): lambda s, t, a: s.auto_hub(t),
    ("auto", "replies"): lambda s, t, a: s.auto_reply_list(t),
    ("auto", "ar_del"): _auto_reply_delete,
    ("auto", "cd_del"): _delivery_delete,
    ("auto", "task_on"): lambda s, t, a: _automation_change(s, t, a, enabled=True),
    ("auto", "task_off"): lambda s, t, a: _automation_change(s, t, a, enabled=False),
    ("auto", "task_del"): lambda s, t, a: _automation_change(s, t, a),
    ("auto", "tg_ar"): lambda s, t, a: s.auto_toggle(t, "ar"),
    ("auto", "tg_pr"): lambda s, t, a: s.auto_toggle(t, "pr"),
    ("auto", "tg_ac"): lambda s, t, a: s.auto_toggle(t, "ac"),
    ("auto", "dlg"): lambda s, t, a: s.dialog_start(t, a),
    ("auto", "cd_tg"): lambda s, t, a: s.customer_delivery_flip(t, a),
    ("recreate", "auto_new"): lambda s, t, a: s.recreate_auto_action(t, "new", a),
    ("recreate", "auto_tg"): lambda s, t, a: s.recreate_auto_action(t, "tg"),
    ("recreate", "auto_del"): lambda s, t, a: s.recreate_auto_action(t, "del"),
    ("recreate", "auto_free"): lambda s, t, a: s.recreate_auto_action(t, "free"),
    ("items", "list"): lambda s, t, a: s.callback_async(t, "products"),
    ("items", "dups"): lambda s, t, a: s.duplicates_report(t),
    ("items", "analytics"): lambda s, t, a: s.items_analytics(t),
    ("items", "recommendations"): lambda s, t, a: s.items_recommendations(t),
    ("items", "favorites"): lambda s, t, a: asyncio.to_thread(s.items_favorites, t),
    ("items", "organized"): lambda s, t, a: asyncio.to_thread(s.items_organized, t),
    ("items", "fav"): lambda s, t, a: s.item_favorite_toggle(t, a),
    ("items", "org"): lambda s, t, a: asyncio.to_thread(s.item_organize_start, t, a),
    ("listing", "catalog"): lambda s, t, a: s.listing_catalog_start(t),
    ("listing", "catalog_popular"): lambda s, t, a: asyncio.to_thread(s.listing_catalog_popular, t),
    ("listing", "catalog_popular_pick"): lambda s, t, a: s.listing_catalog_popular_pick(t, a),
    ("listing", "catalog_search"): lambda s, t, a: asyncio.to_thread(s.listing_catalog_search_start, t),
    ("listing", "catalog_page"): lambda s, t, a: s.listing_catalog_page(t, a or "next"),
    ("listing", "catalog_game"): lambda s, t, a: s.listing_catalog_game(t, a),
    ("listing", "catalog_category"): lambda s, t, a: s.listing_catalog_category(t, a),
    ("listing", "catalog_cat_back"): lambda s, t, a: asyncio.to_thread(s.listing_catalog_category_back, t),
    ("listing", "catalog_option"): lambda s, t, a: asyncio.to_thread(s.listing_catalog_option, t, a),
    ("listing", "catalog_obtaining"): lambda s, t, a: s.listing_catalog_obtaining(t, a),
    ("listing", "wizard"): lambda s, t, a: s.listing_start(t),
    ("listing", "copy"): lambda s, t, a: s.listing_copy_start(t),
    ("listing", "copy_pick"): lambda s, t, a: s.listing_copy_pick(t, a),
    ("listing", "copy_page"): lambda s, t, a: s.listing_copy_page(t),
    ("listing", "copy_manual"): lambda s, t, a: s.listing_copy_manual(t),
    ("listing", "copy_one"): lambda s, t, a: s.listing_copy_one(t),
    ("listing", "copy_bulk"): lambda s, t, a: s.listing_copy_bulk_start(t),
    ("listing", "bulk_interval"): lambda s, t, a: s.listing_bulk_interval(t, a),
    ("listing", "bulk_publish"): lambda s, t, a: s.listing_bulk_publish(t, a),
    ("listing", "bulk_keep_sale"): lambda s, t, a: s.listing_bulk_keep_sale(t, a),
    ("listing", "bulk_confirm"): lambda s, t, a: s.listing_bulk_confirm(t),
    ("listing", "rules_template"): lambda s, t, a: s.rules_write_template(t),
    ("listing", "rules_status"): lambda s, t, a: s.rules_status(t),
    ("listing", "rules_stop"): lambda s, t, a: s.rules_control(t, "stop", a),
    ("listing", "rules_resume"): lambda s, t, a: s.rules_control(t, "resume", a),
    ("listing", "rules_delete"): lambda s, t, a: s.rules_control(t, "delete", a),
    ("listing", "rules_log"): lambda s, t, a: s.rules_log(t),
    ("listing", "new"): lambda s, t, a: s.listing_start(t, new=True),
    ("listing", "resume"): lambda s, t, a: s.listing_resume(t),
    ("listing", "photos_done"): lambda s, t, a: s.listing_photos_done(t),
    ("listing", "photos"): lambda s, t, a: s.listing_photos_more(t),
    ("listing", "confirm"): lambda s, t, a: s.listing_confirm(t),
    ("listing", "publish"): lambda s, t, a: s.listing_confirm(t, publish=True),
    ("listing", "force_confirm"): lambda s, t, a: s.listing_confirm(t, force_duplicate=True),
    ("listing", "force_publish"): lambda s, t, a: s.listing_confirm(t, force_duplicate=True, publish=True),
    ("listing", "cancel"): lambda s, t, a: s.listing_cancel(t),
    ("watch", "add"): lambda s, t, a: asyncio.to_thread(s.competitor_watch_start, t),
    ("watch", "list"): lambda s, t, a: asyncio.to_thread(s.competitor_watch_list, t),
    ("watch", "history"): lambda s, t, a: asyncio.to_thread(s.competitor_watch_history, t, a),
    ("watch", "toggle"): lambda s, t, a: asyncio.to_thread(s.competitor_watch_toggle, t, a),
    ("watch", "remove"): lambda s, t, a: asyncio.to_thread(s.competitor_watch_remove, t, a),
    ("price", "queue"): lambda s, t, a: s.price_queue_list(t),
    ("price", "cancel"): _price_cancel,
    ("price", "sale"): lambda s, t, a: s.price_sale_start(t),
    ("price", "sale_pick"): lambda s, t, a: s.price_sale_pick(t, a),
    ("price", "sale_page"): lambda s, t, a: s.price_sale_page(t),
    ("price", "sale_apply"): lambda s, t, a: s.price_sale_apply(t),
    ("price", "discount"): lambda s, t, a: s.discount_start(t),
    ("price", "discount_pick"): lambda s, t, a: s.discount_pick(t, a),
    ("price", "discount_page"): lambda s, t, a: s.discount_page(t),
    ("price", "discounts"): lambda s, t, a: s.discount_list(t),
    ("price", "discount_delete"): lambda s, t, a: s.discount_delete(t, a),
    ("relist", "open"): lambda s, t, a: s.relist_preview(t),
    ("excel", "export"): lambda s, t, a: s.excel_export(t, a or "ALL"),
    ("excel", "tpl_new"): lambda s, t, a: s.excel_write_template(t, recreate=False),
    ("excel", "tpl_rules"): lambda s, t, a: s.rules_write_template(t),
    ("excel", "rules_status"): lambda s, t, a: s.rules_status(t),
    ("excel", "reconcile"): lambda s, t, a: s.excel_select_reconcile(t),
    ("excel", "edit_select"): lambda s, t, a: s.excel_select_edit(t),
    ("excel", "upload_cancel"): lambda s, t, a: s.excel_upload_cancel(t),
    ("excel", "confirm"): lambda s, t, a: s.excel_write_confirm(t, a),
    ("excel", "cancel"): lambda s, t, a: s.excel_write_cancel(t, a),
    ("excel", "edit_confirm"): lambda s, t, a: s.excel_write_confirm(t, a),
    ("excel", "edit_cancel"): lambda s, t, a: s.excel_write_cancel(t, a),
    ("excel", "sales_export"): _sales_export,
    ("recreate", "scan"): lambda s, t, a: s.recreate_old_preview(t, a or 1),
    ("recreate", "cancel"): lambda s, t, a: asyncio.to_thread(s.recreate_old_cancel, t),
    ("recreate", "stop"): lambda s, t, a: asyncio.to_thread(s.recreate_old_stop, t),
    ("recreate", "retry"): lambda s, t, a: s.recreate_retry(t),
    ("recreate", "ack_confirm"): lambda s, t, a: s.recreate_ack_dialog_confirm(t),
    ("recreate", "auto"): lambda s, t, a: s.recreate_auto_status(t),
    ("items", "dlg"): lambda s, t, a: s.dialog_start(t, a),
    ("price", "dlg"): lambda s, t, a: s.dialog_start(t, a),
    ("profit", "dlg"): lambda s, t, a: s.dialog_start(t, a),
    ("recreate", "dlg"): lambda s, t, a: s.dialog_start(t, a),
    ("dlg", "pick"): lambda s, t, a: s.dialog_input(t, a),
    ("dlg", "cancel"): lambda s, t, a: asyncio.to_thread(s.dialog_cancel, t),
    ("settings", "digest"): lambda s, t, a: s.digest_set(t, ""),
    ("settings", "digest_set"): lambda s, t, a: s.digest_set(t, a),
    ("recreate", "tpl"): lambda s, t, a: s.excel_write_template(t, recreate=True),
    ("auto", "replies"): lambda s, t, a: s.auto_reply_list(t),
    ("auto", "delivery"): lambda s, t, a: s.customer_delivery_list(t),
    ("auto", "tasks"): lambda s, t, a: s.automation_list(t),
    ("conn", "status"): lambda s, t, a: asyncio.to_thread(s.connect_status, t),
    ("team", "accept"): lambda s, t, a: asyncio.to_thread(s.team_invite_respond, t, a, True),
    ("team", "decline"): lambda s, t, a: asyncio.to_thread(s.team_invite_respond, t, a, False),
    ("acc", "list"): lambda s, t, a: asyncio.to_thread(s.accounts, t),
    ("acc", "switch"): lambda s, t, a: asyncio.to_thread(s.account_switch, t, a),
    ("acc", "off"): lambda s, t, a: asyncio.to_thread(s.account_off_ask, t, a),
    ("acc", "off_ok"): lambda s, t, a: s.account_off(t, a),
    ("conn", "connect"): lambda s, t, a: asyncio.to_thread(s.connect_begin, t),
    ("conn", "disconnect"): lambda s, t, a: s.disconnect(t),
    ("settings", "profile"): lambda s, t, a: asyncio.to_thread(s.profile, t),
    ("settings", "read_all"): lambda s, t, a: s.mark_all_read(t),
    ("settings", "online"): lambda s, t, a: asyncio.to_thread(s.online_toggle, t),
    ("settings", "nt"): lambda s, t, a: asyncio.to_thread(s.notify_screen, t, a),
    ("settings", "tz"): lambda s, t, a: asyncio.to_thread(s.timezone_screen, t, ""),
    ("settings", "tz_set"): lambda s, t, a: asyncio.to_thread(s.timezone_screen, t, a),
    ("settings", "status"): lambda s, t, a: asyncio.to_thread(s.status, t),
    ("admin", "licenses"): lambda s, t, a: asyncio.to_thread(s.owner_licenses, t),
    ("admin", "stats"): lambda s, t, a: asyncio.to_thread(s.owner_stats, t),
    ("admin", "feedback"): lambda s, t, a: asyncio.to_thread(s.owner_feedback_list, t),
    ("admin", "funnel"): lambda s, t, a: asyncio.to_thread(s.owner_activation_funnel, t),
    ("admin", "generate"): lambda s, t, a: s.owner_dialog_start(t, "generate"),
    ("admin", "user"): lambda s, t, a: s.owner_dialog_start(t, "user"),
    ("admin", "block"): lambda s, t, a: _admin_user_flag(s, t, a, blocked=True),
    ("admin", "unblock"): lambda s, t, a: _admin_user_flag(s, t, a, blocked=False),
    ("admin", "features"): lambda s, t, a: asyncio.to_thread(s.owner_features, t, a),
    ("admin", "extend"): lambda s, t, a: s.owner_dialog_start(t, "extend", a),
    ("admin", "setplan"): lambda s, t, a: s.owner_dialog_start(t, "setplan", a),
    ("feedback", "send"): lambda s, t, a: asyncio.to_thread(s.feedback_start, t, a),
    ("main", "activate"): lambda s, t, a: asyncio.to_thread(s.license_activation_start, t),
    ("listing", "template"): lambda s, t, a: s.excel_write_template(t, recreate=False),
    ("listing", "single"): lambda s, t, a: s.excel_write_template(t, recreate=False, single=True),
    ("listing", "from"): lambda s, t, a: asyncio.to_thread(s.listing_from_start, t),
}
TICK_EVERY = 4.0          # обновление прогресса не чаще одного раза в четыре секунды
ACTIVITY_FRAMES = ("🔄", "⏳", "✨", "⌛")
TITLES = {("profit", "sales"): "Загружаю продажи", ("recreate", "retry"): "Повторяю публикации",
          ("items", "list"): "Читаю список товаров", ("items", "dups"): "Ищу дубли",
          ("relist", "open"): "Ищу просроченные товары", ("excel", "reconcile"): "Сверяю товары",
          ("settings", "digest_set"): "Собираю дайджест", ("settings", "read_all"): "Отмечаю чаты прочитанными", ("recreate", "auto"): "Проверяю расписание",
          ("excel", "confirm"): "Записываю изменения на Playerok", ("excel", "edit_confirm"): "Записываю изменения на Playerok"}


async def track_reply(
    msg: Message,
    title: str,
    operation: Callable[[Callable[[str], Awaitable[None]]], Awaitable[Reply]],
    markup: InlineKeyboardMarkup | None = None,
) -> Reply:
    """Запускает операцию и показывает прогресс/секунды; operation может присылать этапы через callback."""
    started, latest = time.monotonic(), title
    update_lock = asyncio.Lock()

    async def render(text: str) -> None:
        elapsed = int(time.monotonic() - started)
        counters = re.findall(r"(\d+)\s*(?:из|/)\s*~?(\d+)", text)
        if counters and int(counters[-1][1]) > 0:
            done, total = map(int, counters[-1])
            filled = min(10, max(0, round(10 * done / total)))
        else:
            filled = min(10, max(1, elapsed // int(TICK_EVERY) + 1))
        bar = "▰" * filled + "▱" * (10 - filled)
        frame = ACTIVITY_FRAMES[(elapsed // int(TICK_EVERY)) % len(ACTIVITY_FRAMES)]
        try:
            await edit_text(msg, f"{frame} {text}\n{bar}  {elapsed} с"[:4000], reply_markup=markup)
        except Exception:  # noqa: BLE001 — обновление статуса не должно ломать саму операцию
            pass

    async def progress(text: str) -> None:
        nonlocal latest
        latest = str(text)
        async with update_lock:
            await render(latest)

    # Показываем отклик сразу, чтобы нажатие не выглядело как «ничего не произошло».
    async with update_lock:
        await render(latest)
    task = asyncio.create_task(operation(progress))
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=TICK_EVERY)
            if done:
                return task.result()
            async with update_lock:
                await render(latest)
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise


async def _ticker(msg: Message, title: str, awaitable: Awaitable[Reply], markup: InlineKeyboardMarkup | None = None) -> Reply:
    async def operation(_progress: Callable[[str], Awaitable[None]]) -> Reply:
        return await awaitable
    return await track_reply(msg, title, operation, markup)


def _safe_error_location(error: BaseException) -> str:
    """Точки traceback без текста исключения, email, OTP, токенов и локальных переменных."""
    import traceback
    frames = traceback.extract_tb(error.__traceback__)
    return " <- ".join(f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}:{frame.name}"
                       for frame in frames[-8:]) or "no-traceback"


async def _guard(awaitable: Awaitable[Reply], *, operation: str = "menu") -> Reply:
    try:
        return await awaitable
    except Exception as error:   # noqa: BLE001 — наружу только нейтральный текст
        log.error("menu operation failed operation=%s exception=%s traceback=%s",
                  operation, type(error).__name__, _safe_error_location(error))
        if operation == "conn.connect":
            return Reply(f"{GENERIC_ERROR}\nКод диагностики: MENU_CONNECT_{type(error).__name__}")
        return Reply(GENERIC_ERROR)


async def safe_edit(msg: Message, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await edit_text(msg, text[:4000], reply_markup=markup)
    except TelegramBadRequest as error:
        if "message is not modified" in str(error):
            return
        await answer_text(msg, text[:4000], reply_markup=markup)   # старое сообщение не редактируется (удалено/устарело)


async def show_reply(call: CallbackQuery, reply: Reply, parent: str) -> None:
    msg = call.message
    if not isinstance(msg, Message):
        return
    if reply.document is not None:    # файл — только новым сообщением; прогресс не оставляем навсегда
        document = BufferedInputFile(reply.document, filename=reply.document_name)
        await answer_document(msg, document, caption=reply.text, reply_markup=reply_markup(reply.menu, parent))
        await safe_edit(msg, "✅ Файл отправлен сообщением выше.", nav_markup(parent))
        return
    if reply.photo is not None:       # фото предпросмотра отправляем отдельным сообщением с кнопками
        photo = (BufferedInputFile(reply.photo, filename=reply.photo_name)
                 if isinstance(reply.photo, bytes) else reply.photo)
        try:
            await msg.answer_photo(
                photo, caption=reply.text[:1024],
                reply_markup=reply_markup(reply.menu, parent),
            )
            await safe_edit(msg, "👆 Предпросмотр товара отправлен сообщением выше.", nav_markup(parent))
            return
        except Exception as error:    # noqa: BLE001 — если Telegram не загрузил фото, оставляем текстовый предпросмотр
            log.warning("listing preview photo send failed: %s", type(error).__name__)
    await safe_edit(msg, reply.text, markup=reply_markup(reply.menu, parent))


async def main_screen(service: BotService, telegram_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    st = await asyncio.to_thread(service.ui_state, telegram_id)
    if st.blocked:
        return "🚫 Доступ заблокирован. Обратитесь к владельцу сервиса.", None
    profile = (
        "👑 Режим владельца сервиса" if st.is_owner
        else f"✅ Доступ активен · тариф {st.plan}" if st.plan
        else "🔒 Подписка не активирована"
    )
    head = (
        "⚡ Playerok Assistant · Обзор\n"
        "Товары, продажи, автоматизации и настройки — в одном меню.\n\n"
        f"{profile}\n\n"
        "Выберите раздел ниже: в каждом есть подсказка, что он делает и что произойдёт."
    )
    return head, main_markup(st.allowed, has_plan=st.plan is not None, is_owner=st.is_owner,
                             mini_app_url=getattr(service, "mini_app_url", service.config.mini_app_url))


def back_for(cb: MenuCb) -> str:
    if cb.action != "open" and cb.section in HUBS:
        return cb.section
    return PARENT.get(cb.section, MAIN)


@router.message(CommandStart())
async def start(message: Message, service: BotService) -> None:
    """Отвечает сразу, затем превращает служебное сообщение в главное меню."""
    if not message.from_user:
        return
    uid, chat_id = message.from_user.id, message.chat.id
    log.info("start_received user_id=%s chat_id=%s", uid, chat_id)

    # Мгновенный видимый ответ доказывает, что команда дошла до обработчика.
    ack = None
    try:
        ack = await message.bot.send_message(chat_id, "⏳ Открываю меню…")
        log.info("start_ack_sent message_id=%s", ack.message_id)
    except Exception as error:  # noqa: BLE001
        log.exception("start_ack_failed: %s", type(error).__name__)

    try:
        service.dialog_cancel(uid)
    except Exception as error:  # noqa: BLE001
        log.warning("start_dialog_cancel: %s", type(error).__name__)
    try:
        await clear_prompts(uid)
    except Exception as error:  # noqa: BLE001
        log.warning("start_clear_prompts: %s", type(error).__name__)

    try:
        text, markup = await main_screen(service, uid)
    except Exception as error:  # noqa: BLE001
        log.exception("start_main_screen_failed: %s", type(error).__name__)
        text, markup = ("⚠️ Не удалось загрузить меню. Попробуйте /start ещё раз или обратитесь к владельцу бота.", None)

    sent = None
    if ack is not None:
        try:
            sent = await message.bot.edit_message_text(
                chat_id=chat_id, message_id=ack.message_id, text=text,
                reply_markup=markup,
            )
            # edit_message_text returns Message on success in aiogram.
            if not isinstance(sent, Message):
                sent = ack
        except Exception as error:  # noqa: BLE001 — если редактирование не сработало, отправляем отдельное меню
            log.warning("start_ack_edit_failed: %s", type(error).__name__)

    if sent is None:
        try:
            sent = await message.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        except Exception as error:  # noqa: BLE001 — без клавиатуры/форматирования остаётся шанс отправить текст
            log.exception("start_menu_send_with_markup_failed: %s", type(error).__name__)
            try:
                sent = await message.bot.send_message(chat_id=chat_id, text="⚠️ Меню не загрузилось. Ошибка отправки Telegram; проверьте токен и доступ бота к чату.")
            except Exception as final_error:  # noqa: BLE001
                log.exception("start_menu_send_failed: %s", type(final_error).__name__)
                return

    try:
        await asyncio.to_thread(service.save_menu_panel, uid, chat_id, sent.message_id)
    except Exception as error:  # noqa: BLE001
        log.warning("start_panel_save: %s", type(error).__name__)
    log.info("start_menu_sent message_id=%s keyboard=%s", sent.message_id, bool(markup))


@router.message(Command("help"))
async def help_(message: Message) -> None:
    await answer_text(message, HELP_INDEX, reply_markup=help_markup())


@router.message(Command("admin"))
async def admin(message: Message, service: BotService) -> None:
    if not message.from_user:
        return
    st = await asyncio.to_thread(service.ui_state, message.from_user.id)
    if not st.is_owner:
        await answer_text(message, "🚫 Команда доступна только владельцу.", reply_markup=nav_markup(MAIN))
        return
    await answer_text(message, HUBS["admin"].text, reply_markup=hub_markup("admin", st.allowed))


async def _recreate_confirm(call: CallbackQuery, service: BotService) -> None:
    msg = call.message
    stop = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        **button_visuals("⏹ Остановить", style="danger"),
        callback_data=MenuCb(section="recreate", action="stop").pack())]])
    await safe_edit(msg, "⏳ Пересоздание запущено. Это может занять много минут, итог пришлю отдельным сообщением.", stop)
    reply = await _ticker(msg, "Пересоздание идёт, итог пришлю отдельным сообщением", _guard(service.recreate_old_confirm(call.from_user.id)), stop)
    await answer_text(msg, reply.text[:4000], reply_markup=nav_markup("recreate"))     # итог долгой операции — новое сообщение
    await safe_edit(msg, "ℹ️ Итог — в сообщении ниже.", nav_markup("recreate"))


@router.callback_query(MenuCb.filter())
async def on_menu(call: CallbackQuery, callback_data: MenuCb, service: BotService) -> None:
    try:
        await call.answer()
    except TelegramBadRequest:     # «query is too old» — кнопка нажата давно; экран всё равно отрисуем
        pass
    msg = call.message
    if not isinstance(msg, Message):
        return
    cb, tg = callback_data, call.from_user.id
    try:
        await asyncio.to_thread(service.save_menu_panel, tg, msg.chat.id, msg.message_id)
    except Exception as error:  # noqa: BLE001 — экран можно использовать и без сохранённой ссылки
        log.debug("menu_panel_save: %s", type(error).__name__)
    key = (cb.section, cb.action)
    if key == ("conn", "connect"):
        log.info("account connect callback routed user_id=%s", tg)
    if key == ("recreate", "confirm"):
        await _recreate_confirm(call, service)
    elif key in RUN:
        if key == ("conn", "connect"):
            await clear_prompts(tg)
        if key == ("recreate", "scan"):
            result = await track_reply(
                msg, TITLES.get(key, "Сканирую карточки"),
                lambda progress: _guard(service.recreate_old_preview(tg, cb.arg or 1, progress=progress)),
            )
        elif key == ("excel", "export"):
            result = await track_reply(
                msg, TITLES.get(key, "Выгружаю товары"),
                lambda progress: _guard(service.excel_export(tg, cb.arg or "ALL", progress=progress)),
            )
        elif key == ("items", "dups"):
            result = await track_reply(
                msg, TITLES.get(key, "Ищу дубли"),
                lambda progress: _guard(service.duplicates_report(tg, progress=progress)),
            )
        elif key == ("excel", "sales_export"):
            result = await track_reply(
                msg, "Собираю финансовый Excel",
                lambda progress: _guard(_sales_export(service, tg, cb.arg, progress)),
            )
        elif key in (("excel", "confirm"), ("excel", "edit_confirm")):
            result = await track_reply(
                msg, TITLES.get(key, "Обрабатываю Excel"),
                lambda progress: _guard(service.excel_write_confirm(tg, cb.arg, progress=progress)),
            )
        else:
            result = await _ticker(
                msg, TITLES.get(key, "Выполняю операцию"),
                _guard(RUN[key](service, tg, cb.arg), operation=f"{cb.section}.{cb.action}"),
            )
        await show_reply(call, result, back_for(cb))
        if cb.section == "dlg" and cb.action == "cancel":
            forget_prompts(tg)                            # экран остаётся на месте, исчезает только режим ввода
        elif await asyncio.to_thread(service.awaiting_input, tg) or service.dialog_active(tg):
            if not service.dialog_uses_menu_panel(tg):
                remember_prompt(tg, msg)                 # временные подсказки удаляются после следующего ввода
    elif cb.action == "hint" and cb.arg in HINTS:
        await safe_edit(msg, HINTS[cb.arg], nav_markup(back_for(cb)))
    elif cb.section == "help" and cb.action == "topic" and cb.arg in HELP_TOPICS:
        await safe_edit(msg, HELP_TOPICS[cb.arg][1], nav_markup("help"))
    elif cb.section == "help":
        await safe_edit(msg, HELP_INDEX, help_markup())
    elif cb.action == "open" and cb.section == MAIN:
        text, markup = await main_screen(service, tg)
        await safe_edit(msg, text, markup)
    elif cb.action == "open" and cb.section in HUBS:
        st = await asyncio.to_thread(service.ui_state, tg)
        await safe_edit(msg, HUBS[cb.section].text, hub_markup(cb.section, st.allowed))
    else:
        await safe_edit(msg, "Кнопка устарела. Откройте меню заново командой /start.", nav_markup(MAIN))
