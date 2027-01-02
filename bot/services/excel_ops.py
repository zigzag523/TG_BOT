"""Excel-сценарии BotService: экспорт, сверка, шаблоны, импорт карточек.

Вынесено из bot/service.py как application service (P1-02). Публичный интерфейс и
поведение прежние: методы вызываются через `BotService` (mixin), обработчики Telegram
и Mini App не менялись.
"""
from __future__ import annotations

import asyncio
import json
import secrets
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from bot.replies import GENERIC_ERROR, Reply
from core.listing_safety import LISTING_POLICY_NOTICE, QUANTITY_ITEM_NOTICE, is_quantity_item
from core.connections import (ClientForbidden, ClientItemNotFound, ClientTransientError)
from core.permissions import AccessDenied, Feature, UserContext
from core.secret_store import SecretStoreError
from database.repository import iso
from modules.duplicates import find_duplicates
from modules.excel import (ExcelInputError, ITEM_STATUSES, STATUS_LABELS, build_deals_workbook,
                           build_import_template_workbook,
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
        """Keep payload encrypted; mutate the reference map atomically with SQLite."""
        secret_json = json.dumps(pending, ensure_ascii=False, separators=(",", ":"))

        def store():
            secret_ref = self.connections.secrets.put(ctx.user_id, secret_json)
            now_iso = self.repo.now_iso()
            now = self._excel_parse_created_at(now_iso)

            def mutate(refs):
                removed_refs = []
                for old_token, meta in list(refs.items()):
                    try:
                        expires = self._excel_parse_created_at(meta.get("created_at")) + self.EXCEL_UPLOAD_TTL
                        expired = now > expires
                    except (TypeError, ValueError, AttributeError):
                        expired = True
                    if expired or old_token == token:
                        old = refs.pop(old_token)
                        if isinstance(old, dict) and old.get("secret_ref"):
                            removed_refs.append(old["secret_ref"])
                while len(refs) >= 5:
                    oldest = min(refs, key=lambda key: str(refs[key].get("created_at", "")))
                    old = refs.pop(oldest)
                    if old.get("secret_ref"):
                        removed_refs.append(old["secret_ref"])
                refs[token] = {
                    "secret_ref": secret_ref, "created_at": now_iso,
                    "telegram_id": int(ctx.telegram_id), "connection_id": int(pending["connection_id"]),
                    "mode": str(pending["mode"]),
                }
                return removed_refs

            try:
                removed = ctx.scope.mutate_excel_pending_refs(mutate)
            except BaseException:
                try:
                    self.connections.secrets.delete(secret_ref, ctx.user_id)
                except SecretStoreError:
                    pass
                raise
            # Remove evicted secrets only AFTER the new reference map commits.
            for ref in removed:
                try:
                    self.connections.secrets.delete(ref, ctx.user_id)
                except SecretStoreError:
                    pass

        await asyncio.to_thread(store)

    async def _excel_read_pending(self, ctx: UserContext, token: str) -> tuple[dict, dict] | None:
        settings = await asyncio.to_thread(ctx.scope.get_settings)
        pending_refs = settings.get("excel_pending_confirmations", {})
        meta = pending_refs.get(token) if isinstance(pending_refs, dict) else None
        if not isinstance(meta, dict):
            return None
        try:
            if int(meta.get("telegram_id", 0)) != int(ctx.telegram_id):
                return None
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
        def drop():
            def mutate(refs):
                current = refs.get(token)
                if isinstance(current, dict) and current.get("secret_ref") == meta.get("secret_ref"):
                    refs.pop(token)
                    return current.get("secret_ref")
                return None

            secret_ref = ctx.scope.mutate_excel_pending_refs(mutate)
            if secret_ref:
                try:
                    self.connections.secrets.delete(secret_ref, ctx.user_id)
                except SecretStoreError:
                    pass

        await asyncio.to_thread(drop)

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
                + "Загрузка доступна только для предпросмотра. " + LISTING_POLICY_NOTICE,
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
                ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
                from modules.statistics import _timezone_for
                tz, _tz_name = _timezone_for(ctx.scope)
                rules = await asyncio.to_thread(parse_rules_workbook, payload, tz=tz, now=self.repo.clock())
                self.listing_schedule.check_access(ctx, rules)
                await asyncio.to_thread(ctx.scope.update_settings, {
                    "excel_upload_mode": None, "excel_upload_started_at": None,
                })
                lines = ["📋 Предпросмотр правил выставления", f"Правил в файле: {len(rules)}."]
                lines.extend(self.listing_schedule.preview_lines(rules, tz))
                lines.append(LISTING_POLICY_NOTICE)
                return Reply("\n".join(lines))

            feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
            ctx = self.perms.authorize(telegram_id, feature)
            parser = parse_recreation_workbook if mode == "recreate" else parse_creation_workbook
            items = await asyncio.to_thread(parser, payload)
            if mode == "recreate":
                ctx, _, client = await self._api(telegram_id, feature)
                for item in items:
                    if is_quantity_item(await client.get_item(item["old_item_id"])):
                        raise ExcelInputError(QUANTITY_ITEM_NOTICE)
            await asyncio.to_thread(ctx.scope.update_settings, {
                "excel_upload_mode": None, "excel_upload_started_at": None,
            })
            lines = [f"Предпросмотр: {'пересоздание' if mode == 'recreate' else 'создание новых'} карточек.",
                     f"Строк в файле: {len(items)}.", LISTING_POLICY_NOTICE]
            if mode == "recreate":
                lines += [f"• {x['old_item_id']} → {x['name'][:38]} — {x['price']} ₽" for x in items[:12]]
            else:
                lines += [f"• {x['name'][:42]} — {x['price']} ₽ · опций: {len(x['options'])}, полей: {len(x['data_fields'])}" for x in items[:12]]
            if len(items) > 12:
                lines.append(f"…ещё {len(items) - 12} строк")
            return Reply("\n".join(lines))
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
            # Check legacy metadata before decrypting or expiring any saved payload.
            refs = await asyncio.to_thread(basic.scope.get_settings)
            refs = refs.get("excel_pending_confirmations") or {}
            meta = refs.get(token) if isinstance(refs, dict) else None
            if not isinstance(meta, dict) or meta.get("telegram_id") != int(telegram_id):
                return Reply("⌛ Подтверждение не найдено, уже использовано или истекло. Загрузите файл заново.")
            if meta.get("mode") != "edit":
                feature = Feature.RECREATE_ITEMS if meta.get("mode") == "recreate" else Feature.EXCEL_IMPORT_LISTING
                return self._listing_policy_reply(telegram_id, feature, meta)
            loaded = await self._excel_read_pending(basic, token)
            if not loaded:
                return Reply("⌛ Подтверждение не найдено, уже использовано или истекло. Загрузите файл заново.")
            pending, meta = loaded
            if pending.get("mode") != "edit" or meta.get("mode") != "edit":
                return Reply(LISTING_POLICY_NOTICE)
            ctx, connection_id, client = await self._api(telegram_id, Feature.EDIT_ITEMS)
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
            return await self._excel_apply_edits(ctx, client, pending["items"], progress=progress)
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
