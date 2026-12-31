"""Тонкая обвязка aiogram 3: вся логика и проверки прав — в bot/service.py.

НЕ ПРОВЕРЕНО в песочнице (aiogram там не установить): компилируется, но запуск проверяется у вас.
Идентификатор пользователя берётся только из message.from_user.id / call.from_user.id.
"""
from __future__ import annotations

import asyncio
import logging
from io import BytesIO

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           Message)

from bot.handlers.ephemeral import clear_prompts, delete_quietly, remember_prompt, schedule_delete
from bot.handlers.menu import main_screen, show_reply, track_reply
from bot.keyboards import BuyerActionCb, HUBS, MAIN, hub_markup, legacy_parent, nav_markup, reply_markup
from bot.service import GENERIC_ERROR, BotService, Reply
from bot.telegram_style import answer_document, answer_text, button_visuals, custom_emoji_entities, edit_text

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == "private")                  # только личные чаты
router.callback_query.filter(F.message.chat.type == "private")


def _markup(reply: Reply) -> InlineKeyboardMarkup | None:
    return reply_markup(reply.menu, MAIN)                         # у каждого ответа есть «🏠 Главное меню»


async def _run(func, *args) -> Reply:
    """Синхронную логику (SQLite) выполняем в потоке; наружу — только нейтральный текст ошибки."""
    try:
        return await asyncio.to_thread(func, *args)
    except Exception as error:   # noqa: BLE001
        name = getattr(func, "__name__", "handler")
        log.error("%s failed (%s)", name, type(error).__name__, exc_info=True)
        if name == "connect_begin":
            return Reply(f"{GENERIC_ERROR}\nКод диагностики: COMMAND_CONNECT_{type(error).__name__}")
        return Reply(GENERIC_ERROR)


async def _send(message: Message, reply: Reply) -> Message:
    if reply.document is not None:
        document = BufferedInputFile(reply.document, filename=reply.document_name)
        return await answer_document(message, document, caption=reply.text, reply_markup=_markup(reply))
    if reply.photo is not None:
        photo = BufferedInputFile(reply.photo, filename=reply.photo_name) if isinstance(reply.photo, bytes) else reply.photo
        try:
            return await message.answer_photo(photo, caption=reply.text[:1024], reply_markup=_markup(reply))
        except Exception as error:  # noqa: BLE001 — предпросмотр не должен блокировать текст и кнопки
            log.warning("listing preview photo send failed: %s", type(error).__name__)
    return await answer_text(message, reply.text, reply_markup=_markup(reply))


async def _tracked_reply(message: Message, title: str, operation) -> Reply:
    """Для slash-команд: показывает полосу и секунды, если работа длится больше четырёх секунд."""
    status = await answer_text(message, f"⏳ {title}…")
    try:
        return await track_reply(status, title, operation)
    finally:
        await _delete_quietly(status)


_delete_quietly = delete_quietly


@router.message(Command("activate"))
async def activate(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    if not command.args:
        reply = await _run(service.license_activation_start, message.from_user.id)
        sent = await _send(message, reply)
        if service.dialog_active(message.from_user.id):
            remember_prompt(message.from_user.id, sent)
        return
    reply = await _run(service.activate, message.from_user.id, command.args.strip())
    if reply.delete_source:
        await _delete_quietly(message)                           # код не должен оставаться в истории чата
    await _send(message, reply)


@router.message(Command("status"))
async def status(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await _run(service.status, message.from_user.id))


@router.message(Command("operation_log", "oplog"))
async def operations_log(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.operations_history(message.from_user.id))


@router.message(Command("health", "operations"))
async def operations_health(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.operations_status(message.from_user.id))


@router.message(Command("profile"))
async def profile(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await _run(service.profile, message.from_user.id))


@router.message(Command("emoji_ids"))
async def emoji_ids(message: Message) -> None:
    """Show Telegram custom-emoji IDs contained in the command message."""
    raw = message.text or ""
    aliases = {
        "🎁": "TG_EMOJI_GIFT_ID",
        "🔥": "TG_EMOJI_FIRE_ID",
        "⚡": "TG_EMOJI_LIGHTNING_ID",
        "🎟️": "TG_EMOJI_TICKET_ID",
    }
    found: list[str] = []
    for entity in message.entities or []:
        if entity.type != "custom_emoji" or not entity.custom_emoji_id:
            continue
        encoded = raw.encode("utf-16-le")
        token = encoded[entity.offset * 2:(entity.offset + entity.length) * 2].decode("utf-16-le", errors="replace")
        env_name = aliases.get(token, "TG_EMOJI_CUSTOM_ID")
        found.append(f"{env_name}={entity.custom_emoji_id}")

    if not found:
        await answer_text(
            message,
            "Не вижу анимированных эмодзи Telegram в сообщении. Отправьте /emoji_ids и вставьте после команды "
            "анимированные эмодзи из своего набора. У обычных эмодзи ID нет.",
        )
        return
    await answer_text(message, "ID анимированных эмодзи:\n" + "\n".join(found))


@router.message(Command("demo"))
async def demo(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        reset = (command.args or "").strip().lower() == "reset"
        await _send(message, await _run(service.demo, message.from_user.id, reset))


@router.message(Command("smoke_notice"))
async def smoke_notice(message: Message, service: BotService) -> None:
    """Explicit synthetic WebView test; the service verifies its capability."""
    from bot.notification_buttons import notification_deal_button

    if not message.from_user:
        return
    try:
        target = await service.smoke_notice_target(message.from_user.id)
        if target:
            button = notification_deal_button("Открыть тестовую сделку", target[0], target[1], True)
            if button:
                await answer_text(message, "Синтетическая сделка: только просмотр, без Playerok.",
                                  reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]))
                return
    except Exception as error:
        log.debug("smoke notification unavailable: %s", type(error).__name__)
    await answer_text(message, "Команда доступна только владельцу изолированного тестового бота после готовности HTTPS Mini App.")


