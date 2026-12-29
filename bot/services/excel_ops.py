"""Excel-сценарии BotService: экспорт, сверка, шаблоны, импорт карточек.

Вынесено из bot/service.py как application service (P1-02). Публичный интерфейс и
поведение прежние: методы вызываются через `BotService` (mixin), обработчики Telegram
и Mini App не менялись.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from bot.replies import GENERIC_ERROR, Reply
from core.listing_safety import QUANTITY_ITEM_NOTICE, is_quantity_item
from core.connections import (ClientForbidden, ClientItemNotFound, ClientNotSent,
                              ClientTransientError)
from core.permissions import AccessDenied, Feature, UserContext
from core.secret_store import SecretStoreError
from database.repository import iso
from modules.duplicates import find_duplicates
from modules.excel import (ExcelInputError, ITEM_STATUSES, STATUS_LABELS, build_deals_workbook,
                           build_import_report_workbook, build_import_template_workbook,
                           build_items_workbook, derive_excel_key, extract_playerok_item_ref,
                           parse_creation_workbook, parse_items_edit_workbook,
                           parse_recreation_workbook)
from modules.listing_rules import parse_rules_workbook

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


class ExcelOpsMixin:
    """Методы excel_* / _excel_* (импорт, экспорт, шаблоны, отчёт)."""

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
                    if is_quantity_item(await client.get_item(item["old_item_id"])):
                        raise ExcelInputError(QUANTITY_ITEM_NOTICE)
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
                if price_changed and is_quantity_item(current):
                    raise ExcelInputError(QUANTITY_ITEM_NOTICE)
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
                lines.append("Старая карточка удалялась только после подтверждения, что новая активна, и сверки.")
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
                                            "new_id": new_id, "error": "Карточка создана, но чтение не подтвердило, что она осталась черновиком с данными из файла."})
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
                if row.get("change_price") and is_quantity_item(fresh):
                    skipped.append(f"{item_id}: {QUANTITY_ITEM_NOTICE}")
                    continue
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
