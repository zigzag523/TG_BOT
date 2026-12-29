"""Каталог Playerok: игры, категории, параметры и выбор в диалоге (P1-02).

Публичный интерфейс не изменился: методы вызываются через `BotService` (mixin).
Кэш каталога привязан к `(category, obtaining)` и живёт ограниченное время; при
недоступности API (403/временная ошибка) методы возвращают понятный отказ, а не пустой
список, чтобы «нет данных» не выглядело как «нет категорий».
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging

from bot.dialog_state import DIALOG_TTL, DialogState as _Dialog
from bot.replies import Reply
from core.connections import ClientForbidden, ClientTransientError
from core.permissions import AccessDenied, Feature

log = logging.getLogger("bot.service")   # единый канал BotService (см. docs/TESTING.md)


class CatalogOpsMixin:
    async def miniapp_listing_catalog_games(self, telegram_id: int, query: str = "", mode: str = "create") -> dict:
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_listing_mode")
        _ctx, _connection_id, client = await self._api(telegram_id, feature)
        search = str(query or "").strip()[:100]
        result = await client.search_catalog_games(search or None, None, 24)
        return {"items": result.get("games") or [], "has_next": bool(result.get("has_next")),
                "next_cursor": result.get("end_cursor"), "total": result.get("total")}
    async def miniapp_listing_catalog_categories(self, telegram_id: int, game_id: str, mode: str = "create") -> dict:
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_listing_mode")
        _ctx, _connection_id, client = await self._api(telegram_id, feature)
        key = str(game_id or "").strip()
        if not key or len(key) > 128:
            raise ValueError("Выберите игру из списка.")
        game = await client.get_catalog_game(key)
        raw = list(game.get("categories") or [])
        by_id = {str(row.get("id")): row for row in raw if row.get("id")}
        cache: dict[str, str] = {}
        def path_for(row: dict) -> str:
            current = str(row.get("id") or "")
            if current in cache:
                return cache[current]
            names = [str(row.get("name") or "")]
            parent = str(row.get("parent_id") or "")
            visited = {current}
            while parent and parent in by_id and parent not in visited and len(visited) < 12:
                visited.add(parent)
                parent_row = by_id[parent]
                names.insert(0, str(parent_row.get("name") or ""))
                parent = str(parent_row.get("parent_id") or "")
            result = " / ".join(name for name in names if name)
            cache[current] = result
            return result
        categories = [{"id": str(row["id"]), "name": str(row.get("name") or "")[:160],
                       "label": path_for(row)[:300]} for row in raw if row.get("id") and row.get("name")]
        categories.sort(key=lambda row: row["label"].casefold())
        return {"game": {"id": game.get("id"), "name": game.get("name")}, "items": categories}
    async def miniapp_listing_catalog_options(self, telegram_id: int, category_id: str, mode: str = "create") -> dict:
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_listing_mode")
        _ctx, _connection_id, client = await self._api(telegram_id, feature)
        key = str(category_id or "").strip()
        if not key or len(key) > 128:
            raise ValueError("Выберите категорию из списка.")
        category = await client.get_catalog_category(key)
        items = []
        for raw in category.get("options") or []:
            if not isinstance(raw, dict):
                continue
            option_id = str(raw.get("id") or "").strip()
            group = str(raw.get("group") or "Дополнительные параметры").strip()[:120]
            label = str(raw.get("label") or "").strip()[:160]
            option_type = str(raw.get("type") or "").upper()
            field = str(raw.get("field") or "").strip()[:120]
            value = raw.get("value")
            if not option_id or not label or not field or value is None or option_type not in {"SELECTOR", "SWITCH"}:
                continue
            limit = raw.get("value_range_limit")
            if not isinstance(limit, dict):
                limit = None
            items.append({"id": option_id, "group": group, "label": label, "type": option_type,
                          "field": field, "value": str(value), "multiple": bool(raw.get("multiple")),
                          "value_range_limit": limit})
        # Limit selected IDs on submission, never truncate the available groups.
        return {"items": items}
    async def miniapp_listing_catalog_data_fields(
        self, telegram_id: int, category_id: str, obtaining_id: str, mode: str = "create",
    ) -> dict:
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_listing_mode")
        _ctx, _connection_id, client = await self._api(telegram_id, feature)
        category_key = str(category_id or "").strip()
        obtaining_key = str(obtaining_id or "").strip()
        if not category_key or len(category_key) > 128 or not obtaining_key or len(obtaining_key) > 128:
            raise ValueError("Выберите категорию и способ получения из списков.")
        obtaining_types = await client.get_catalog_obtaining_types(category_key)
        if not any(str(row.get("id") or "") == obtaining_key for row in obtaining_types):
            raise ValueError("Способ получения не относится к выбранной категории. Выберите его заново.")
        raw_fields = await client.get_catalog_data_fields(category_key, obtaining_key)
        items = []
        for raw in raw_fields:
            if not isinstance(raw, dict):
                continue
            field_id = str(raw.get("id") or "").strip()
            label = str(raw.get("label") or "").strip()[:160]
            field_type = str(raw.get("type") or "").upper()
            input_type = str(raw.get("input_type") or "INPUT").upper()
            if (not field_id or not label or field_type != "ITEM_DATA"
                    or input_type not in {"INPUT", "TEXTAREA"}):
                continue
            items.append({
                "id": field_id, "label": label, "type": "ITEM_DATA", "input_type": input_type,
                "copyable": bool(raw.get("copyable")), "hidden": bool(raw.get("hidden")),
                "required": bool(raw.get("required")),
            })
        return {"items": items[:48]}
    async def miniapp_listing_catalog_obtaining(self, telegram_id: int, category_id: str, mode: str = "create") -> dict:
        feature = Feature.RECREATE_ITEMS if mode == "recreate" else Feature.EXCEL_IMPORT_LISTING
        if mode not in {"create", "recreate"}:
            raise ValueError("invalid_listing_mode")
        _ctx, _connection_id, client = await self._api(telegram_id, feature)
        key = str(category_id or "").strip()
        if not key or len(key) > 128:
            raise ValueError("Выберите категорию из списка.")
        items = await client.get_catalog_obtaining_types(key)
        return {"items": items}
    async def _listing_catalog_expectations(self, client, category_id: str, obtaining_id: str,
                                           cache: dict | None = None) -> dict | None:
        """Актуальные требования каталога Playerok для пары (категория, способ получения).

        Возвращает None, если каталог недоступен (403/временная ошибка): тогда создание
        карточки не блокируется, потому что требуемые поля определить невозможно.
        """
        key = (category_id, obtaining_id)
        if cache is not None and key in cache:
            return cache[key]
        expectation = None
        capability = ("get_catalog_obtaining_types", "get_catalog_category", "get_catalog_data_fields")
        if any(not callable(getattr(client, name, None)) for name in capability):
            log.warning("listing_catalog_validation_skipped reason=catalog_not_supported")
            if cache is not None:
                cache[key] = None
            return None
        try:
            obtaining_types = await client.get_catalog_obtaining_types(category_id)
            category = await client.get_catalog_category(category_id)
            raw_fields = await client.get_catalog_data_fields(category_id, obtaining_id)
        except (ClientForbidden, ClientTransientError) as error:
            log.warning("listing_catalog_validation_unavailable error=%s", type(error).__name__)
        else:
            field_defs = {}
            for raw in raw_fields:
                if not isinstance(raw, dict):
                    continue
                field_id = str(raw.get("id") or "").strip()
                field_type = str(raw.get("type") or "").upper()
                input_type = str(raw.get("input_type") or "INPUT").upper()
                if not field_id or field_type != "ITEM_DATA" or input_type not in {"INPUT", "TEXTAREA"}:
                    continue
                field_defs[field_id] = {"label": str(raw.get("label") or field_id)[:160],
                                        "required": bool(raw.get("required"))}
            option_ids = {str(raw.get("id") or "").strip() for raw in (category.get("options") or [])
                          if isinstance(raw, dict) and str(raw.get("id") or "").strip()}
            expectation = {
                "obtaining_ids": {str(row.get("id") or "") for row in obtaining_types if isinstance(row, dict)},
                "fields": field_defs,
                "option_ids": option_ids,
            }
        if cache is not None:
            cache[key] = expectation
        return expectation
    async def _catalog_row_problems(self, client, items: list[dict], *, cache: dict | None = None) -> list[str]:
        """Проверяет строки Excel по актуальному каталогу до вызова create_item.

        Сервер не полагается на проверки UI/Excel: обязательные поля, принадлежность
        способа получения категории и неизвестные ID опций отклоняются с указанием строки
        и названия поля (задача P1-09).
        """
        problems: list[str] = []
        for index, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                problems.append(f"строка {index}: некорректные данные товара")
                continue
            row_no = int(item.get("_excel_row") or index + 1)
            category_id = str(item.get("game_category_id") or "").strip()
            obtaining_id = str(item.get("obtaining_type_id") or "").strip()
            if not category_id or not obtaining_id:
                problems.append(f"строка {row_no}: выберите категорию и способ получения Playerok")
                continue
            expectation = await self._listing_catalog_expectations(client, category_id, obtaining_id, cache)
            if expectation is None:
                continue                                  # каталог недоступен: решает Playerok
            if obtaining_id not in expectation["obtaining_ids"]:
                problems.append(f"строка {row_no}: способ получения не относится к выбранной категории")
                continue
            provided_fields: dict[str, str] = {}
            for field in item.get("data_fields") or []:
                if not isinstance(field, dict):
                    continue
                field_id = str(field.get("id") or "").strip()
                if not field_id:
                    continue
                provided_fields[field_id] = str(field.get("value") or "")
            unknown = sorted(set(provided_fields) - set(expectation["fields"]))
            if unknown:
                problems.append(f"строка {row_no}: неизвестные поля товара ({', '.join(unknown[:3])}). "
                                "Скачайте шаблон заново")
                continue
            missing = [definition["label"] for field_id, definition in expectation["fields"].items()
                       if definition["required"] and not provided_fields.get(field_id, "").strip()]
            if missing:
                problems.append(f"строка {row_no}: заполните обязательные поля: {', '.join(missing[:5])}")
            option_ids = {str(option.get("id") or "").strip() for option in item.get("options") or []
                          if isinstance(option, dict)}
            stale_options = sorted(option_ids - expectation["option_ids"])
            if stale_options:
                problems.append(f"строка {row_no}: параметры категории устарели. Выберите их заново")
        return problems
    @staticmethod
    def _catalog_problems_message(problems: list[str]) -> str:
        head = "; ".join(problems[:3])
        tail = f" (и ещё {len(problems) - 3})" if len(problems) > 3 else ""
        return f"Проверка каталога Playerok не пройдена: {head}{tail}."
    @staticmethod
    def _catalog_cache_key(kind: str, *parts: str | None) -> str:
        raw = "|".join([kind, *(str(part or "") for part in parts)])
        return kind + ":" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]
    @staticmethod
    def _catalog_cost_key(game_id: str, category_id: str, obtaining_id: str,
                          options: list[dict] | None = None) -> str:
        variant = sorted(
            (str(row.get("field") or ""), str(row.get("id") or ""), str(row.get("value") or ""))
            for row in (options or []) if isinstance(row, dict)
        )
        canonical = json.dumps(variant, ensure_ascii=False, separators=(",", ":"))
        raw = "|".join((str(game_id), str(category_id), str(obtaining_id), canonical))
        return "catalog:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
    async def _catalog_cached(self, scope, key: str, loader, ttl: int = 900) -> dict:
        cached = await asyncio.to_thread(scope.catalog_cache_get, key, ttl)
        if isinstance(cached, dict):
            return cached
        value = await loader()
        if isinstance(value, dict):
            await asyncio.to_thread(scope.catalog_cache_put, key, value)
        return value
    def listing_catalog_popular(self, telegram_id: int) -> Reply:
        try:
            ctx = self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            rows = ctx.scope.catalog_usage_popular(12)
            if not rows:
                return Reply("🔥 Популярное пока пусто. Создайте несколько карточек через каталог Playerok — часто используемые позиции появятся здесь.",
                             (("📚 Открыть каталог", "m:listing:catalog:"),))
            self._catalog_state[int(telegram_id)] = {
                "connection_id": ctx.connection_id, "popular_rows": rows,
            }
            lines = ["🔥 ПОПУЛЯРНЫЕ ПОЗИЦИИ", "━━━━━━━━━━━━━━━━━━",
                     "Список формируется по реально созданным вами карточкам в этом подключении."]
            menu = []
            for index, row in enumerate(rows):
                try:
                    option_rows = json.loads(row.get("options_json") or "[]")
                except (TypeError, json.JSONDecodeError):
                    option_rows = []
                option_label = " · ".join(
                    f"{option.get('label') or option.get('field')}: {option.get('value')}"
                    for option in option_rows if isinstance(option, dict) and option.get("value")
                )
                name = f"{row['game_name']} · {row['category_name']} · {row['obtaining_name']}"
                if option_label:
                    name += " · " + option_label
                lines.append(f"\n{index + 1}. {name[:150]} · использовано {row['selected_count']} раз")
                menu.append((f"{index + 1}. {name[:42]}", f"m:listing:catalog_popular_pick:{index}"))
            menu.extend((("🔎 Поиск в каталоге", "m:listing:catalog_search:"),
                         ("‹ К каталогу", "m:listing:catalog:")))
            return Reply("\n".join(lines), tuple(menu))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
    async def listing_catalog_popular_pick(self, telegram_id: int, index_value: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id)) or {}
        rows = state.get("popular_rows") or []
        try:
            index = int(index_value)
            row = rows[index]
        except (ValueError, IndexError, TypeError):
            return Reply("Эта позиция устарела. Откройте популярное заново.")
        try:
            _ctx, connection_id, _client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state.get("connection_id") or 0):
                return Reply("Активное подключение изменилось. Откройте популярное заново.")
            try:
                popular_options = json.loads(row.get("options_json") or "[]")
            except (TypeError, json.JSONDecodeError):
                popular_options = []
            if not isinstance(popular_options, list):
                popular_options = []
            self._catalog_state[int(telegram_id)] = {
                "connection_id": connection_id, "query": "Популярное",
                "pages": [{"games": [{"id": str(row["game_id"]), "name": str(row["game_name"]), "type": "GAME"}],
                           "has_next": False, "total": 1}],
                "page_index": 0, "offset": 0,
                "game": {"id": str(row["game_id"]), "name": str(row["game_name"])},
                "categories": [{"id": str(row["category_id"]), "name": str(row["category_name"]), "parent_id": None}],
                "category_path": [], "popular_selected_options": popular_options,
            }
            return await self.listing_catalog_category(telegram_id, str(row["category_id"]))
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_popular_pick: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)
    async def listing_catalog_start(self, telegram_id: int, query: str | None = None) -> Reply:
        """Открывает каталог Playerok; API отдаёт только одну страницу, следующие загружаются по кнопке."""
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            normalized = str(query or "").strip()[:100]
            if normalized and len(normalized) < 2:
                return Reply("Для поиска введите хотя бы 2 символа.")
            cache_key = self._catalog_cache_key("games", normalized.casefold(), None)
            page = await self._catalog_cached(
                ctx.scope, cache_key,
                lambda: client.search_catalog_games(normalized or None, None, 24), 600,
            )
            self._catalog_state[int(telegram_id)] = {
                "connection_id": connection_id, "query": normalized,
                "pages": [page], "page_index": 0, "offset": 0,
                "game": None, "categories": [], "category_path": [],
            }
            return self._listing_catalog_render_games(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_start: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)
    def listing_catalog_search_start(self, telegram_id: int) -> Reply:
        try:
            self.perms.authorize(telegram_id, Feature.EXCEL_IMPORT_LISTING)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        self._dialog[int(telegram_id)] = _Dialog(
            "catalog_search", "query", self.repo.clock() + DIALOG_TTL, {},
        )
        return self._dialog_reply("🔎 Поиск по каталогу Playerok\nВведите название игры или приложения (от 2 до 100 символов).")
    def _listing_catalog_render_games(self, telegram_id: int) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return Reply("Каталог закрыт. Откройте его заново.")
        page = state["pages"][state["page_index"]]
        games = page.get("games") or []
        offset = int(state.get("offset", 0))
        visible = games[offset:offset + 8]
        query = state.get("query") or "весь каталог"
        total = page.get("total")
        count_label = f"Всего совпадений по данным Playerok: {total}" if isinstance(total, int) else f"В этой странице API: {len(games)}"
        lines = ["📚 КАТАЛОГ PLAYEROK", "━━━━━━━━━━━━━━━━━━",
                 f"Поиск: {query}", count_label,
                 f"Страница {state['page_index'] + 1} · показано {len(visible)}"]
        menu = [("🔎 Поиск", "m:listing:catalog_search:"),
                ("🔥 Популярное у меня", "m:listing:catalog_popular:")]
        for game in visible:
            kind = "📱" if str(game.get("type")) in {"APPLICATION", "1"} else "🎮"
            name = str(game.get("name") or "Без названия")[:48]
            lines.append(f"\n{kind} {name}")
            menu.append((f"{kind} {name}", f"m:listing:catalog_game:{game['id']}"))
        nav = []
        if offset > 0 or state["page_index"] > 0:
            nav.append(("‹ Назад", "m:listing:catalog_page:prev"))
        if offset + 8 < len(games) or bool(page.get("has_next")):
            nav.append(("Далее ›", "m:listing:catalog_page:next"))
        menu.extend(nav)
        menu.append(("‹ К выставлению", "m:listing:wizard:"))
        return Reply("\n".join(lines), tuple(menu))
    async def listing_catalog_page(self, telegram_id: int, direction: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return await self.listing_catalog_start(telegram_id)
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state["connection_id"]):
                return Reply("Активное подключение изменилось. Откройте каталог заново.")
            if direction == "prev":
                if int(state["offset"]) > 0:
                    state["offset"] = max(0, int(state["offset"]) - 8)
                elif int(state["page_index"]) > 0:
                    state["page_index"] -= 1
                    prev_page = state["pages"][state["page_index"]]
                    state["offset"] = max(0, ((len(prev_page.get("games") or []) - 1) // 8) * 8)
                return self._listing_catalog_render_games(telegram_id)
            page = state["pages"][state["page_index"]]
            if int(state["offset"]) + 8 < len(page.get("games") or []):
                state["offset"] = int(state["offset"]) + 8
                return self._listing_catalog_render_games(telegram_id)
            if not page.get("has_next") or not page.get("end_cursor"):
                return self._listing_catalog_render_games(telegram_id)
            query, cursor = state.get("query") or "", str(page["end_cursor"])
            cache_key = self._catalog_cache_key("games", query.casefold(), cursor)
            next_page = await self._catalog_cached(
                ctx.scope, cache_key,
                lambda: client.search_catalog_games(query or None, cursor, 24), 600,
            )
            state["pages"].append(next_page)
            state["page_index"] += 1
            state["offset"] = 0
            return self._listing_catalog_render_games(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_page: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)
    async def listing_catalog_game(self, telegram_id: int, game_id: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return Reply("Каталог закрыт. Откройте его заново.")
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state["connection_id"]):
                return Reply("Активное подключение изменилось. Откройте каталог заново.")
            key = self._catalog_cache_key("game", str(game_id))
            game = await self._catalog_cached(ctx.scope, key, lambda: client.get_catalog_game(str(game_id)), 86400)
            categories = list(game.get("categories") or [])
            if not categories:
                return Reply("У этой игры Playerok пока не вернул категории. Выберите другую игру.",
                             (("‹ К каталогу", "m:listing:catalog_page:prev"),))
            state.update({"game": game, "categories": categories, "category_path": []})
            return self._listing_catalog_render_categories(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_game: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)
    def _listing_catalog_render_categories(self, telegram_id: int) -> Reply:
        state = self._catalog_state.get(int(telegram_id)) or {}
        game = state.get("game") or {}
        categories = state.get("categories") or []
        path = list(state.get("category_path") or [])
        parent_id = path[-1] if path else None
        ids = {str(row.get("id")) for row in categories}
        rows = [row for row in categories if (str(row.get("parent_id")) if row.get("parent_id") else None) == parent_id]
        if not path:
            rows = [row for row in categories if not row.get("parent_id") or str(row.get("parent_id")) not in ids]
        menu = []
        lines = [f"🎮 {str(game.get('name') or 'Игра')[:150]}", "Выберите категорию Playerok:"]
        for row in rows[:30]:
            title = str(row.get("name") or "Категория")[:48]
            children = any(str(other.get("parent_id") or "") == str(row.get("id")) for other in categories)
            mark = "📁" if children else "🗂"
            lines.append(f"\n{mark} {title}")
            menu.append((f"{mark} {title}", f"m:listing:catalog_category:{row['id']}"))
        if path:
            menu.append(("‹ Назад к категориям", "m:listing:catalog_cat_back:"))
        else:
            menu.append(("‹ К каталогу", "m:listing:catalog_page:prev"))
        return Reply("\n".join(lines), tuple(menu))
    def listing_catalog_category_back(self, telegram_id: int) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return Reply("Каталог закрыт. Откройте его заново.")
        path = list(state.get("category_path") or [])
        if path:
            path.pop()
        state["category_path"] = path
        return self._listing_catalog_render_categories(telegram_id)
    async def listing_catalog_category(self, telegram_id: int, category_id: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return Reply("Каталог закрыт. Откройте его заново.")
        categories = state.get("categories") or []
        selected = next((row for row in categories if str(row.get("id")) == str(category_id)), None)
        if selected is None:
            return Reply("Категория устарела. Откройте каталог заново.")
        children = [row for row in categories if str(row.get("parent_id") or "") == str(category_id)]
        if children:
            state.setdefault("category_path", []).append(str(category_id))
            return self._listing_catalog_render_categories(telegram_id)
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state["connection_id"]):
                return Reply("Активное подключение изменилось. Откройте каталог заново.")
            key = self._catalog_cache_key("category", str(category_id))
            category = await self._catalog_cached(ctx.scope, key,
                lambda: client.get_catalog_category(str(category_id)), 86400)
            obt_key = self._catalog_cache_key("obtaining", str(category_id))
            obt_page = await asyncio.to_thread(ctx.scope.catalog_cache_get, obt_key, 86400)
            if not isinstance(obt_page, dict):
                obt_page = {"items": await client.get_catalog_obtaining_types(str(category_id))}
                await asyncio.to_thread(ctx.scope.catalog_cache_put, obt_key, obt_page)
            obtaining = list(obt_page.get("items") or [])
            if not obtaining:
                return Reply("Для этой категории Playerok не вернул способы получения.",
                             (("‹ К категориям", "m:listing:catalog_cat_back:"),))
            # Список опций содержит допустимые значения; по одному варианту каждой группы выбираем автоматически.
            grouped: dict[str, list[dict]] = {}
            for option in category.get("options") or []:
                key_name = str(option.get("field") or option.get("group") or option.get("id") or "option")
                grouped.setdefault(key_name, []).append(option)
            option_groups = list(grouped.values())
            available_option_ids = {str(option.get("id")) for option in category.get("options") or []}
            selected_options = [
                option for option in (state.get("popular_selected_options") or [])
                if str(option.get("id") or "") in available_option_ids
            ]
            selected_fields = {str(option.get("field") or "") for option in selected_options}
            ambiguous = []
            for group in option_groups:
                group_field = str(group[0].get("field") or group[0].get("group") or "")
                if group_field and group_field in selected_fields:
                    continue
                if len(group) == 1:
                    selected_options.append(group[0])
                else:
                    ambiguous.append(group)
            state.update({"category": category, "selected_category": selected,
                          "obtaining": obtaining, "option_groups": ambiguous,
                          "option_group_index": 0, "selected_options": selected_options})
            if ambiguous:
                return self._listing_catalog_option_prompt(telegram_id)
            return self._listing_catalog_render_obtaining(telegram_id)
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_category: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)
    def _listing_catalog_option_prompt(self, telegram_id: int) -> Reply:
        state = self._catalog_state.get(int(telegram_id)) or {}
        groups = state.get("option_groups") or []
        index = int(state.get("option_group_index", 0))
        if index >= len(groups):
            return self._listing_catalog_render_obtaining(telegram_id)
        group = groups[index]
        title = str(group[0].get("group") or group[0].get("label") or "Параметр")[:80]
        menu = []
        for option_index, option in enumerate(group[:12]):
            label = str(option.get("value") or option.get("label") or f"Вариант {option_index + 1}")[:48]
            menu.append((label, f"m:listing:catalog_option:{option_index}"))
        menu.append(("‹ К категориям", "m:listing:catalog_cat_back:"))
        return Reply(f"⚙️ Выберите параметр {index + 1}/{len(groups)}\n{title}", tuple(menu))
    def listing_catalog_option(self, telegram_id: int, option_index: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id)) or {}
        groups = state.get("option_groups") or []
        group_index = int(state.get("option_group_index", 0))
        if group_index >= len(groups):
            return Reply("Выбор параметров завершён или устарел.")
        try:
            index = int(option_index)
            option = groups[group_index][index]
        except (ValueError, IndexError, TypeError):
            return Reply("Вариант устарел. Откройте категорию заново.")
        state.setdefault("selected_options", []).append(option)
        state["option_group_index"] = group_index + 1
        return self._listing_catalog_option_prompt(telegram_id)
    def _listing_catalog_render_obtaining(self, telegram_id: int) -> Reply:
        state = self._catalog_state.get(int(telegram_id)) or {}
        category = state.get("selected_category") or {}
        obtaining = state.get("obtaining") or []
        menu = []
        lines = [f"🗂 {category.get('name') or 'Категория'}", "Выберите способ получения:"]
        for row in obtaining[:24]:
            name = str(row.get("name") or "Способ получения")[:48]
            lines.append(f"\n• {name}")
            menu.append((name, f"m:listing:catalog_obtaining:{row['id']}"))
        menu.append(("‹ К категориям", "m:listing:catalog_cat_back:"))
        return Reply("\n".join(lines), tuple(menu))
    async def listing_catalog_obtaining(self, telegram_id: int, obtaining_id: str) -> Reply:
        state = self._catalog_state.get(int(telegram_id))
        if not state:
            return Reply("Каталог закрыт. Откройте его заново.")
        selected = next((row for row in state.get("obtaining") or [] if str(row.get("id")) == str(obtaining_id)), None)
        if selected is None:
            return Reply("Способ получения устарел. Выберите категорию заново.")
        try:
            ctx, connection_id, client = await self._api(telegram_id, Feature.EXCEL_IMPORT_LISTING)
            if connection_id != int(state["connection_id"]):
                return Reply("Активное подключение изменилось. Откройте каталог заново.")
            category = state.get("category") or {}
            category_row = state.get("selected_category") or {}
            cache_key = self._catalog_cache_key("fields", str(category.get("id") or category_row.get("id")), str(obtaining_id))
            cached = await asyncio.to_thread(ctx.scope.catalog_cache_get, cache_key, 86400)
            if isinstance(cached, dict):
                fields = list(cached.get("fields") or [])
            else:
                fields = await client.get_catalog_data_fields(str(category.get("id") or category_row.get("id")), str(obtaining_id))
                await asyncio.to_thread(ctx.scope.catalog_cache_put, cache_key, {"fields": fields})
            active = await asyncio.to_thread(ctx.scope.listing_draft_latest, ("draft",))
            if active:
                return Reply(f"Сначала завершите или отмените черновик #{active['id']}. Каталог не изменил его.",
                             (("▶️ Продолжить", "m:listing:resume:"), ("❌ Отменить черновик", "m:listing:cancel:")))
            game = state.get("game") or {}
            game_id = str(game.get("id") or "")
            game_category_id = str(category.get("id") or category_row.get("id") or "")
            chosen_options = list(state.get("selected_options") or [])
            catalog_cost_key = self._catalog_cost_key(game_id, game_category_id, str(obtaining_id), chosen_options)
            saved_cost = await asyncio.to_thread(ctx.scope.catalog_item_cost, catalog_cost_key)
            payload = {
                "step": "name", "photos": [], "options": chosen_options,
                "data_fields": [], "catalog_source": True, "catalog_cost_key": catalog_cost_key,
                "catalog_existing_cost": saved_cost,
                "game_id": game_id, "game_name": str(game.get("name") or "")[:160],
                "category_name": str(category_row.get("name") or category.get("name") or "")[:160],
                "game_category_id": game_category_id,
                "obtaining_type_id": str(obtaining_id), "obtaining_name": str(selected.get("name") or "")[:160],
                "catalog_fields": fields[:30],
            }
            if saved_cost:
                payload.update({
                    "catalog_cost_rub": float(saved_cost["cost_price_rub"]),
                    "catalog_cost_amount": float(saved_cost["source_amount"]),
                    "catalog_cost_currency": str(saved_cost["source_currency"]),
                    "catalog_cost_rate": float(saved_cost["fx_rate"]) if saved_cost.get("fx_rate") is not None else None,
                })
                payload["catalog_cost_display"] = (
                    f"{saved_cost['source_amount']} {saved_cost['source_currency']}"
                    + (f" × {saved_cost['fx_rate']} = {saved_cost['cost_price_rub']} RUB"
                       if saved_cost["source_currency"] == "USDT" else "")
                )
            payload["name"] = " · ".join(part for part in (payload["game_name"], payload["category_name"], payload["obtaining_name"]) if part)[:140]
            secret_ref = await asyncio.to_thread(self.connections.secrets.put, ctx.user_id,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            draft_id = await asyncio.to_thread(ctx.scope.listing_draft_create, connection_id, "", secret_ref)
            self._dialog[int(telegram_id)] = _Dialog(
                "listing", "name", self.repo.clock() + DIALOG_TTL,
                {"draft_id": draft_id, "connection_id": connection_id},
            )
            self._catalog_state.pop(int(telegram_id), None)
            fields_note = (
                (f"\nПолей для заполнения продавцом: {len(fields)}." if fields else
                 "\nДополнительные данные продавца не требуются.")
                + "\nПоля типа OBTAINING_DATA покупатель заполняет на Playerok при оформлении."
            )
            return self._dialog_reply(
                f"✅ Товар выбран: {payload['name']}\nТип: {payload['obtaining_name']}{fields_note}\n\n"
                "Пришлите название (или `-`, чтобы оставить предложенное)."
            )
        except AccessDenied as error:
            return Reply(f"🚫 {error}")
        except Exception as error:
            log.error("listing_catalog_obtaining: %s", type(error).__name__)
            return await self._api_error(telegram_id, error)