@router.message(Command("disconnect"))
async def disconnect(message: Message, service: BotService) -> None:
    if not message.from_user:
        return
    try:
        reply = await service.disconnect(message.from_user.id)
    except Exception as error:   # noqa: BLE001
        log.error("disconnect: %s", type(error).__name__)
        reply = Reply(GENERIC_ERROR)
    await _send(message, reply)


@router.message(Command("generate"))
async def generate(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    args = (command.args or "").split()
    if not 1 <= len(args) <= 3:
        await answer_text(message, "Формат: /generate ТАРИФ ДНЕЙ КОЛИЧЕСТВО\nПример: /generate PRO 30 5")
        return
    await _send(message, await _run(service.generate, message.from_user.id, *args))


@router.message(Command("block", "unblock"))
async def block(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    await _send(message, await _run(service.set_blocked, message.from_user.id, (command.args or "").strip(),
                                    command.command == "block"))


@router.callback_query(BuyerActionCb.filter())
async def on_buyer_action(call: CallbackQuery, callback_data: BuyerActionCb, service: BotService) -> None:
    """Действия покупателя идут через текущий профиль и повторную проверку прав/статуса."""
    await call.answer()
    telegram_id = call.from_user.id
    ref, action = callback_data.ref, callback_data.action
    if action == "reply":
        await clear_prompts(telegram_id)
        reply = await service.buyer_reply_start(telegram_id, ref)
        if isinstance(call.message, Message):
            sent = await _send(call.message, reply)
            if service.dialog_active(telegram_id):
                remember_prompt(telegram_id, sent)
        return
    if action == "refund":
        await clear_prompts(telegram_id)
        reply = await service.buyer_refund_prepare(telegram_id, ref)
        if isinstance(call.message, Message):
            await edit_text(call.message, reply.text, reply_markup=_markup(reply))
        return
    if action == "cancel":
        if isinstance(call.message, Message):
            await edit_text(call.message, "❌ Возврат отменён. Сделка не изменена.", reply_markup=None)
            schedule_delete(call.message, 8)
        return
    if action == "confirm":
        if isinstance(call.message, Message):
            reply = await _tracked_reply(
                call.message, "Проверяю и подтверждаю сделку",
                lambda progress: service.buyer_confirm(telegram_id, ref, progress=progress),
            )
            await show_reply(call, reply, MAIN)
        return
    if action == "refund_yes":
        if isinstance(call.message, Message):
            reply = await _tracked_reply(
                call.message, "Оформляю возврат",
                lambda progress: service.buyer_refund(telegram_id, ref, progress=progress),
            )
            await show_reply(call, reply, MAIN)
        return
    if isinstance(call.message, Message):
        await edit_text(call.message, "Кнопка устарела. Откройте новое уведомление Playerok.", reply_markup=None)


@router.callback_query(F.data)
async def on_button(call: CallbackQuery, service: BotService) -> None:
    """Старые callback_data из Reply.menu; для долгих действий тоже включаем прогресс."""
    await call.answer()
    data = call.data or ""
    if data == "relist_stop":
        reply = await asyncio.to_thread(service.relist_stop, call.from_user.id)
        if isinstance(call.message, Message):
            await answer_text(call.message, reply.text)
        return
    title = ("Перевыставляю карточки" if data.startswith("relist_go") else
             "Применяю массовые изменения" if data.startswith("bulk_go") else
             "Обновляю товары" if data.startswith("items_") else "Выполняю операцию")
    try:
        # Старые инлайн-клавиатуры могли содержать укороченные MenuCb без пустого arg.
        # Поддерживаем эти callback до обновления сообщения /accounts пользователем.
        if data == "m:conn:connect":
            log.warning("legacy account-add callback received user_id=%s; routing to connect_begin",
                        call.from_user.id)
            reply = await asyncio.to_thread(service.connect_begin, call.from_user.id)
        elif data == "m:acc:list":
            log.warning("legacy account-list callback received user_id=%s; routing to accounts",
                        call.from_user.id)
            reply = await asyncio.to_thread(service.accounts, call.from_user.id)
        elif isinstance(call.message, Message):
            stop_markup = None
            if data == "relist_go":
                stop_markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    **button_visuals("⏹ Остановить", style="danger"), callback_data="relist_stop")]])
            reply = await track_reply(
                call.message, title,
                lambda _progress: service.callback_async(call.from_user.id, data),
                markup=stop_markup,
            )
        else:
            reply = await service.callback_async(call.from_user.id, data)
    except Exception as error:   # noqa: BLE001
        log.error("callback: %s", type(error).__name__)
        reply = Reply(GENERIC_ERROR)
    await show_reply(call, reply, legacy_parent(data))


