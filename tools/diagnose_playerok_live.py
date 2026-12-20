"""Безопасная read-only диагностика PlayerokAPI для Stage119.

Запуск из корня проекта:
    python -m tools.diagnose_playerok_live

Токен/сериализованная сессия запрашивается скрытым вводом, не пишется в файл
и не выводится. Скрипт выполняет только небольшие READ-запросы.
"""
from __future__ import annotations

import asyncio
import getpass
import inspect
import os
import re
import sys
from datetime import date, datetime
from enum import Enum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

HEADERS = {"Apollo-Require-Preflight": "true"}
PAUSE_SECONDS = 1.4

_METRIC_RE = re.compile(
    r"view|deal|sale|counter|review.?count|(^|_)count$|total.?count|"
    r"status|direction|operation|event|created.?at|updated.?at|completed.?at|"
    r"refund.?at|approval.?date|has.?next.?page|(^|_)logs?$",
    re.I,
)
_NUMERIC_RE = re.compile(r"view|deal|sale|counter|count", re.I)
_ENUM_RE = re.compile(r"status|direction|operation|event", re.I)
_DATE_RE = re.compile(r"created.?at|updated.?at|completed.?at|refund.?at|approval.?date", re.I)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    try:
        return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)
    except Exception:  # свойства SDK иногда сами выполняют преобразование
        return default


def _names(obj: Any) -> list[str]:
    names: set[str] = set()
    if isinstance(obj, dict):
        names.update(str(k) for k in obj.keys())
    else:
        try:
            names.update(k for k in vars(obj).keys() if isinstance(k, str))
        except Exception:
            pass
        for attr in ("model_fields", "__fields__", "__annotations__"):
            fields = getattr(type(obj), attr, None)
            if isinstance(fields, dict):
                names.update(str(k) for k in fields)
        slots = getattr(type(obj), "__slots__", ())
        if isinstance(slots, str):
            names.add(slots)
        elif isinstance(slots, (tuple, list)):
            names.update(str(k) for k in slots)
    return sorted(n for n in names if n and not n.startswith("_"))


def _safe_value(name: str, value: Any) -> str | None:
    if value is None:
        return "None"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)) and _NUMERIC_RE.search(name):
        return str(value)
    if isinstance(value, Enum):
        return str(value.name or value.value)
    if _ENUM_RE.search(name):
        enum_name = getattr(value, "name", None)
        if enum_name:
            return str(enum_name)
        if isinstance(value, (str, int)):
            return str(value)[:40]
    if _DATE_RE.search(name) and isinstance(value, (str, date, datetime)):
        return str(value)[:32]
    if isinstance(value, (list, tuple)):
        return f"<{type(value).__name__}: {len(value)} элем.>"
    if isinstance(value, dict):
        return f"<dict: {len(value)} ключ.>"
    return "<есть>"


def _shape(label: str, obj: Any, *, nested: tuple[str, ...] = ()) -> None:
    if obj is None:
        print(f"  {label}: нет объекта")
        return
    names = _names(obj)
    print(f"  {label}: type={type(obj).__module__}.{type(obj).__name__}")
    print("    поля: " + (", ".join(names[:100]) if names else "не удалось определить"))
    facts = []
    for name in names:
        if not _METRIC_RE.search(name):
            continue
        value = _get(obj, name)
        if callable(value):
            continue
        shown = _safe_value(name, value)
        if shown is not None:
            facts.append(f"{name}={shown}")
    if facts:
        print("    значения метрик/статусов: " + "; ".join(facts[:35]))
    for child_name in nested:
        child = _get(obj, child_name)
        if child is not None:
            child_names = _names(child)
            print(f"    {child_name}: type={type(child).__name__}; поля=" +
                  (", ".join(child_names[:40]) if child_names else "не определены"))


def _status_code(error: BaseException) -> int | None:
    value = getattr(error, "status_code", None)
    if value is None:
        value = getattr(getattr(error, "response", None), "status_code", None)
    return value if isinstance(value, int) else None


class Probe:
    def __init__(self) -> None:
        self.stopped_by_rate_limit = False

    async def call(self, label: str, method: Any, *args: Any, **kwargs: Any) -> tuple[Any, int | None]:
        if self.stopped_by_rate_limit:
            print(f"[SKIP] {label}: остановлено после HTTP 429")
            return None, 429
        if not callable(method):
            print(f"[MISS] {label}: метода нет в установленном SDK")
            return None, None
        try:
            result = await method(*args, **kwargs)
        except Exception as error:  # noqa: BLE001 — печатаем только безопасные метаданные
            status = _status_code(error)
            suffix = f" HTTP {status}" if status is not None else ""
            print(f"[FAIL] {label}: {type(error).__module__}.{type(error).__name__}{suffix}")
            if status == 429:
                self.stopped_by_rate_limit = True
            await asyncio.sleep(PAUSE_SECONDS)
            return None, status
        print(f"[OK]   {label}: {type(result).__module__}.{type(result).__name__}")
        await asyncio.sleep(PAUSE_SECONDS)
        return result, None


