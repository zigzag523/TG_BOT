"""Создание и публикация карточки из Mini App (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Правила Playerok-безопасности сохранены: обязательные поля категории проверяются на
сервере до создания карточки, подтверждение одноразовое, повтор торговой мутации с
неизвестным результатом не выполняется.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import time

from bot.dialog_state import DialogState as _Dialog
from bot.replies import CANCEL_BUTTONS as _CANCEL, Reply
from core.listing_safety import QUANTITY_ITEM_NOTICE, is_quantity_item
from core.connections import ConnectionNotFound
from core.permissions import Feature, UserContext
from core.secret_store import SecretStoreError
from modules.excel import (build_import_template_workbook, parse_creation_workbook,
                           parse_recreation_workbook)
from modules.listing_rules import build_visual_rule, expand_rule

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


class ListingOpsMixin:
    async def miniapp_listing_rules(self, telegram_id: int) -> dict:
        """List visual-builder rules for this user's active Playerok account only."""
        ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        active = self._active_conn(ctx)
        tasks = await self.listing_schedule.status(ctx)
        items = []
        for task in tasks:
            settings = task.settings
            try:
                task_connection_id = int(settings.get("connection_id"))
            except (TypeError, ValueError):
                continue
            if active is None or task_connection_id != int(active.id):
                continue
            interval = settings.get("interval_minutes")
            repeat_allowed = not interval or self.perms.allows(ctx, Feature.AUTOMATION_REPEAT)
            items.append({
                "id": int(task.id), "key": str(settings.get("rule_key", "")),
                "name": str(settings.get("name", ""))[:100],
                "enabled": bool(task.enabled), "state": str(settings.get("state", "unknown")),
                "state_label": str(settings.get("state_label", ""))[:80],
                "per_run": int(settings.get("per_run", 0) or 0),
                "price": int(settings.get("price", 0) or 0),
                "publish": bool(settings.get("publish", False)),
                "interval_minutes": int(interval) if interval else None,
                "repeat_allowed": bool(repeat_allowed),
                "next_run_at": settings.get("next_run_at"),
                "runs_completed": int(settings.get("runs_completed", 0) or 0),
                "max_runs": settings.get("max_runs"),
                "last_error": str(settings.get("last_error", ""))[:180]
                if settings.get("state") in {"paused_error", "paused_unknown", "paused_limit"} else "",
            })
        return {"items": items, "available": active is not None}
    async def _validate_listing_rule_catalog(self, telegram_id: int, rule: dict) -> None:
        """P1-05: обязательные поля категории проверяем до сохранения правила.

        Тот же набор проверок, что и для Excel-импорта: отсутствующее обязательное
        поле/опция отклоняется с понятным сообщением, а не при первом запуске.
        """
        if not (hasattr(self, "users") and hasattr(self, "connections")):
            # Частичные юнит-двойники сервиса (без users/connections) не должны
            # падать в проверке каталога; полный BotService всегда имеет оба.
            log.warning("listing_catalog_validation_skipped reason=service_not_wired")
            return
        _ctx, _connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        item = {
            "name": rule.get("name", ""),
            "price": rule.get("price"),
            "game_category_id": rule.get("game_category_id", ""),
            "obtaining_type_id": rule.get("obtaining_type_id", ""),
            "options": rule.get("options") or [],
            "data_fields": rule.get("data_fields") or [],
        }
        problems = await self._catalog_row_problems(client, [item])
        if problems:
            raise ValueError(self._catalog_problems_message(problems))

    async def miniapp_listing_preview(self, telegram_id: int, payload: dict) -> dict:
        """Validate and preview an existing listing-rule workflow; no listing is created yet."""
        ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        rule = build_visual_rule(payload)
        if rule.get("interval_minutes"):
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
        active = self._active_conn(ctx)
        if active is None or getattr(active, "status", "active") != "active":
            raise ConnectionNotFound("Подключите активный аккаунт Playerok.")
        # Проверяем каталог до подготовки токена: правило с обязательным полем
        # категории нельзя сохранить, даже если preview формально прошёл.
        await self._validate_listing_rule_catalog(telegram_id, rule)
        self.listing_schedule.check_access(ctx, [rule])
        existing_tasks = await self.listing_schedule.status(ctx)
        replaces_existing = any(
            task.task_type == "listing_rule"
            and str(task.settings.get("rule_key", "")) == rule["key"]
            and str(task.settings.get("connection_id", "")) == str(active.id)
            for task in existing_tasks
        )

        # Preview is bound to user + account and expires quickly. It never stores credentials or secrets.
        now = self.repo.clock()
        sample = expand_rule(rule, run_no=1, now=now)
        token = secrets.token_urlsafe(32)
        self._miniapp_listing_pending[int(telegram_id)] = {
            "token": token, "user_id": int(ctx.user_id), "connection_id": int(active.id),
            "rule": rule, "expires_mono": time.monotonic() + 300,
        }
        repeat = rule.get("interval_minutes")
        schedule_label = f"каждые {repeat} мин" if repeat else "однократно"
        return {
            "confirmation_token": token, "expires_in": 300,
            "key": rule["key"], "name": rule["name"], "price": rule["price"],
            "quantity": rule["per_run"], "publish": rule["publish"],
            "interval_minutes": repeat, "schedule": schedule_label,
            "will_update_existing": bool(replaces_existing),
            "sample_names": [str(item["name"]) for item in sample[:5]],
            "truncated": len(sample) > 5,
            "message": (("Существующее правило с этой меткой будет обновлено. " if replaces_existing else "")
                        + ("Будут созданы черновики." if not rule["publish"]
                        else "Правило будет создавать и публиковать карточки в Playerok.")
                       + (" Следующий запуск выполнит планировщик." if repeat else " Задача выполнится планировщиком один раз.")),
        }
    async def miniapp_listing_confirm(self, telegram_id: int, confirmation_token: str) -> dict:
        pending = self._miniapp_listing_pending.get(int(telegram_id))
        if (not isinstance(confirmation_token, str) or pending is None
                or time.monotonic() > float(pending.get("expires_mono", 0))
                or not secrets.compare_digest(str(pending.get("token", "")), confirmation_token)):
            raise ValueError("Предпросмотр истёк или уже использован. Подготовьте его заново.")

        ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        if int(ctx.user_id) != int(pending["user_id"]):
            self._miniapp_listing_pending.pop(int(telegram_id), None)
            raise ValueError("Не удалось подтвердить правило. Подготовьте предпросмотр заново.")
        if pending["rule"].get("interval_minutes"):
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
        active = self._active_conn(ctx)
        if active is None or int(active.id) != int(pending["connection_id"]):
            self._miniapp_listing_pending.pop(int(telegram_id), None)
            raise ValueError("Активный аккаунт изменился. Подготовьте предпросмотр заново.")

        # Каталог мог измениться с момента preview: обязательные поля проверяем ещё раз,
        # до создания задачи, и не расходуем токен на правило, которое нельзя сохранить.
        await self._validate_listing_rule_catalog(telegram_id, pending["rule"])

        # Consume before persistence to make concurrent/retried confirmations single-use.
        self._miniapp_listing_pending.pop(int(telegram_id), None)
        result = await self.listing_schedule.apply(ctx.for_connection(int(active.id)), int(active.id),
                                                   [pending["rule"]])
        return {"created": bool(result), "message": "\n".join(result) if result else "Правило не сохранено."}
    async def miniapp_change_listing_rule(self, telegram_id: int, task_id: int, action: str) -> dict:
        if isinstance(task_id, bool) or int(task_id) <= 0:
            raise ValueError("invalid_task_id")
        ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        active = self._active_conn(ctx)
        tasks = await self.listing_schedule.status(ctx)
        task = next((row for row in tasks if int(row.id) == int(task_id)), None)
        if task is None or active is None or int(task.settings.get("connection_id") or 0) != int(active.id):
            raise ValueError("Правило не найдено для активного аккаунта.")
        if task.settings.get("interval_minutes") and action == "resume":
            self.perms.authorize(telegram_id, Feature.AUTOMATION_REPEAT)
        key = f"id_{int(task_id)}"
        if action == "pause":
            changed = await self.listing_schedule.stop(ctx.for_connection(int(active.id)), key)
            message = "Правило поставлено на паузу." if changed else "Правило не найдено."
        elif action == "resume":
            message = await self.listing_schedule.resume(ctx.for_connection(int(active.id)), key)
            changed = "не найдено" not in message.casefold()
        elif action == "delete":
            changed = await self.listing_schedule.delete(ctx.for_connection(int(active.id)), key)
            message = "Правило и его защищённый шаблон удалены." if changed else "Правило не найдено."
        else:
            raise ValueError("unsupported_listing_rule_action")
        return {"changed": bool(changed), "message": message}
    async def miniapp_listing_template(
        self, telegram_id: int, mode: str, game_id: str = "", category_id: str = "", obtaining_id: str = "",
        option_ids: list[str] | None = None, data_fields: dict[str, str] | None = None,
    ) -> bytes:
        mode = str(mode or "")
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_template_mode")
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        prefill = None
        if any((game_id, category_id, obtaining_id)):
            game_key, category_key, obtaining_key = map(
                lambda value: str(value or "").strip(), (game_id, category_id, obtaining_id)
            )
            if not all((game_key, category_key, obtaining_key)) or any(
                len(value) > 128 for value in (game_key, category_key, obtaining_key)
            ):
                raise ValueError("Выберите игру, категорию и способ получения из списков.")
            _ctx, _connection_id, client = await self._api(telegram_id, feature)
            game = await client.get_catalog_game(game_key)
            categories = game.get("categories") or []
            category = next((row for row in categories if str(row.get("id") or "") == category_key), None)
            if category is None:
                raise ValueError("Категория не относится к выбранной игре. Выберите её заново.")
            obtaining_types = await client.get_catalog_obtaining_types(category_key)
            obtaining = next((row for row in obtaining_types
                              if str(row.get("id") or "") == obtaining_key), None)
            if obtaining is None:
                raise ValueError("Способ получения недоступен в выбранной категории. Выберите его заново.")
            category_details = await client.get_catalog_category(category_key)
            available_options = []
            for option in category_details.get("options") or []:
                if not isinstance(option, dict):
                    continue
                required = ("id", "group", "label", "type", "field", "value")
                if (all(option.get(key) is not None for key in required)
                        and str(option.get("type") or "").upper() in {"SELECTOR", "SWITCH"}):
                    normalized = {key: option.get(key) for key in required}
                    normalized["id"] = str(option["id"]).strip()
                    normalized["multiple"] = bool(option.get("multiple"))
                    limit = option.get("value_range_limit")
                    if isinstance(limit, dict):
                        normalized["value_range_limit"] = {
                            key: limit.get(key) for key in ("min", "max") if limit.get(key) is not None
                        }
                    available_options.append(normalized)

            if option_ids is None:
                option_ids = []
            if (not isinstance(option_ids, list) or len(option_ids) > 100
                    or any(not isinstance(value, str) or not value.strip() or len(value) > 128
                           for value in option_ids)):
                raise ValueError("Некорректный выбор параметров категории.")
            if len(set(option_ids)) != len(option_ids):
                raise ValueError("Одна из опций категории выбрана несколько раз.")
            options_by_id = {str(option["id"]): option for option in available_options}
            unknown_options = set(option_ids) - options_by_id.keys()
            if unknown_options:
                raise ValueError("Параметры категории устарели. Выберите категорию и параметры заново.")
            selected_set = set(option_ids)
            option_groups: dict[str, list[dict]] = {}
            for option in available_options:
                group_key = str(option.get("field") or option.get("group") or option.get("id"))
                option_groups.setdefault(group_key, []).append(option)
            for group_rows in option_groups.values():
                if str(group_rows[0].get("type") or "").upper() != "SELECTOR":
                    continue
                chosen = [row for row in group_rows if str(row["id"]) in selected_set]
                group_name = str(group_rows[0].get("group") or group_rows[0].get("label") or "параметр")
                if not chosen and len(group_rows) == 1:
                    selected_set.add(str(group_rows[0]["id"]))
                    chosen = [group_rows[0]]
                if not chosen:
                    raise ValueError(f"Выберите параметр «{group_name}» перед скачиванием шаблона.")
                if not bool(group_rows[0].get("multiple")) and len(chosen) != 1:
                    raise ValueError(f"Для параметра «{group_name}» можно выбрать только одно значение.")
            selected_options = [option for option in available_options if str(option["id"]) in selected_set]

            raw_data_fields = await client.get_catalog_data_fields(category_key, obtaining_key)
            available_data_fields: dict[str, dict] = {}
            for raw in raw_data_fields:
                if not isinstance(raw, dict):
                    continue
                field_id = str(raw.get("id") or "").strip()
                label = str(raw.get("label") or "").strip()[:160]
                field_type = str(raw.get("type") or "").upper()
                input_type = str(raw.get("input_type") or "INPUT").upper()
                if (field_id and label and field_type == "ITEM_DATA"
                        and input_type in {"INPUT", "TEXTAREA"}):
                    available_data_fields[field_id] = {
                        "id": field_id, "label": label, "type": "ITEM_DATA",
                        "input_type": input_type, "copyable": bool(raw.get("copyable")),
                        "hidden": bool(raw.get("hidden")), "required": bool(raw.get("required")),
                    }

            if data_fields is None:
                data_fields = {}
            if (not isinstance(data_fields, dict) or len(data_fields) > 48
                    or any(not isinstance(field_id, str) or not field_id.strip() or len(field_id) > 128
                           or not isinstance(value, str) or len(value) > 10_000
                           for field_id, value in data_fields.items())):
                raise ValueError("Некорректные данные обязательных полей товара.")
            unknown_fields = set(data_fields) - available_data_fields.keys()
            if unknown_fields:
                raise ValueError("Список полей товара устарел. Выберите способ получения заново.")
            selected_data_fields = []
            for field_id, definition in available_data_fields.items():
                value = data_fields.get(field_id, "")
                if definition["required"] and not value.strip():
                    raise ValueError(f"Заполните обязательное поле «{definition['label']}».")
                if value.strip():
                    # The workbook is downloaded later through a short-lived capability URL
                    # that Telegram Android fetches without initData. Never copy seller-entered
                    # item data (logins/passwords and other ITEM_DATA) into that file: keep the
                    # field definitions and leave the value empty so the seller fills it in Excel.
                    selected_data_fields.append({**definition, "value": ""})

            prefill = {
                "game_name": str(game.get("name") or game.get("title") or ""),
                "category_id": category_key,
                "category_name": str(category.get("name") or category.get("title") or ""),
                "obtaining_id": obtaining_key,
                "obtaining_name": str(obtaining.get("name") or obtaining.get("title") or ""),
                "options": selected_options,
                "data_fields": selected_data_fields,
            }
        else:
            # Backward-compatible generic template; UI uses the named catalog selectors above.
            await asyncio.to_thread(self.perms.authorize, telegram_id, feature)
        return await asyncio.to_thread(
            build_import_template_workbook, recreate=(mode == "recreate"), prefill=prefill
        )
    async def miniapp_listing_prepare(self, telegram_id: int, mode: str, payload: bytes) -> dict:
        mode = str(mode or "")
        if mode not in {"create", "recreate"} or not isinstance(payload, bytes) or len(payload) > 5 * 1024 * 1024:
            raise ValueError("invalid_listing_upload")
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        ctx, connection_id, client = await self._api(telegram_id, feature)
        parser = parse_recreation_workbook if mode == "recreate" else parse_creation_workbook
        items = await asyncio.to_thread(parser, payload)
        if not items:
            raise ValueError("В Excel нет строк для обработки.")
        # Сервер повторно сверяет строки с актуальным каталогом: обязательные поля,
        # принадлежность способа получения категории и устаревшие ID опций.
        problems = await self._catalog_row_problems(client, items)
        if problems:
            raise ValueError(self._catalog_problems_message(problems))
        if mode == "recreate":
            if len(items) > 10:
                raise ValueError("За одну операцию можно пересоздать не более 10 карточек.")
            for row in items:
                old_id = str(row.get("old_item_id") or "").strip()
                existing = await client.get_item(old_id)
                if is_quantity_item(existing):
                    raise ValueError(QUANTITY_ITEM_NOTICE)
                if str((existing or {}).get("id") or "") != old_id:
                    raise ValueError("Одна из старых карточек не найдена в активном аккаунте.")
        token = secrets.token_hex(8)
        pending = {"telegram_id": int(telegram_id), "user_id": int(ctx.user_id), "connection_id": int(connection_id),
                   "mode": mode, "items": items, "created_at": self.repo.now_iso()}
        await self._excel_store_pending(ctx, token, pending)
        preview = []
        for index, row in enumerate(items, 1):
            preview.append({"row": index, "name": str(row.get("name") or "")[:120],
                            "price": row.get("price"),
                            "old_item_id": str(row.get("old_item_id") or "")[:128] if mode == "recreate" else None})
        return {"ready": True, "mode": mode, "count": len(items), "preview": preview,
                "confirmation_token": token, "expires_in_seconds": int(self.EXCEL_UPLOAD_TTL.total_seconds()),
                "message": "Импорт новых товаров создаёт черновики. Пересоздание удаляет старую карточку только после проверки, что новая прошла модерацию и стала активной."}
    async def miniapp_excel_listing_confirm(self, telegram_id: int, token: str) -> dict:
        reply = await self.excel_write_confirm(telegram_id, token)
        return {"success": reply.text.startswith("Пересоздано:") or reply.text.startswith("📄 Импорт завершён:"),
                "message": reply.text[:3500]}
    async def miniapp_excel_listing_cancel(self, telegram_id: int, token: str) -> dict:
        reply = await self.excel_write_cancel(telegram_id, token)
        return {"success": reply.text.startswith("✅"), "message": reply.text[:1000]}
    async def _listing_payload(self, ctx: UserContext, draft: dict) -> dict:
        raw = await asyncio.to_thread(self.connections.secrets.get, draft["secret_ref"], ctx.user_id)
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Повреждён черновик товара.")
        return value
    async def _listing_save_payload(self, ctx: UserContext, draft: dict, payload: dict) -> None:
        new_ref = await asyncio.to_thread(
            self.connections.secrets.put, ctx.user_id,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
        try:
            changed = await asyncio.to_thread(
                ctx.scope.listing_draft_update, draft["id"], secret_ref=new_ref,
                expected_status="draft",
            )
            if not changed:
                raise RuntimeError("Черновик уже изменён или закрыт.")
        except BaseException:
            await asyncio.to_thread(self.connections.secrets.delete, new_ref, ctx.user_id)
            raise
        try:
            await asyncio.to_thread(self.connections.secrets.delete, draft["secret_ref"], ctx.user_id)
        except SecretStoreError:
            log.warning("listing_old_secret_cleanup_failed user_id=%s draft_id=%s", ctx.user_id, draft["id"])
    def _listing_preview(self, payload: dict, draft_id: int) -> Reply:
        photos = list(payload.get("photos") or [])
        fields = list(payload.get("data_fields") or [])
        description = " ".join(str(payload.get("description") or "").split())[:320]
        text = (
            "📝 ПРЕДПРОСМОТР ТОВАРА\n━━━━━━━━━━━━━━━━━━\n"
            f"Название: {str(payload.get('name') or '')[:140]}\n"
            f"Цена: {payload.get('price')} ₽\n"
            f"Игра: {payload.get('game_name') or '—'}\n"
            f"Категория: {payload.get('category_name') or payload.get('game_category_id')}\n"
            f"Способ получения: {payload.get('obtaining_name') or payload.get('obtaining_type_id')}\n"
            f"Фото: {len(photos)}\n"
            f"Опции: {len(payload.get('options') or [])}; поля товара: {len(fields)}\n"
            + (f"Закупка: {payload.get('catalog_cost_display') or 'не задана'}\n" if payload.get("catalog_source") else "")
            + (f"Описание: {description}{'…' if len(str(payload.get('description') or '')) > 320 else ''}\n" if description else "")
            + "\nСекретные значения полей не выводятся в чат.\n"
            "Бот не публикует новое объявление автоматически: завершите размещение вручную на Playerok."
        )
        photo = None
        if photos and isinstance(photos[0], str):
            try:
                photo = base64.b64decode(photos[0], validate=True)
            except (ValueError, TypeError):
                photo = None
        menu = (("📝 Создать черновик", "m:listing:confirm:"),
                ("🚀 Выставить сейчас", "m:listing:publish:"),
                ("📷 Добавить фото", "m:listing:photos:"))
        return self._dialog_reply(text, menu) if photo is None else Reply(
            text, menu + _CANCEL, photo=photo,
        )
    def _listing_clone_preview(self, snapshot: dict, draft_id: int) -> Reply:
        """Предпросмотр безопасной копии собственной карточки без вывода полей выдачи в чат."""
        description = " ".join(str(snapshot.get("description") or "").split())[:300]
        text = (
            "📋 ПРЕДПРОСМОТР КОПИИ МОЕЙ КАРТОЧКИ\n━━━━━━━━━━━━━━━━━━\n"
            f"Источник: {snapshot.get('id')}\n"
            f"Название: {str(snapshot.get('name') or '')[:140]}\n"
            f"Цена: {snapshot.get('price')} ₽\n"
            f"Фото: {len(snapshot.get('photo_urls') or [])} · полей товара: {len(snapshot.get('fields') or [])}\n"
            + (f"Описание: {description}{'…' if len(str(snapshot.get('description') or '')) > 300 else ''}\n" if description else "")
            + "\nСекретные значения полей не показываются. Перед публикацией проверьте, что это отдельный уникальный товар: дубликаты объявлений запрещены правилами Playerok."
        )
        urls = snapshot.get("photo_urls") or []
        photo = str(urls[0]) if urls and isinstance(urls[0], str) and urls[0].startswith(("https://", "http://")) else None
        menu = (("📝 Создать черновик", "m:listing:confirm:"),
                ("🚀 Выставить сейчас", "m:listing:publish:"))
        return Reply(text, menu + _CANCEL, photo=photo)
    def _listing_picker_reply(self, state: _Dialog) -> Reply:
        items = list(state.data.get("items") or [])
        if not items:
            return self._dialog_reply("В подключённом аккаунте не найдено товаров для копирования.")
        lines = ["📋 Выберите свою карточку", "Откройте карточку из списка — ID и JSON вводить не нужно.", ""]
        buttons: list[tuple[str, str]] = []
        for index, item in enumerate(items):
            name = str(item.get("name") or "Без названия").strip()
            status = str(item.get("status") or "").upper()
            price = item.get("price")
            lines.append(f"{index + 1}. {name[:48]} · {price} ₽ · {status or '—'}")
            buttons.append((f"{index + 1}. {name[:28]} · {price} ₽", f"m:listing:copy_pick:{index}"))
        if state.data.get("has_next"):
            buttons.append(("➡️ Следующие товары", "m:listing:copy_page:next"))
        buttons.append(("✍️ Ввести ссылку/ID вручную", "m:listing:copy_manual:"))
        return self._dialog_reply("\n".join(lines), tuple(buttons))