@router.message(Command("connect", "reauth"))
async def connect(message: Message, service: BotService) -> None:
    if message.from_user:
        await clear_prompts(message.from_user.id)
        sent = await _send(message, await asyncio.to_thread(service.connect_begin, message.from_user.id, replace_active=message.text.split("@")[0].split()[0] == "/reauth"))
        if service.awaiting_input(message.from_user.id):
            remember_prompt(message.from_user.id, sent)          # подсказка «введите API-ключ» уйдёт после ввода


@router.message(Command("cancel"))
async def cancel(message: Message, service: BotService) -> None:
    if message.from_user:
        await clear_prompts(message.from_user.id)
        sent = await _send(message, await service.cancel(message.from_user.id))
        schedule_delete(sent, 8)
        await _delete_quietly(message)                             # и саму команду /cancel


@router.message(F.photo)
async def listing_photo(message: Message, service: BotService) -> None:
    """Сохраняет изображение только в активный шаг фотографий товара; входящее сообщение удаляется."""
    if not message.from_user or not service.listing_active(message.from_user.id):
        return
    uid = message.from_user.id
    try:
        file_info = await message.bot.get_file(message.photo[-1].file_id)
        if not file_info.file_path:
            raise RuntimeError("telegram_file_path_missing")
        buffer = BytesIO()
        await message.bot.download_file(file_info.file_path, destination=buffer)
        reply = await service.listing_add_photo(uid, buffer.getvalue())
    except Exception as error:  # noqa: BLE001
        log.warning("listing_photo_download: %s", type(error).__name__)
        reply = Reply("Не удалось прочитать фотографию. Попробуйте отправить её ещё раз как фото, не как файл.")
    await _delete_quietly(message)
    panel = await asyncio.to_thread(service.get_menu_panel, uid)
    if panel:
        try:
            from bot.telegram_style import custom_emoji_entities
            entities = custom_emoji_entities(reply.text)
            await message.bot.edit_message_text(
                chat_id=panel[0], message_id=panel[1], text=reply.text[:4000],
                reply_markup=_markup(reply), entities=entities or None,
            )
            return
        except Exception as error:  # noqa: BLE001
            log.debug("listing_photo_panel: %s", type(error).__name__)
    await answer_text(message, reply.text, reply_markup=_markup(reply))