def _page_rows(page: Any, *keys: str) -> list[Any]:
    for key in keys:
        value = _get(page, key)
        if isinstance(value, (list, tuple)):
            return list(value)
    value = _get(page, "items")
    return list(value) if isinstance(value, (list, tuple)) else []


def _page_summary(page: Any, rows: list[Any]) -> None:
    print(f"    записей на странице: {len(rows)}")
    for key in ("total_count", "has_next_page"):
        value = _get(page, key)
        if value is None:
            info = _get(page, "page_info")
            value = _get(info, key)
        if value is not None:
            print(f"    {key}: {value}")
    # Курсор намеренно не печатается: он не нужен для первичной диагностики.


def _method_signature(label: str, method: Any) -> None:
    if not callable(method):
        print(f"  {label}: отсутствует")
        return
    try:
        sig = inspect.signature(method)
    except (TypeError, ValueError):
        sig = "(?)"
    print(f"  {label}{sig}")


def _category_id(item: Any) -> str | None:
    for rel in ("category", "game_category", "gameCategory"):
        val = _get(item, rel)
        ident = _get(val, "id")
        if ident:
            return str(ident)
    for name in ("category_id", "game_category_id", "gameCategoryId"):
        ident = _get(item, name)
        if ident:
            return str(ident)
    return None


def _record_id(obj: Any) -> str | None:
    value = _get(obj, "id")
    return str(value) if value else None


def _restore_cookies(account: Any, cookie_rows: list[dict[str, Any]]) -> None:
    """Восстанавливает только access/refresh так же, как PlayerokClientFactory."""
    from http.cookiejar import Cookie

    http_client = getattr(getattr(account, "http", None), "client", None)
    jar = getattr(getattr(http_client, "cookies", None), "jar", None)
    if jar is None:
        return
    for row in cookie_rows:
        name, value = row.get("name"), row.get("value")
        domain, path = row.get("domain"), row.get("path")
        if name not in {"access", "refresh"} or not isinstance(value, str) or not value:
            continue
        if not isinstance(domain, str) or not (domain == "playerok.com" or domain.endswith(".playerok.com")):
            continue
        if not isinstance(path, str) or not path.startswith("/"):
            path = "/"
        expires = row.get("expires")
        expires = expires if isinstance(expires, int) else None
        jar.set_cookie(Cookie(
            version=0, name=name, value=value, port=None, port_specified=False,
            domain=domain, domain_specified=True, domain_initial_dot=domain.startswith("."),
            path=path, path_specified=True, secure=bool(row.get("secure")),
            expires=expires, discard=expires is None, comment=None, comment_url=None,
            rest={}, rfc2109=False,
        ))


