"""Telegram-диалог выставления и массовых операций с карточками (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Безопасность торговых мутаций сохранена: фото/публикация не повторяются автоматически,
неизвестный результат создания карточки не считается ошибкой и требует сверки.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import secrets
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from bot.dialog_state import DIALOG_TTL, DialogState as _Dialog
from bot.replies import GENERIC_ERROR, Reply
from core.listing_safety import QUANTITY_ITEM_NOTICE, is_quantity_item
from core.connections import (ClientForbidden, ClientItemNotFound, ClientRateLimited,
                              ClientTransientError, ClientValidationError, ConnectionNotFound)
from core.permissions import AccessDenied, Feature
from core.secret_store import SecretStoreError
from database.repository import iso
from modules.excel import ExcelInputError, extract_playerok_item_ref

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


class ListingDialogMixin:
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
            if is_quantity_item(items[position]):
                return Reply(QUANTITY_ITEM_NOTICE)
            if not item_id:
                return Reply("Playerok не вернул ID карточки. Выберите другую.")
            snapshot = await client.get_recreate_snapshot(item_id)  # повторная проверка владения внутри адаптера
            if is_quantity_item(snapshot):
                return Reply(QUANTITY_ITEM_NOTICE)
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
            if is_quantity_item(snapshot):
                return Reply(QUANTITY_ITEM_NOTICE)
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
                if is_quantity_item(snapshot):
                    return Reply(QUANTITY_ITEM_NOTICE)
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
                return self._dialog_reply("К карточке уже добавлено 10 фото — это предел для одной карточки. Нажмите «Фото готовы», чтобы перейти к описанию и цене.", (("📷 Фото готовы", "m:listing:photos_done:"),))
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
            if is_quantity_item(clone_snapshot):
                return Reply(QUANTITY_ITEM_NOTICE)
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
            if publish and is_quantity_item(created):
                publish_result = QUANTITY_ITEM_NOTICE
            elif publish:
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