@router.message(F.text & ~F.text.startswith("/"))
async def plain_text(message: Message, service: BotService) -> None:
    """Текст обрабатывается только в активном диалоге или во время подключения."""
    if not message.from_user:
        return
    uid = message.from_user.id
    if not service.awaiting_input(uid):
        if (message.text or "").strip().startswith("plk_"):
            await _delete_quietly(message)
            await answer_text(message, "Откройте Mini App → Аккаунт или начните с /connect.")
            return
        if service.dialog_active(uid):
            persistent_panel = service.dialog_uses_menu_panel(uid)
            keep_input = service.dialog_keeps_input(uid, message.text or "")
            await clear_prompts(uid)
            try:
                if service.dialog_needs_progress(uid) and persistent_panel:
                    async def panel_progress(text: str) -> None:
                        panel_ref = await asyncio.to_thread(service.get_menu_panel, uid)
                        if panel_ref:
                            try:
                                await message.bot.edit_message_text(
                                    chat_id=panel_ref[0], message_id=panel_ref[1],
                                    text=("⏳ " + str(text))[:4000], reply_markup=None,
                                )
                            except Exception:  # noqa: BLE001 — прогресс не должен останавливать операцию
                                pass
                    reply = await service.dialog_input(uid, message.text or "", progress=panel_progress)
                elif service.dialog_needs_progress(uid):
                    reply = await _tracked_reply(
                        message, "Изменяю карточку",
                        lambda progress: service.dialog_input(uid, message.text or "", progress=progress),
                    )
                else:
                    reply = await service.dialog_input(uid, message.text or "")
            except Exception as error:   # noqa: BLE001
                log.error("dialog_input: %s", type(error).__name__)
                reply = Reply(GENERIC_ERROR)
            if not keep_input:
                await _delete_quietly(message)                      # секретный ввод не оставляем в чате
            if persistent_panel:
                panel = await asyncio.to_thread(service.get_menu_panel, uid)
                if reply.document is not None:
                    await _send(message, reply)
                    panel_text, panel_markup = (
                        "✅ Excel-шаблон отправлен сообщением выше. Заполните его и отправьте файл сюда.",
                        nav_markup("listing"),
                    )
                elif reply.text.startswith("✅ Подписка активирована"):
                    home_text, home_markup = await main_screen(service, uid)
                    panel_text, panel_markup = reply.text + "\n\n" + home_text, home_markup
                else:
                    panel_text, panel_markup = reply.text, reply_markup(reply.menu, MAIN)
                if panel:
                    try:
                        entities = custom_emoji_entities(panel_text[:4000])
                        await message.bot.edit_message_text(
                            chat_id=panel[0], message_id=panel[1], text=panel_text[:4000],
                            reply_markup=panel_markup, entities=entities or None,
                        )
                    except Exception as error:  # noqa: BLE001 — при недоступном экране восстановим одну панель
                        if "message is not modified" not in str(error).casefold() and reply.document is None:
                            sent = await answer_text(message, panel_text, reply_markup=panel_markup)
                            await asyncio.to_thread(service.save_menu_panel, uid, message.chat.id, sent.message_id)
                elif reply.document is None:
                    sent = await answer_text(message, panel_text, reply_markup=panel_markup)
                    await asyncio.to_thread(service.save_menu_panel, uid, message.chat.id, sent.message_id)
                return
            sent = await _send(message, reply)
            if service.dialog_active(uid):
                remember_prompt(uid, sent)
            return
        hint = service.not_waiting_hint(uid, message.text or "")
        await _delete_quietly(message)
        sent = await answer_text(
            message, hint.text if hint is not None else "❓ Не понял сообщение. Откройте меню: /start",
            reply_markup=nav_markup(MAIN),
        )
        schedule_delete(sent, 10)
        return

    user_text = message.text or ""
    log.info("Playerok connect input received user_id=%s chars=%s", uid, len(user_text))
    deleted = await _delete_quietly(message)          # удаляем СРАЗУ: в сообщении API-ключ
    await clear_prompts(uid)
    wait = await answer_text(message, "⏳ Проверяю подключение Playerok…")
    try:
        reply = await track_reply(
            wait, "Проверяю подключение Playerok",
            lambda _progress: service.connect_input(uid, user_text),
        )
    except Exception as error:   # noqa: BLE001 — детали исключения могут содержать API-ключ
        import traceback
        frames = traceback.extract_tb(error.__traceback__)
        location = " <- ".join(
            f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}:{frame.name}" for frame in frames[-8:]
        ) or "no-traceback"
        log.error("connect_input handler failed exception=%s traceback=%s", type(error).__name__, location)
        reply = Reply(f"{GENERIC_ERROR}\nКод диагностики: CONNECT_HANDLER_{type(error).__name__}", delete_source=True)
    text = reply.text if deleted else reply.text + "\n\n⚠️ Не удалось удалить ваше сообщение (в нём API-ключ) — удалите его вручную."
    await _delete_quietly(wait)
    sent = await answer_text(message, text, reply_markup=reply_markup((), MAIN) if not service.awaiting_input(uid) else None)
    if service.awaiting_input(uid):
        remember_prompt(uid, sent)
    elif not text.startswith("✅"):
        schedule_delete(sent)


OWNER_COMMANDS = {"owner_help": "owner_help", "licenses": "owner_licenses", "revoke": "owner_revoke", "user": "owner_user",
                  "extend": "owner_extend", "setplan": "owner_setplan", "features": "owner_features",
                  "feature": "owner_feature", "owner_stats": "owner_stats",
                  "delivery_add": "delivery_add", "delivery_del": "delivery_del", "delivery_list": "delivery_list"}