async def run(credentials: str) -> None:
    try:
        from PlayerokAPI import Account
    except ImportError:
        print("PlayerokAPI не установлен. Выполните: pip install -r requirements.txt")
        return

    token = credentials
    cookie_rows: list[dict[str, Any]] = []
    try:
        payload = __import__("json").loads(credentials)
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, dict) and payload.get("__playerok_session_v1__") == 1:
        token = payload.get("token")
        raw = payload.get("cookies")
        if isinstance(raw, list):
            cookie_rows = [row for row in raw if isinstance(row, dict)]
        if not isinstance(token, str) or not token.strip():
            print("Сохранённая сессия имеет неверный формат.")
            return

    try:
        sdk_version = version("PlayerokAPI")
    except PackageNotFoundError:
        sdk_version = "не определена"
    print(f"Python: {sys.version.split()[0]} | PlayerokAPI: {sdk_version}")
    print("Режим: только чтение; максимум 3 записи на страницу; задержка между вызовами.")

    async with Account(token=token, headers=dict(HEADERS), retries=0, rate_limit=None) as account:
        _restore_cookies(account, cookie_rows)
        probe = Probe()

        print("\n=== 1. Доступ и доступные SDK-методы ===")
        me, _ = await probe.call("get_me", account.get_me)
        if me is None:
            print("Авторизованный профиль не получен; дальнейшие запросы пропущены.")
            return
        seller_id = _record_id(me)
        print("  ID профиля получен: да" if seller_id else "  ID профиля получен: нет")
        for label, method in (
            ("games.search", getattr(getattr(account, "games", None), "search", None)),
            ("games.obtaining_types", getattr(getattr(account, "games", None), "obtaining_types", None)),
            ("get_game_category_obtaining_types", getattr(account, "get_game_category_obtaining_types", None)),
            ("games.data_fields", getattr(getattr(account, "games", None), "data_fields", None)),
            ("get_game_category_data_fields", getattr(account, "get_game_category_data_fields", None)),
            ("items.search", getattr(getattr(account, "items", None), "search", None)),
            ("items.get", getattr(getattr(account, "items", None), "get", None)),
            ("deals.search", getattr(getattr(account, "deals", None), "search", None)),
            ("deals.get", getattr(getattr(account, "deals", None), "get", None)),
            ("chats.search", getattr(getattr(account, "chats", None), "search", None)),
            ("get_my_reviews", getattr(account, "get_my_reviews", None)),
            ("testimonials.search", getattr(getattr(account, "testimonials", None), "search", None)),
            ("get_transactions", getattr(account, "get_transactions", None)),
            ("transactions.search", getattr(getattr(account, "transactions", None), "search", None)),
        ):
            _method_signature(label, method)

        print("\n=== 2. Товары: просмотры и счётчики сделок ===")
        if not seller_id:
            print("  ID профиля не получен — поиск своих товаров пропущен.")
            items_page = None
        else:
            items_page, _ = await probe.call(
                "items.search(user_id, first=3)", account.items.search,
                user_id=seller_id, first=3,
            )
        item_rows = _page_rows(items_page, "items") if items_page is not None else []
        if items_page is not None:
            _page_summary(items_page, item_rows)
        sample_item = item_rows[0] if item_rows else None
        if sample_item is not None:
            _shape("товар из списка", sample_item,
                   nested=("category", "game_category", "obtaining_type", "statistics", "stats", "counters"))
            item_id = _record_id(sample_item)
            full_item = None
            if item_id:
                full_item, _ = await probe.call(
                    "items.get(первая карточка)", account.items.get, item_id=item_id,
                )
            if full_item is not None:
                _shape("полная карточка", full_item,
                       nested=("category", "game_category", "obtaining_type", "statistics", "stats", "counters"))
        else:
            print("  В первой странице нет карточек для проверки полей.")

        print("\n=== 3. Каталог игр: поиск по name ===")
        games_api = getattr(account, "games", None)
        game_search = getattr(games_api, "search", None)
        game_page, _ = await probe.call(
            "games.search(name='PUBG', first=3)", game_search,
            name="PUBG", first=3,
        )
        game_rows = _page_rows(game_page, "games", "items") if game_page is not None else []
        if game_page is not None:
            _page_summary(game_page, game_rows)
            for row in game_rows[:3]:
                game_name = str(_get(row, "name", "") or "")[:100]
                print(f"    игра: name={game_name!r}; id={'получен' if _record_id(row) else 'нет'}")

        print("\n=== 4. Каталог: способы получения и поля товара ===")
        category_id = _category_id(sample_item) if sample_item is not None else None
        if not category_id:
            print("  ID категории не найден в первой карточке; запросы каталога пропущены.")
        else:
            games = getattr(account, "games", None)
            modern_ob = getattr(games, "obtaining_types", None)
            legacy_ob = getattr(account, "get_game_category_obtaining_types", None)
            ob_result = None
            ob_status = None
            if callable(modern_ob):
                ob_result, ob_status = await probe.call(
                    "games.obtaining_types(category_id)", modern_ob, category_id,
                )
            if ob_result is None and ob_status == 403 and callable(legacy_ob):
                ob_result, _ = await probe.call(
                    "get_game_category_obtaining_types(legacy)", legacy_ob,
                    game_category_id=category_id, count=3,
                )
            elif ob_result is None and not callable(modern_ob) and callable(legacy_ob):
                ob_result, _ = await probe.call(
                    "get_game_category_obtaining_types", legacy_ob,
                    game_category_id=category_id, count=3,
                )
            ob_rows = _page_rows(ob_result, "obtaining_types", "items") if ob_result is not None else []
            if isinstance(ob_result, (list, tuple)):
                ob_rows = list(ob_result)
            if ob_result is not None:
                _page_summary(ob_result, ob_rows)
                if ob_rows:
                    _shape("способ получения (пример)", ob_rows[0])
            obtaining_id = _record_id(ob_rows[0]) if ob_rows else None
            if obtaining_id:
                modern_fields = getattr(games, "data_fields", None)
                legacy_fields = getattr(account, "get_game_category_data_fields", None)
                fields_result = None
                fields_status = None
                if callable(modern_fields):
                    fields_result, fields_status = await probe.call(
                        "games.data_fields(category_id, obtaining_type_id)", modern_fields,
                        category_id, obtaining_type_id=obtaining_id,
                    )
                if fields_result is None and fields_status == 403 and callable(legacy_fields):
                    fields_result, _ = await probe.call(
                        "get_game_category_data_fields(legacy)", legacy_fields,
                        game_category_id=category_id, obtaining_type_id=obtaining_id, count=3,
                    )
                elif fields_result is None and not callable(modern_fields) and callable(legacy_fields):
                    fields_result, _ = await probe.call(
                        "get_game_category_data_fields", legacy_fields,
                        game_category_id=category_id, obtaining_type_id=obtaining_id, count=3,
                    )
                field_rows = _page_rows(fields_result, "data_fields", "items") if fields_result is not None else []
                if isinstance(fields_result, (list, tuple)):
                    field_rows = list(fields_result)
                if fields_result is not None:
                    _page_summary(fields_result, field_rows)
                    if field_rows:
                        _shape("поле каталога (пример)", field_rows[0])
            else:
                print("  Способ получения не вернулся — data_fields проверить нельзя.")

        print("\n=== 4. Сделки и возвраты ===")
        deals_api = getattr(account, "deals", None)
        deals_search = getattr(deals_api, "search", None)
        deals_page = None
        deals_status = None
        if callable(deals_search):
            deals_page, deals_status = await probe.call(
                'deals.search(filter={direction: OUT}, first=3)', deals_search,
                filter={"direction": "OUT"}, first=3, after=None,
            )
        deal_rows = _page_rows(deals_page, "items") if deals_page is not None else []
        if deals_page is not None:
            _page_summary(deals_page, deal_rows)
        chats_api = getattr(account, "chats", None)
        chats_search = getattr(chats_api, "search", None)
        chats_page, _ = await probe.call("chats.search(first=3)", chats_search, first=3, after=None)
        chat_rows = _page_rows(chats_page, "items") if chats_page is not None else []
        if chats_page is not None:
            _page_summary(chats_page, chat_rows)
        chat_deals: list[Any] = []
        for chat in chat_rows:
            values = _get(chat, "deals") or []
            if isinstance(values, (list, tuple)):
                chat_deals.extend(values)
        print(f"  Сделок внутри загруженных чатов: {len(chat_deals)}")

        deal_candidates = deal_rows or chat_deals
        if deal_candidates:
            sample_deal = deal_candidates[0]
            _shape("сделка (пример)", sample_deal, nested=("item", "logs", "transaction", "review"))
            logs = _get(sample_deal, "logs") or []
            if isinstance(logs, (list, tuple)):
                print(f"  logs в короткой модели: {len(logs)}")
                if logs:
                    _shape("событие из logs", logs[0])
            deal_id = _record_id(sample_deal)
            if deal_id:
                full_deal, _ = await probe.call("deals.get(пример сделки)", getattr(deals_api, "get", None), deal_id)
                if full_deal is not None:
                    _shape("полная сделка", full_deal, nested=("item", "logs", "transaction", "review"))
                    full_logs = _get(full_deal, "logs") or []
                    if isinstance(full_logs, (list, tuple)):
                        print(f"  logs в полной модели: {len(full_logs)}")
                        if full_logs:
                            _shape("событие из полной сделки", full_logs[0])
        else:
            print("  На первой странице сделок и в первых 3 чатах сделок нет.")

        print("\n=== 5. Отзывы и история операций ===")
        legacy_reviews = getattr(account, "get_my_reviews", None)
        review_page = None
        review_status = None
        if callable(legacy_reviews):
            review_page, review_status = await probe.call(
                "get_my_reviews(count=3)", legacy_reviews, count=3, after_cursor=None,
            )
        # PlayerokAPI 0.3.0 has no Account.get_my_reviews: in that case
        # testimonials.search is the primary available endpoint, not merely
        # a fallback after a legacy 403.
        search_reviews = getattr(getattr(account, "testimonials", None), "search", None)
        if review_page is None and callable(search_reviews) and seller_id:
            review_page, _ = await probe.call(
                "testimonials.search(userId, first=3)", search_reviews,
                filter={"userId": seller_id}, first=3, after=None,
            )
        review_rows = []
        if review_page is not None:
            review_rows = _page_rows(review_page, "reviews", "testimonials", "items")
            _page_summary(review_page, review_rows)
            if review_rows:
                _shape("отзыв (пример, текст не выводится)", review_rows[0], nested=("deal", "item", "creator"))

        legacy_transactions = getattr(account, "get_transactions", None)
        transaction_page = None
        transaction_status = None
        if callable(legacy_transactions):
            transaction_page, transaction_status = await probe.call(
                "get_transactions(count=3)", legacy_transactions, count=3, after_cursor=None,
            )
        if transaction_page is None and (transaction_status == 403 or not callable(legacy_transactions)):
            search_transactions = getattr(getattr(account, "transactions", None), "search", None)
            transaction_page, _ = await probe.call(
                "transactions.search(first=3)", search_transactions,
                filter={}, first=3, after=None,
            )
        if transaction_page is not None:
            transaction_rows = _page_rows(transaction_page, "transactions", "items")
            _page_summary(transaction_page, transaction_rows)
            if transaction_rows:
                _shape("операция кошелька (пример)", transaction_rows[0])

        if probe.stopped_by_rate_limit:
            print("\nДиагностика остановлена после HTTP 429, чтобы не усиливать лимит.")

    print("\n=== Завершено ===")
    print("Отчёт не содержит токена, cookie, ID аккаунта/товаров/сделок, имён покупателей или текста отзывов.")
    print("Скопируйте весь вывод терминала и отправьте его сюда.")