@router.message(Command(*OWNER_COMMANDS))
async def owner_command(message: Message, command: CommandObject, service: BotService) -> None:
    """Все команды владельца: права проверяются в сервисе заново (скрытие команд защитой не считается)."""
    if not message.from_user:
        return
    method = getattr(service, OWNER_COMMANDS[command.command])
    try:
        reply = await asyncio.to_thread(method, message.from_user.id, *(command.args or "").split())
    except TypeError:
        reply = Reply("Неверное число аргументов. Список команд: /owner_help")
    except Exception as error:   # noqa: BLE001
        log.error("owner command: %s", type(error).__name__)
        reply = Reply(GENERIC_ERROR)
    await _send(message, reply)


@router.message(Command("delivery_on", "delivery_off"))
async def delivery_toggle(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await _run(service.delivery_toggle, message.from_user.id, command.command == "delivery_on"))


@router.message(Command("deliver"))
async def deliver(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    if not (command.args or "").strip():
        await answer_text(message, "Формат: /deliver ID_СДЕЛКИ")
        return
    await _send(message, await service.delivery_manual(message.from_user.id, command.args))


@router.message(Command("notify"))
async def notify_toggle(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        args = ((command.args or "").lower().split() + ["", ""])[:2]
        await _send(message, await _run(service.set_notify, message.from_user.id, *args))


@router.message(Command("timezone"))
async def timezone(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        name = (command.args or "").strip() or None
        await _send(message, await _run(service.set_timezone, message.from_user.id, name))


@router.message(Command("recommendations"))
async def recommendations(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.items_recommendations(message.from_user.id))


@router.message(Command("favorites"))
async def favorites(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await asyncio.to_thread(service.items_favorites, message.from_user.id))


@router.message(Command("item_org"))
async def item_organization(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    item_id = (command.args or "").strip()
    if not item_id:
        await answer_text(message, "Формат: /item_org ID_КАРТОЧКИ — затем отправьте папку, теги и заметку по подсказке.")
        return
    await _send(message, await asyncio.to_thread(service.item_organize_start, message.from_user.id, item_id))


@router.message(Command("items"))
async def items(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        args = ((command.args or "").split() + ["", ""])[:2]
        reply = await _tracked_reply(
            message, "Читаю список товаров",
            lambda _progress: service.items_list(message.from_user.id, args[0] or "ALL", args[1] or 1),
        )
        await _send(message, reply)


@router.message(Command("edit_item"))
async def edit_item(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    args = (command.args or "").split(maxsplit=2)
    if len(args) != 3:
        await answer_text(message, "Формат: /edit_item ID name|price|description ЗНАЧЕНИЕ\nПример: /edit_item abc123 price 250")
        return
    reply = await _tracked_reply(
        message, "Изменяю одну карточку",
        lambda progress: service.edit_item(message.from_user.id, args[0], args[1], args[2], progress=progress),
    )
    await _send(message, reply)


@router.message(Command("bulk_edit"))
async def bulk_edit(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    args = (command.args or "").split(maxsplit=2)
    if len(args) != 3:
        await answer_text(message, "Формат: /bulk_edit ID1,ID2 FIELD VALUE\n"
                                   "Поле FIELD: name — название, price — цена, description — описание.\n"
                                   "Пример: /bulk_edit abc123,def456 price 250\n"
                                   "До 50 собственных товаров; перед изменением будет предпросмотр и подтверждение.")
        return
    reply = await _tracked_reply(
        message, "Проверяю карточки перед массовым изменением",
        lambda _progress: service.bulk_edit_preview(message.from_user.id, args[0], args[1], args[2]),
    )
    await _send(message, reply)


@router.message(Command("bulk_desc"))
async def bulk_desc(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    head, sep, text = (command.args or "").partition("|")
    parts = head.split(maxsplit=1)
    if not sep or not text.strip() or len(parts) != 2:
        await answer_text(message, "Формат: /bulk_desc РЕЖИМ ВЫБОР | ТЕКСТ\n"
                                   "Режим: replace (заменить), append (в конец), prepend (в начало).\n"
                                   "Выбор: часть названия или id:ID1,ID2.\n"
                                   "Пример: /bulk_desc replace +888 | Новое описание")
        return
    reply = await _tracked_reply(
        message, "Подбираю товары для массовой правки описания",
        lambda _progress: service.bulk_desc_preview(message.from_user.id, parts[0], parts[1], text.strip()),
    )
    await _send(message, reply)


@router.message(Command("relist"))
async def relist(message: Message, service: BotService) -> None:
    if message.from_user:
        reply = await _tracked_reply(
            message, "Ищу просроченные товары",
            lambda _progress: service.relist_preview(message.from_user.id),
        )
        await _send(message, reply)


@router.message(Command("relist_stop"))
async def relist_stop(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, service.relist_stop(message.from_user.id))


@router.message(Command("excel"))
async def excel_menu(message: Message, service: BotService) -> None:
    if not message.from_user:
        return
    state = await asyncio.to_thread(service.ui_state, message.from_user.id)
    if state.blocked:
        await answer_text(message, "🚫 Доступ заблокирован.")
        return
    await answer_text(message, HUBS["excel"].text, reply_markup=hub_markup("excel", state.allowed))


@router.message(Command("excel_export"))
async def excel_export(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    status = (command.args or "ALL").strip().upper()
    reply = await _tracked_reply(
        message, "Выгружаю товары",
        lambda progress: service.excel_export(message.from_user.id, status, progress=progress),
    )
    await _send(message, reply)


@router.message(Command("excel_sales"))
async def excel_sales(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    args = (command.args or "month ALL").split()
    if len(args) > 2:
        await answer_text(message, "Формат: /excel_sales day|week|month [ALL|PAID|SENT|CONFIRMED|ROLLED_BACK|FAILED]\n"
                                   "Период: day — день, week — неделя, month — месяц.\n"
                                   "Статус: ALL — все, PAID — оплачены, SENT — отправлены, CONFIRMED — подтверждены, "
                                   "ROLLED_BACK — возвраты, FAILED — неудачные.")
        return
    kind = args[0].lower()
    status = args[1].upper() if len(args) > 1 else "ALL"
    reply = await _tracked_reply(
        message, "Собираю финансовый Excel",
        lambda progress: service.excel_sales_export(message.from_user.id, kind, status, progress=progress),
    )
    await _send(message, reply)


@router.message(Command("reconcile"))
async def reconcile_hint(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.excel_select_reconcile(message.from_user.id))


@router.message(F.document)
async def excel_document(message: Message, service: BotService) -> None:
    if not message.from_user or not message.document:
        return
    document = message.document
    if not (document.file_name or "").lower().endswith(".xlsx"):
        await answer_text(message, "Нужен файл .xlsx. Сначала используйте /excel.")
        return
    if document.file_size and document.file_size > 5 * 1024 * 1024:
        await answer_text(message, "Файл слишком большой. Максимум 5 МБ.")
        return
    buffer = BytesIO()
    try:
        await message.bot.download(document, destination=buffer)
        payload = buffer.getvalue()
        reply = await _tracked_reply(
            message, "Обрабатываю Excel и сверяю товары",
            lambda progress: service.excel_process_upload(message.from_user.id, payload, progress=progress),
        )
    except Exception as error:  # noqa: BLE001
        log.error("excel_document: %s", type(error).__name__)
        reply = Reply(GENERIC_ERROR)
    await _send(message, reply)


@router.message(Command("autoreply_on", "autoreply_off"))
async def auto_reply_toggle(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.auto_reply_toggle(message.from_user.id, command.command == "autoreply_on"))


@router.message(Command("autoreply_add"))
async def auto_reply_add(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.auto_reply_add(message.from_user.id, command.args or ""))


@router.message(Command("autoreply_list"))
async def auto_reply_list(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.auto_reply_list(message.from_user.id))


@router.message(Command("autoreply_del"))
async def auto_reply_del(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.auto_reply_remove(message.from_user.id, (command.args or "").strip()))


@router.message(Command("paid_reply_set"))
async def paid_reply_set(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.paid_reply_set(message.from_user.id, command.args or ""))


@router.message(Command("paid_reply_on", "paid_reply_off"))
async def paid_reply_toggle(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.paid_reply_toggle(message.from_user.id, command.command == "paid_reply_on"))


@router.message(Command("auto_confirm_on", "auto_confirm_off"))
async def auto_confirm_toggle(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.auto_confirm_toggle(message.from_user.id, command.command == "auto_confirm_on"))


@router.message(Command("client_delivery_add"))
async def client_delivery_add(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    args = (command.args or "").split(maxsplit=1)
    if len(args) != 2:
        await answer_text(message, "Формат: /client_delivery_add ID_ТОВАРА ТЕКСТ_ВЫДАЧИ\nСообщение с текстом выдачи будет удалено.")
        return
    reply = await service.customer_delivery_add(message.from_user.id, args[0], args[1])
    if reply.delete_source:
        await _delete_quietly(message)
    await _send(message, reply)


@router.message(Command("client_delivery_name"))
async def client_delivery_name(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    name_part, sep, payload = (command.args or "").partition("|")
    if not sep or not name_part.strip() or not payload.strip():
        await answer_text(message, "Формат: /client_delivery_name ЧАСТЬ НАЗВАНИЯ | ТЕКСТ_ИЛИ_ССЫЛКА\n"
                                   "Пример: /client_delivery_name Telegram +888 | Спасибо! Ваше руководство: https://...\n"
                                   "Сообщение с текстом выдачи будет удалено.")
        return
    reply = await service.customer_delivery_add_by_name(message.from_user.id, name_part, payload.strip())
    if reply.delete_source:
        await _delete_quietly(message)
    await _send(message, reply)


@router.message(Command("client_delivery_list"))
async def client_delivery_list(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.customer_delivery_list(message.from_user.id))


@router.message(Command("client_delivery_on", "client_delivery_off"))
async def client_delivery_toggle(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user and (command.args or "").strip():
        await _send(message, await service.customer_delivery_toggle(
            message.from_user.id, command.args.strip(), command.command == "client_delivery_on"))
    else:
        await answer_text(message, "Формат: /client_delivery_on ID_ТОВАРА или /client_delivery_off ID_ТОВАРА")


@router.message(Command("client_delivery_del"))
async def client_delivery_del(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user and (command.args or "").strip():
        await _send(message, await service.customer_delivery_remove(message.from_user.id, command.args.strip()))
    else:
        await answer_text(message, "Формат: /client_delivery_del ID_ТОВАРА")


@router.message(Command("automation_add"))
async def automation_add(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    args = (command.args or "").split()
    if not 1 <= len(args) <= 2:
        await answer_text(message, "Формат: /automation_add MINUTES [LIMIT]")
        return
    await _send(message, await service.automation_add(message.from_user.id, args[0], args[1] if len(args) > 1 else "5"))


@router.message(Command("automation_list"))
async def automation_list(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.automation_list(message.from_user.id))


@router.message(Command("automation_on", "automation_off"))
async def automation_toggle(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user and (command.args or "").strip():
        await _send(message, await service.automation_toggle(
            message.from_user.id, command.args.strip(), command.command == "automation_on"))
    else:
        await answer_text(message, "Формат: /automation_on ID или /automation_off ID")


@router.message(Command("automation_del"))
async def automation_del(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user and (command.args or "").strip():
        await _send(message, await service.automation_delete(message.from_user.id, command.args.strip()))
    else:
        await answer_text(message, "Формат: /automation_del ID")


@router.message(Command("excel_import"))
async def excel_import(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.excel_write_template(message.from_user.id, recreate=False))


@router.message(Command("rules_template"))
async def rules_template(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.rules_write_template(message.from_user.id))


@router.message(Command("rules_status"))
async def rules_status(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.rules_status(message.from_user.id))


@router.message(Command("rules_log"))
async def rules_log(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.rules_log(message.from_user.id))


@router.message(Command("rules_stop", "rules_resume", "rules_delete"))
async def rules_control(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.rules_control(
            message.from_user.id, command.command.replace("rules_", ""), command.args or ""))


@router.message(Command("excel_import_from"))
async def excel_import_from(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    item_id = (command.args or "").strip()
    if not item_id:
        await answer_text(message, "Формат: /excel_import_from ID_ВАШЕЙ_КАРТОЧКИ_ИЛИ_ССЫЛКА_PLAYEROK")
        return
    await _send(message, await service.excel_write_template_from_item(message.from_user.id, item_id))


@router.message(Command("excel_upload_cancel"))
async def excel_upload_cancel(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.excel_upload_cancel(message.from_user.id))


@router.message(Command("recreate_items"))
async def recreate_items(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.excel_write_template(message.from_user.id, recreate=True))


@router.message(Command("excel_import_confirm", "recreate_confirm"))
async def excel_write_confirm(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    token = (command.args or "").strip()
    if not token:
        await answer_text(message, "Укажите TOKEN из предпросмотра.")
        return
    reply = await _tracked_reply(
        message, "Проверяю подтверждение",
        lambda progress: service.excel_write_confirm(message.from_user.id, token, progress=progress),
    )
    await _send(message, reply)




@router.message(Command("excel_import_cancel", "recreate_cancel"))
async def excel_write_cancel(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    token = (command.args or "").strip()
    if not token:
        await answer_text(message, "Укажите TOKEN из предпросмотра.")
        return
    await _send(message, await service.excel_write_cancel(message.from_user.id, token))

@router.message(Command("price_set"))
async def price_set(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.price_set(message.from_user.id, command.args or ""))


@router.message(Command("price_queue"))
async def price_queue(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.price_queue_list(message.from_user.id))


@router.message(Command("price_cancel"))
async def price_cancel(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.price_cancel(message.from_user.id, command.args or ""))


@router.message(Command("discount_add"))
async def discount_add(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.discount_add(message.from_user.id, command.args or ""))


@router.message(Command("discount_list"))
async def discount_list(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.discount_list(message.from_user.id))


@router.message(Command("discount_del"))
async def discount_del(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.discount_delete(message.from_user.id, command.args or ""))


@router.message(Command("duplicates"))
async def duplicates(message: Message, service: BotService) -> None:
    if message.from_user:
        reply = await _tracked_reply(
            message, "Ищу дубли",
            lambda progress: service.duplicates_report(message.from_user.id, progress=progress),
        )
        await _send(message, reply)


@router.message(Command("recreate", "recreat", "recreate_old", "recreat_old"))   # «recreat» — частая опечатка
async def recreate_old(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    try:
        reply = await service.recreate_old_preview(message.from_user.id, command.args or 1)
    except Exception as error:   # noqa: BLE001 — раньше необработанное исключение давало тишину
        log.error("recreate_old: %s", type(error).__name__)
        reply = Reply(GENERIC_ERROR)
    await _send(message, reply)


@router.message(Command("recreate_old_confirm"))
async def recreate_old_confirm(message: Message, service: BotService) -> None:
    if message.from_user:
        reply = await service.recreate_old_confirm(message.from_user.id)
        await _send(message, reply)


@router.message(Command("recreate_old_stop"))
async def recreate_old_stop(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, service.recreate_old_stop(message.from_user.id))


@router.message(Command("recreate_age"))
async def recreate_age(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.recreate_age_set(message.from_user.id, command.args or ""))


@router.message(Command("recreate_auto"))
async def recreate_auto(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.recreate_auto_create(message.from_user.id, command.args or ""))


@router.message(Command("recreate_auto_status"))
async def recreate_auto_status(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.recreate_auto_status(message.from_user.id))


@router.message(Command("recreate_unquarantine"))
async def recreate_unquarantine(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.recreate_unquarantine(message.from_user.id))


@router.message(Command("recreate_ack"))
async def recreate_ack(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.recreate_ack(message.from_user.id, command.args or ""))


@router.message(Command("client_delivery_limit"))
async def client_delivery_limit(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.customer_delivery_limit(message.from_user.id, command.args or ""))


@router.message(Command("digest"))
async def digest(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await service.digest_set(message.from_user.id, command.args or ""))


@router.message(Command("recreate_retry"))
async def recreate_retry(message: Message, service: BotService) -> None:
    if message.from_user:
        reply = await _tracked_reply(
            message, "Повторяю публикации",
            lambda _progress: service.recreate_retry(message.from_user.id),
        )
        await _send(message, reply)


@router.message(Command("profit"))
async def profit(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        args = (command.args or "").strip().lower().split()
        if len(args) > 1:
            await answer_text(message, "Формат: /profit [day|week|month]\nПериод: day — день, week — неделя, month — месяц.")
            return
        await _send(message, await _run(service.profit_report, message.from_user.id, args[0] if args else "month"))


@router.message(Command("sales"))
async def sales_for_costing(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await _run(service.profit_sales, message.from_user.id))


@router.message(Command("cost"))
async def set_cost(message: Message, command: CommandObject, service: BotService) -> None:
    if not message.from_user:
        return
    args = (command.args or "").split(maxsplit=1)
    if len(args) != 2:
        await answer_text(message, "Формат: /cost ID_СДЕЛКИ СЕБЕСТОИМОСТЬ\nПример: /cost abc123 250")
        return
    await _send(message, await _run(service.set_deal_cost, message.from_user.id, args[0], args[1]))


@router.message(Command("commission"))
async def commission(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await _run(service.set_commission, message.from_user.id, command.args or ""))


@router.message(Command("accounts"))
async def accounts(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await _run(service.accounts, message.from_user.id))


@router.message(Command("connect_status"))
async def connect_status(message: Message, service: BotService) -> None:
    if message.from_user:
        await _send(message, await _run(service.connect_status, message.from_user.id))


@router.message(Command("stats_on", "stats_off"))
async def stats_toggle(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        await _send(message, await _run(service.set_stats_visible, message.from_user.id, command.command == "stats_on"))


@router.message(Command("cost_default"))
async def cost_default(message: Message, command: CommandObject, service: BotService) -> None:
    if message.from_user:
        if not command.args:
            await answer_text(message, "Защитная цена для всех магазинов: /cost_default 150 или /cost_default off.\n"
                              "Для новых продаж выберите магазин в /accounts, затем /cost_default sales 150 "
                              "или /cost_default sales off. Себестоимость товара имеет приоритет. "
                              "Если она удалена, сумма останется неизвестной.")
            return
        await _send(message, await asyncio.to_thread(service.set_default_cost, message.from_user.id, command.args))