def _load_project_env() -> Path:
    """Читает тот же .env, что и приложение (PA_ENV_FILE), не затирая заданные переменные."""
    from bootstrap_env import load_env_file

    path = Path(os.getenv("PA_ENV_FILE", ".env"))
    if path.is_file():
        load_env_file(path)
    return path


def _load_connected_credentials() -> str:
    """Загружает выбранную сессию через PermissionService + UserScope (без обхода IDOR)."""
    from config import Config
    from core.permissions import Feature, PermissionService
    from core.secret_store import create_secret_store
    from database.engine import Database
    from database.repository import Repository

    _load_project_env()
    try:
        config = Config.from_env()
    except (KeyError, ValueError) as error:
        raise RuntimeError(f"Ошибка конфигурации: {error}. Проверьте .env (см. .env.example).") from None
    repo = Repository(Database(config.db_path))
    perms = PermissionService(repo, config)
    telegram_id = int(input("Telegram ID пользователя, к которому подключён тестовый Playerok: ").strip())
    ctx = perms.authorize(telegram_id, Feature.ITEMS_LIST, audit=False)
    scope = ctx.scope.bind(None)
    connections = [row for row in scope.list_connections() if row.status != "disabled" and row.credentials_ref]
    if not connections:
        raise RuntimeError("У пользователя нет активных подключений Playerok с сохранённой сессией.")
    print("Подключения (ID и статус; данные аккаунта не выводятся):")
    for row in connections:
        print(f"  {row.id}: {row.status}")
    raw_id = input("ID подключения (Enter — выбрать единственное): ").strip()
    if raw_id:
        connection_id = int(raw_id)
    elif len(connections) == 1:
        connection_id = connections[0].id
    else:
        raise RuntimeError("У пользователя несколько подключений — укажите ID нужного тестового аккаунта.")
    connection = scope.get_connection(connection_id)
    if connection is None or connection.status == "disabled" or not connection.credentials_ref:
        raise RuntimeError("Подключение недоступно или не содержит сохранённой сессии.")
    secrets = create_secret_store(config)
    credentials = secrets.get(connection.credentials_ref, ctx.user_id)
    print("Сессия загружена из зашифрованного хранилища. Она не будет выведена или сохранена скриптом.")
    return credentials


async def main() -> int:
    try:
        import PlayerokAPI  # noqa: F401
    except ImportError:
        print("PlayerokAPI не установлен. Выполните: pip install -r requirements.txt")
        return 1
    print("Выберите источник сессии:")
    print("  1 — взять уже подключённый аккаунт из зашифрованного хранилища бота (рекомендуется)")
    print("  2 — вручную ввести token/JSON-сессию (ввод будет скрыт)")
    choice = input("Выбор [1]: ").strip() or "1"
    try:
        if choice == "1":
            credentials = _load_connected_credentials()
        elif choice == "2":
            credentials = getpass.getpass("Секрет сессии Playerok (ввод скрыт): ").strip()
        else:
            print("Неизвестный вариант.")
            return 1
        if not credentials:
            print("Пустая сессия — диагностика отменена.")
            return 1
        await run(credentials)
    except Exception as error:  # noqa: BLE001 — без вывода текста исключения, чтобы не утекла сессия
        print(f"Критическая ошибка: {type(error).__module__}.{type(error).__name__} (секрет не выведен)")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
