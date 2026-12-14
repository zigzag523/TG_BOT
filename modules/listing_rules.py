"""Правила выставления товаров из Excel: валидация, размножение (количество / список / шаблон), расписание.

Чистый доменный модуль без Telegram/SDK/БД. Исполнение по расписанию — modules/listing_schedule.py.
Лист «Импорт» (одна строка = один товар) остаётся как есть; здесь — новый лист «Правила»
(одна строка = одно правило, которое даёт N товаров и может повторяться по интервалу).
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from io import BytesIO

from modules.excel import (ExcelInputError, _build_json_examples, _format_sheet, _parse_json_objects, _safe_cell,
                           _style_header, _validate_xlsx, _workbook_module)

RULES_SHEET = "Правила"
RULE_HEADERS = (
    "Вкл", "Метка правила", "Название (шаблон)", "ID категории Playerok", "ID способа получения Playerok",
    "Цена, ₽", "Описание", "Количество", "Варианты (JSON)", "Опции (JSON)", "Данные товара (JSON)",
    "Публиковать", "Интервал, мин", "Старт", "Остановить в", "Макс. запусков",
)
REQUIRED_COLUMNS = ("Название (шаблон)", "ID категории Playerok", "ID способа получения Playerok", "Цена, ₽")

MAX_RULES = 20                      # строк-правил в одном файле
MAX_ITEMS_PER_RUN = 50              # товаров за один запуск правила (как MAX_CREATE_ROWS)
MAX_VARIANTS = 50
MIN_INTERVAL, MAX_INTERVAL = 15, 10080          # минуты: от 15 мин до 7 суток (как у автоматизаций)
MAX_RUNS = 1000
MAX_START_AHEAD = timedelta(days=366)
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")
PLACEHOLDERS = ("n", "i", "total", "run", "date", "time")
VARIANT_KEYS = ("name", "price", "description", "count", "options", "data_fields")
YES = {"да", "yes", "y", "true", "1", "+", "вкл"}
NO = {"нет", "no", "n", "false", "0", "-", "выкл"}


class RulesValidationError(ExcelInputError):
    """Список понятных ошибок формата «Строка 3, колонка «X»: …»."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        shown = self.errors[:60]
        tail = f"\n…и ещё {len(self.errors) - len(shown)} ошибок." if len(self.errors) > len(shown) else ""
        super().__init__("Ошибки в файле:\n" + "\n".join(f"• {e}" for e in shown) + tail)


def _iso(value: datetime) -> str:
    """UTC в том же формате, что и database.repository.iso (…Z): значения безопасно читаются обоими парсерами."""
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ───────────────────────── вспомогательные разборщики ─────────────────────────

def _bool(raw, default: bool) -> bool:
    text = _safe_cell(raw).casefold()
    if not text:
        return default
    if text in YES:
        return True
    if text in NO:
        return False
    raise ValueError("укажите «да» или «нет»")


def _int(raw, low: int, high: int, what: str) -> int | None:
    text = _safe_cell(raw)
    if not text:
        return None
    try:
        value = Decimal(text.replace(" ", "").replace(",", "."))
        if not value.is_finite() or value != value.to_integral_value():
            raise InvalidOperation
        number = int(value)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{what}: нужно целое число от {low} до {high}") from None
    if not low <= number <= high:
        raise ValueError(f"{what}: нужно целое число от {low} до {high}")
    return number


def parse_interval(raw) -> int | None:
    """30 · «30» · «45 мин» · «2 ч» · «1 д» → минуты. Пусто → None (разовое выставление)."""
    text = _safe_cell(raw).casefold().replace(",", ".")
    if not text:
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(мин|м|min|ч|час|h|д|дн|d)?", text)
    if not match:
        raise ValueError("интервал: число минут (30) или с единицей: «45 мин», «2 ч», «1 д»")
    amount = Decimal(match.group(1))
    unit = match.group(2) or "мин"
    factor = 1 if unit in {"мин", "м", "min"} else 60 if unit in {"ч", "час", "h"} else 1440
    minutes = amount * factor
    if minutes != minutes.to_integral_value():
        raise ValueError("интервал должен быть целым числом минут")
    minutes = int(minutes)
    if not MIN_INTERVAL <= minutes <= MAX_INTERVAL:
        raise ValueError(f"интервал: от {MIN_INTERVAL} мин до {MAX_INTERVAL} мин (7 суток)")
    return minutes


def parse_moment(raw, tz: tzinfo, what: str) -> datetime | None:
    """Дата-время в часовом поясе пользователя → UTC. Принимает ячейку-дату Excel или текст."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    value: datetime | None = None
    if isinstance(raw, datetime):
        value = raw
    else:
        text = _safe_cell(raw)
        for pattern in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y %H:%M:%S",
                        "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%d.%m.%Y"):
            try:
                value = datetime.strptime(text, pattern)
                break
            except ValueError:
                continue
    if value is None:
        raise ValueError(f"{what}: формат ГГГГ-ММ-ДД ЧЧ:ММ (например 2026-12-10 09:00) или дата Excel")
    if value.tzinfo is None:
        value = value.replace(tzinfo=tz)
    return value.astimezone(timezone.utc)


def describe_json_error(error: json.JSONDecodeError, text: str) -> str:
    hint = ""
    if any(ch in text for ch in "“”„«»‘’"):
        hint = " Похоже, Excel заменил прямые кавычки \" на «ёлочки»/«завитушки» — вставляйте JSON как текст и отключите автозамену."
    elif "'" in text and '"' not in text:
        hint = " В JSON строки пишутся в двойных кавычках \" (одинарные ' не подходят)."
    return (f"не удалось разобрать JSON: {error.msg} (строка {error.lineno}, символ {error.colno}).{hint} "
            "Проверка: вставьте значение на jsonlint.com или оставьте поле пустым.")


def _json_cell(raw, what: str) -> object | None:
    if raw is None or str(raw).strip() == "":
        return None
    text = str(raw).strip()
    if len(text) > 32_000:
        raise ValueError(f"{what}: слишком большой JSON (максимум 32 КБ)")
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(f"{what}: {describe_json_error(error, text)}") from None


def validate_template(text: str, what: str) -> None:
    """Шаблон допускает только {n} {n:03} {i} {total} {run} {date} {time}; всё прочее в {} — ошибка."""
    for match in PLACEHOLDER_RE.finditer(text):
        body = match.group(1)
        name, _, width = body.partition(":")
        if name not in PLACEHOLDERS or (width and not (width.isdigit() and 1 <= int(width) <= 6)) \
                or (width and name not in {"n", "i", "run", "total"}):
            close = difflib.get_close_matches(name, PLACEHOLDERS, n=1)
            hint = f" Возможно, вы имели в виду {{{close[0]}}}." if close else ""
            raise ValueError(f"{what}: неизвестная подстановка {{{body}}}. Доступно: "
                             + ", ".join("{" + p + "}" for p in PLACEHOLDERS) + " и {n:03} (с нулями)." + hint)
    stripped = PLACEHOLDER_RE.sub("", text)
    if "{" in stripped or "}" in stripped:
        raise ValueError(f"{what}: лишняя фигурная скобка. Для подстановок используйте {{n}}, {{date}} и т.п.")


def render_template(text: str, values: dict[str, object]) -> str:
    def replace(match):
        name, _, width = match.group(1).partition(":")
        value = values[name]
        return str(value).zfill(int(width)) if width and isinstance(value, int) else str(value)
    return PLACEHOLDER_RE.sub(replace, text)


def _price(raw, what: str) -> int:
    try:
        value = Decimal(_safe_cell(raw).replace(" ", "").replace(",", "."))
        if not value.is_finite() or value <= 0 or value != value.to_integral_value() or value > Decimal("1000000000000"):
            raise InvalidOperation
        return int(value)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{what}: цена — положительное целое число в рублях") from None


def build_visual_rule(payload: dict) -> dict:
    """Validate a Mini App visual-builder payload and return the same DTO as the Excel parser.

    The builder intentionally supports only the existing listing-rule engine: scheduled creation
    of drafts or published cards. It does not introduce a second automation runtime.
    """
    if not isinstance(payload, dict):
        raise ValueError("Ожидается объект правила.")
    allowed = {
        "key", "name", "category_id", "obtaining_id", "price", "description",
        "quantity", "publish", "interval_minutes", "max_runs",
    }
    if set(payload) - allowed:
        raise ValueError("Правило содержит неподдерживаемые поля.")

    key = str(payload.get("key") or "").strip()
    if not KEY_RE.fullmatch(key):
        raise ValueError("Метка: используйте 1–32 латинских символа, цифры, _ или -.")

    name = payload.get("name")
    description = payload.get("description", "")
    category = payload.get("category_id")
    obtaining = payload.get("obtaining_id")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
        raise ValueError("Название обязательно, максимум 200 символов.")
    if not isinstance(description, str) or len(description) > 5000:
        raise ValueError("Описание должно быть строкой до 5000 символов.")
    try:
        validate_template(name.strip(), "название")
        validate_template(description, "описание")
    except ValueError as error:
        raise ValueError(str(error)) from None

    for label, value in (("ID категории", category), ("ID способа получения", obtaining)):
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 128 \
                or any(ch.isspace() for ch in value.strip()):
            raise ValueError(f"{label}: укажите ID до 128 символов без пробелов.")

    price = _price(payload.get("price"), "цена")
    quantity = payload.get("quantity", 1)
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= MAX_ITEMS_PER_RUN:
        raise ValueError(f"Количество за запуск: от 1 до {MAX_ITEMS_PER_RUN}.")
    publish = payload.get("publish", False)
    if not isinstance(publish, bool):
        raise ValueError("Публикация должна быть включена или выключена.")

    interval = payload.get("interval_minutes")
    if interval is not None:
        if isinstance(interval, bool) or not isinstance(interval, int) or not MIN_INTERVAL <= interval <= MAX_INTERVAL:
            raise ValueError(f"Интервал: от {MIN_INTERVAL} до {MAX_INTERVAL} минут.")
    max_runs = payload.get("max_runs")
    if max_runs is not None:
        if interval is None or isinstance(max_runs, bool) or not isinstance(max_runs, int) or not 1 <= max_runs <= MAX_RUNS:
            raise ValueError("Максимум запусков от 1 до 1000 доступен только для повторяющегося правила.")

    return {
        "row": 0, "enabled": True, "key": key, "name": name.strip(),
        "description": description, "game_category_id": category.strip(),
        "obtaining_type_id": obtaining.strip(), "price": price,
        "options": [], "data_fields": [], "variants": None,
        "quantity": quantity, "per_run": quantity, "publish": publish,
        "interval_minutes": interval, "start_at": None, "stop_at": None,
        "max_runs": max_runs,
    }


# ───────────────────────── разбор листа «Правила» ─────────────────────────

def _json_rows(parsed, kind: str, row_no: int, field: str) -> list[dict]:
    """Единые проверки формата опций/полей данных (те же, что у листа «Импорт»)."""
    if parsed is None:
        return []
    try:
        return _parse_json_objects(json.dumps(parsed, ensure_ascii=False), row_no=row_no, field_name=field, kind=kind)
    except ExcelInputError as error:
        raise ValueError(str(error).replace(f"Строка {row_no}: ", "")) from None


def _parse_variants(parsed, row_no: int) -> list[dict]:
    field = "Варианты (JSON)"
    if not isinstance(parsed, list) or not parsed or any(not isinstance(v, dict) for v in parsed):
        raise ValueError(f"{field}: нужен непустой массив объектов, например [{{\"name\":\"Ключ A\",\"count\":3}}]")
    if len(parsed) > MAX_VARIANTS:
        raise ValueError(f"{field}: не больше {MAX_VARIANTS} вариантов")
    variants = []
    for index, raw in enumerate(parsed, start=1):
        unknown = [k for k in raw if k not in VARIANT_KEYS]
        if unknown:
            close = difflib.get_close_matches(unknown[0], VARIANT_KEYS, n=1)
            hint = f" Возможно, {close[0]}?" if close else ""
            raise ValueError(f"{field}: вариант №{index} — неизвестный ключ «{unknown[0]}». Допустимо: "
                             + ", ".join(VARIANT_KEYS) + "." + hint)
        variant: dict = {}
        if "name" in raw:
            if not isinstance(raw["name"], str) or not raw["name"].strip():
                raise ValueError(f"{field}: вариант №{index} — name должен быть непустой строкой")
            validate_template(raw["name"], f"{field}: вариант №{index} name")
            variant["name"] = raw["name"].strip()
        if "description" in raw:
            if not isinstance(raw["description"], str):
                raise ValueError(f"{field}: вариант №{index} — description должен быть строкой")
            validate_template(raw["description"], f"{field}: вариант №{index} description")
            variant["description"] = raw["description"]
        if "price" in raw:
            variant["price"] = _price(raw["price"], f"{field}: вариант №{index}")
        count = raw.get("count", 1)
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_ITEMS_PER_RUN:
            raise ValueError(f"{field}: вариант №{index} — count от 1 до {MAX_ITEMS_PER_RUN}")
        variant["count"] = count
        for key, kind in (("options", "options"), ("data_fields", "fields")):
            if key in raw:
                variant[key] = _json_rows(raw[key], kind, row_no, f"{field}: вариант №{index} {key}")
        variants.append(variant)
    return variants


def parse_rules_workbook(payload: bytes, *, tz: tzinfo = timezone.utc, now: datetime | None = None) -> list[dict]:
    """Читает лист «Правила». Возвращает правила; при любых ошибках — RulesValidationError со ВСЕМИ ошибками."""
    _validate_xlsx(payload)
    openpyxl = _workbook_module()
    now = now or datetime.now(timezone.utc)
    try:
        formulas = openpyxl.load_workbook(BytesIO(payload), read_only=True, data_only=False)
        values = openpyxl.load_workbook(BytesIO(payload), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ExcelInputError("Не удалось прочитать Excel-файл.") from exc
    try:
        if RULES_SHEET not in values.sheetnames:
            raise ExcelInputError(f"Не найден лист «{RULES_SHEET}». Скачайте шаблон: /rules_template.")
        for row in formulas[RULES_SHEET].iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    raise ExcelInputError("Формулы запрещены. Вставляйте готовые значения.")
        rows = values[RULES_SHEET].iter_rows(values_only=True)
        header = next(rows, None)
        if not header:
            raise ExcelInputError(f"Лист «{RULES_SHEET}» пустой.")
        index = {_safe_cell(v).casefold(): i for i, v in enumerate(header) if _safe_cell(v)}
        missing = [c for c in REQUIRED_COLUMNS if c.casefold() not in index]
        if missing:
            raise ExcelInputError("Нет обязательных колонок: " + ", ".join(f"«{c}»" for c in missing)
                                  + ". Не переименовывайте заголовки — возьмите свежий шаблон.")
        unknown_cols = [_safe_cell(v) for v in header if _safe_cell(v) and _safe_cell(v).casefold()
                        not in {h.casefold() for h in RULE_HEADERS}]
        errors: list[str] = []
        if unknown_cols:
            errors.append("Неизвестные колонки: " + ", ".join(f"«{c}»" for c in unknown_cols)
                          + " (лишнее удалите, чтобы значения не потерялись).")

        rules, keys, fingerprints, data_rows = [], {}, {}, 0
        for row_no, row in enumerate(rows, start=2):
            if not row or not any(v is not None and str(v).strip() for v in row):
                continue
            data_rows += 1
            if data_rows > MAX_RULES:
                raise ExcelInputError(f"В файле больше {MAX_RULES} правил. Разбейте на несколько файлов.")

            def cell(name):
                i = index.get(name.casefold())
                return row[i] if i is not None and i < len(row) else None

            def fail(column: str, message: str) -> None:
                errors.append(f"Строка {row_no}, колонка «{column}»: {message}")

            rule: dict = {"row": row_no}
            try:
                rule["enabled"] = _bool(cell("Вкл"), True)
            except ValueError as e:
                fail("Вкл", str(e))
            key = _safe_cell(cell("Метка правила")) or f"row{row_no}"
            if not KEY_RE.match(key):
                fail("Метка правила", "латиница, цифры, _ и -, до 32 символов (например, keys-30min)")
            elif key in keys:
                fail("Метка правила", f"метка «{key}» уже есть в строке {keys[key]} — метки должны быть уникальны")
            else:
                keys[key] = row_no
            rule["key"] = key

            name = _safe_cell(cell("Название (шаблон)"))
            if not name:
                fail("Название (шаблон)", "обязательное поле")
            else:
                try:
                    validate_template(name, "название")
                except ValueError as e:
                    fail("Название (шаблон)", str(e).replace("название: ", ""))
            description = _safe_cell(cell("Описание"))
            try:
                validate_template(description, "описание")
            except ValueError as e:
                fail("Описание", str(e).replace("описание: ", ""))
            category, obtaining = _safe_cell(cell("ID категории Playerok")), _safe_cell(cell("ID способа получения Playerok"))
            for column, value in (("ID категории Playerok", category), ("ID способа получения Playerok", obtaining)):
                if not value:
                    fail(column, "обязательное поле (подставляется командой /excel_import_from ID_КАРТОЧКИ)")
                elif len(value) > 128 or any(ch in value for ch in "\r\n\t "):
                    fail(column, "ID — одна строка без пробелов, до 128 символов")
            if len(name) > 200 or len(description) > 5000:
                fail("Название (шаблон)", "слишком длинное значение (название ≤140 после подстановок, описание ≤5000)")
            try:
                rule["price"] = _price(cell("Цена, ₽"), "цена")
            except ValueError as e:
                fail("Цена, ₽", str(e).replace("цена: ", ""))
            for column, kind, field in (("Опции (JSON)", "options", "options"),
                                        ("Данные товара (JSON)", "fields", "data_fields")):
                try:
                    rule[field] = _json_rows(_json_cell(cell(column), column), kind, row_no, column)
                except ValueError as e:
                    fail(column, str(e).split(": ", 1)[-1] if str(e).startswith(column) else str(e))
                    rule[field] = []
            variants = None
            try:
                parsed_variants = _json_cell(cell("Варианты (JSON)"), "Варианты (JSON)")
                variants = _parse_variants(parsed_variants, row_no) if parsed_variants is not None else None
            except ValueError as e:
                fail("Варианты (JSON)", str(e).replace("Варианты (JSON): ", "", 1))
            qty_raw = cell("Количество")
            try:
                qty = _int(qty_raw, 1, MAX_ITEMS_PER_RUN, "количество")
            except ValueError as e:
                fail("Количество", str(e).replace("количество: ", ""))
                qty = None
            if variants and qty not in (None, 1):
                fail("Количество", "при заполненных «Вариантах» количество задаётся внутри варианта (\"count\") — оставьте колонку пустой")
            rule["variants"], rule["quantity"] = variants, qty or 1
            total = sum(v["count"] for v in variants) if variants else rule["quantity"]
            if total > MAX_ITEMS_PER_RUN:
                fail("Количество", f"за один запуск не больше {MAX_ITEMS_PER_RUN} товаров (сейчас {total})")
            rule["per_run"] = total

            try:
                rule["publish"] = _bool(cell("Публиковать"), False)
            except ValueError as e:
                fail("Публиковать", str(e))
            interval = start = stop = max_runs = None
            try:
                interval = parse_interval(cell("Интервал, мин"))
            except ValueError as e:
                fail("Интервал, мин", str(e).replace("интервал: ", ""))
            try:
                start = parse_moment(cell("Старт"), tz, "старт")
                stop = parse_moment(cell("Остановить в"), tz, "остановка")
                max_runs = _int(cell("Макс. запусков"), 1, MAX_RUNS, "макс. запусков")
            except ValueError as e:
                fail("Старт / Остановить в / Макс. запусков", str(e))
            if interval is None and (stop is not None or max_runs is not None):
                fail("Интервал, мин", "«Остановить в» и «Макс. запусков» имеют смысл только с интервалом — укажите интервал")
            if start is not None and start - now > MAX_START_AHEAD:
                fail("Старт", "слишком далеко в будущем (не больше года)")
            if stop is not None and stop <= (start or now):
                fail("Остановить в", "время остановки должно быть позже старта (и позже текущего момента)")
            rule.update(interval_minutes=interval, start_at=_iso(start) if start else None,
                        stop_at=_iso(stop) if stop else None, max_runs=max_runs)
            rule.update(name=name, description=description, game_category_id=category, obtaining_type_id=obtaining)
            fp = rule_fingerprint(rule)
            if fp in fingerprints:
                fail("Метка правила", f"правило полностью совпадает со строкой {fingerprints[fp]} — это дубль, удалите одну из строк")
            fingerprints.setdefault(fp, row_no)
            rules.append(rule)
        if errors:
            raise RulesValidationError(errors)
        if not rules:
            raise ExcelInputError(f"В файле нет заполненных правил. Заполните лист «{RULES_SHEET}».")
        return rules
    finally:
        formulas.close()
        values.close()


def rule_fingerprint(rule: dict) -> str:
    """Отпечаток содержимого правила без метки/строки/расписания: для поиска дублей одинаковых правил."""
    body = {k: rule.get(k) for k in ("name", "description", "game_category_id", "obtaining_type_id", "price",
                                     "options", "data_fields", "variants", "quantity", "publish")}
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ───────────────────────── размножение правила в товары ─────────────────────────

def expand_rule(rule: dict, *, run_no: int, now: datetime, tz: tzinfo = timezone.utc) -> list[dict]:
    """Правило → список готовых payload для create_item. Один запуск = детерминированный набор.

    «_idem» — ключ идемпотентности (метка + номер запуска + позиция + содержимое): повторная обработка
    того же запуска (рестарт, повтор после сбоя) не создаёт дубль.
    """
    local = now.astimezone(tz)
    base = {"name": rule["name"], "description": rule.get("description", ""), "price": rule["price"],
            "options": rule.get("options") or [], "data_fields": rule.get("data_fields") or []}
    plan: list[dict] = []
    if rule.get("variants"):
        for variant in rule["variants"]:
            merged = {**base, **{k: v for k, v in variant.items() if k != "count"}}
            plan.extend(dict(merged) for _ in range(variant["count"]))
    else:
        plan = [dict(base) for _ in range(int(rule.get("quantity") or 1))]
    total = len(plan)
    items = []
    for position, spec in enumerate(plan, start=1):
        values = {"n": position, "i": position, "total": total, "run": run_no,
                  "date": local.strftime("%Y-%m-%d"), "time": local.strftime("%H:%M")}
        name = render_template(spec["name"], values).strip()
        if not name or len(name) > 140:
            raise ExcelInputError(f"Правило «{rule['key']}»: название после подстановок должно быть 1–140 символов "
                                  f"(позиция {position}: {len(name)}).")
        source_snapshot = rule.get("source_snapshot") if isinstance(rule.get("source_snapshot"), dict) else None
        item = {"game_category_id": (source_snapshot or {}).get("category_id") or rule["game_category_id"],
                "obtaining_type_id": (source_snapshot or {}).get("obtaining_id") or rule["obtaining_type_id"],
                "name": name, "price": int(spec["price"]), "description": render_template(spec["description"], values),
                "options": spec["options"], "data_fields": spec["data_fields"], "attachments": []}
        canonical = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        item["_idem"] = hashlib.sha256(f"{rule['key']}|{run_no}|{position}|{canonical}".encode("utf-8")).hexdigest()
        item["_position"] = position
        items.append(item)
    return items


# ───────────────────────── расписание ─────────────────────────

def initial_schedule(rule: dict, now: datetime) -> dict:
    """Начальное состояние расписания правила (все моменты — ISO UTC)."""
    start = datetime.fromisoformat(rule["start_at"]) if rule.get("start_at") else now
    return {"interval_minutes": rule.get("interval_minutes"), "next_run_at": _iso(start),
            "stop_at": rule.get("stop_at"), "max_runs": rule.get("max_runs"), "runs_completed": 0,
            "current_run": None, "consecutive_failures": 0}


def schedule_state(st: dict, now: datetime) -> tuple[str, str]:
    """(код, пояснение): due | wait | finished. Остановку по времени/числу запусков проверяем до запуска."""
    if st.get("max_runs") is not None and int(st.get("runs_completed", 0)) >= int(st["max_runs"]):
        return "finished", "достигнут лимит запусков"
    if st.get("stop_at") and now >= datetime.fromisoformat(st["stop_at"]):
        return "finished", "наступило время остановки"
    if now >= datetime.fromisoformat(st["next_run_at"]):
        return "due", ""
    return "wait", ""


def advance(st: dict, now: datetime) -> str | None:
    """Следующий запуск = предыдущий плановый + k·интервал, строго в будущем (пропущенные тики не догоняются пачкой)."""
    interval = st.get("interval_minutes")
    if not interval:
        return None
    step = timedelta(minutes=int(interval))
    planned = datetime.fromisoformat(st["next_run_at"])
    if now >= planned:
        planned += step * ((now - planned) // step + 1)
    return _iso(planned)


# ───────────────────────── Excel: шаблон и журнал ─────────────────────────

_EXAMPLE_ROWS = (
    # Вкл, Метка, Название, Кат., Спос., Цена, Описание, Кол-во, Варианты, Опции, Данные, Публиковать, Интервал, Старт, Стоп, Макс.
    ("да", "keys-x10", "Ключ активации #{n}", "ID_КАТЕГОРИИ", "ID_СПОСОБА", 150, "Мгновенная выдача", 10,
     None, "[]", "[]", "нет", None, None, None, None),
    ("да", "acc-30min", "Аккаунт {date} №{n:02}", "ID_КАТЕГОРИИ", "ID_СПОСОБА", 350, "Выставлено {date} в {time}", 3,
     None, "[]", "[]", "да", 30, "2026-12-10 09:00", "2026-12-10 21:00", None),
    ("да", "mix", "Набор «{n}/{total}»", "ID_КАТЕГОРИИ", "ID_СПОСОБА", 100, "",
     None, '[{"name":"Набор Базовый","count":2},{"name":"Набор Премиум","price":250,"count":1}]',
     "[]", "[]", "нет", "2 ч", None, None, 5),
)


def build_rules_template_workbook(*, prefill: dict | None = None) -> bytes:
    """Шаблон: лист «Правила» (пустой, с подсказками и проверкой ввода) + «Инструкция», «Примеры», «Справочник JSON»."""
    openpyxl = _workbook_module()
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = RULES_SHEET
    ws.sheet_properties.tabColor = "3182CE"
    ws.append(list(RULE_HEADERS))
    prefill = prefill or {}
    first = [None] * len(RULE_HEADERS)
    first[RULE_HEADERS.index("ID категории Playerok")] = prefill.get("category_id")
    first[RULE_HEADERS.index("ID способа получения Playerok")] = prefill.get("obtaining_id")
    if prefill.get("options"):
        first[RULE_HEADERS.index("Опции (JSON)")] = json.dumps(prefill["options"], ensure_ascii=False)
    ws.append(first)
    hints = {
        "Вкл": "да/нет. «нет» — строка пропускается (удобно временно отключить правило). Пусто = да.",
        "Метка правила": "Короткое уникальное имя: латиница, цифры, _ и -. По метке повторная загрузка ОБНОВЛЯЕТ правило, а не создаёт второе. Пусто — row<N>.",
        "Название (шаблон)": "Обязательно. Подстановки: {n} номер товара в запуске, {n:03} с нулями, {total}, {run} номер запуска, {date}, {time}. До 140 символов после подстановок.",
        "ID категории Playerok": "Обязательно. Не название! Получите командой /excel_import_from ССЫЛКА_НА_ПОХОЖУЮ_КАРТОЧКУ.",
        "ID способа получения Playerok": "Обязательно. Должен относиться к категории. Подставляется той же командой.",
        "Цена, ₽": "Обязательно. Целое число > 0.",
        "Описание": "Необязательно. Подстановки те же, что в названии.",
        "Количество": "Сколько ОДИНАКОВЫХ товаров выставить за запуск (1–50). Пусто = 1. Не заполняйте вместе с «Варианты».",
        "Варианты (JSON)": 'Необязательно. Список разных товаров: [{"name":"A","count":3},{"name":"B","price":200}]. Ключи: name, price, description, count, options, data_fields.',
        "Опции (JSON)": "Необязательно. Массив опций категории; пусто или [] если не нужны. Формат — лист «Справочник JSON».",
        "Данные товара (JSON)": "Необязательно. Массив полей ITEM_DATA; пусто или [] если не нужны.",
        "Публиковать": "да — после создания и проверки публиковать на бесплатном тарифе. нет (по умолчанию) — только черновики.",
        "Интервал, мин": "Пусто = выставить один раз сразу после подтверждения. Иначе повторять: 30, «45 мин», «2 ч», «1 д» (от 15 мин до 7 суток). Нужна «Повторная автоматизация».",
        "Старт": "Когда начать (ваш часовой пояс из /timezone): 2026-12-10 09:00. Пусто = сразу.",
        "Остановить в": "Когда прекратить повторы (только с интервалом). Пусто = не ограничено по времени.",
        "Макс. запусков": "Сколько запусков сделать, затем остановиться (только с интервалом). Пусто = не ограничено.",
    }
    widths = (7, 16, 30, 24, 28, 12, 34, 12, 44, 36, 36, 13, 14, 18, 18, 14)
    text_cols = {i for i, h in enumerate(RULE_HEADERS, start=1)
                 if h not in ("Цена, ₽", "Количество", "Интервал, мин", "Макс. запусков")}
    last = MAX_RULES + 1
    for idx, (header, width) in enumerate(zip(RULE_HEADERS, widths), start=1):
        letter = get_column_letter(idx)
        ws.column_dimensions[letter].width = width
        ws.cell(1, idx).comment = Comment(hints[header], "Playerok Assistant", width=320, height=140)
        for row_no in range(2, last + 1):
            c = ws.cell(row_no, idx)
            c.alignment = Alignment(vertical="top", wrap_text=True)
            if idx in text_cols:
                c.number_format = "@"
            if row_no % 2 == 0:
                c.fill = PatternFill("solid", fgColor="FFF9DB")
    _style_header(ws)
    ws.freeze_panes = "C2"
    ws.sheet_view.showGridLines = False
    ws.auto_filter.ref = f"A1:{get_column_letter(len(RULE_HEADERS))}{last}"

    def validation(kind, formula1, col, error, operator=None, formula2=None):
        dv = DataValidation(type=kind, operator=operator, formula1=formula1, formula2=formula2, allow_blank=True)
        dv.error, dv.errorTitle = error, "Некорректное значение"
        ws.add_data_validation(dv)
        dv.add(f"{col}2:{col}{last}")

    validation("list", '"да,нет"', "A", "Выберите да или нет.")
    validation("list", '"да,нет"', "L", "Выберите да или нет.")
    validation("whole", "0", "F", "Цена — целое число больше нуля.", "greaterThan")
    validation("whole", "1", "H", f"Количество — целое от 1 до {MAX_ITEMS_PER_RUN}.", "between", str(MAX_ITEMS_PER_RUN))
    validation("whole", "1", "P", f"Макс. запусков — целое от 1 до {MAX_RUNS}.", "between", str(MAX_RUNS))

    guide = wb.create_sheet("Инструкция")
    rows = [
        ("Как пользоваться листом «Правила»",),
        ("1. Одна строка = одно ПРАВИЛО. Правило описывает товар и сколько таких товаров выставлять за запуск.",),
        ("2. Минимум: Название, ID категории, ID способа получения, Цена. Остальное — по желанию (колонки с подсказками при наведении на заголовок).",),
        (f"3. N одинаковых товаров: колонка «Количество» (до {MAX_ITEMS_PER_RUN}). Разные товары одним правилом: «Варианты (JSON)». Нумерация и даты в названии: {{n}}, {{date}}.",),
        ("4. Одноразово: оставьте «Интервал» пустым. Периодически: укажите интервал (например 30), при желании Старт, «Остановить в» или «Макс. запусков».",),
        ("5. По умолчанию создаются ЧЕРНОВИКИ. Публикация — только если в колонке «Публиковать» стоит «да».",),
        ("6. Отправьте файл боту после /rules_template (в течение 15 минут). Бот покажет предпросмотр и ошибки; пока вы не нажмёте «Подтвердить», ничего не создаётся.",),
        ("7. Ошибки показываются списком: «Строка 3, колонка «Цена, ₽»: …». Исправьте и отправьте файл заново — ничего не будет создано наполовину.",),
        ("8. Повторная загрузка с той же «Меткой правила» заменяет прежнее расписание этого правила. Уже созданные товары не дублируются.",),
        ("9. Остановить: /rules_stop МЕТКА (можно возобновить /rules_resume МЕТКА). Состояние и журнал: /rules_status, /rules_log.",),
        ("10. Не вставляйте cookies, токены и пароль от аккаунта Playerok. Формулы запрещены.",),
        ("",),
        ("Колонка", "Обязательна", "Формат", "Пример"),
    ]
    for row in rows:
        guide.append(list(row))
    spec = [
        ("Вкл", "нет", "да / нет (пусто = да)", "да"),
        ("Метка правила", "нет*", "латиница, цифры, _ -, ≤32", "keys-30min"),
        ("Название (шаблон)", "да", "текст ≤140 + подстановки", "Ключ #{n}"),
        ("ID категории Playerok", "да", "ID, не название", "ID_КАТЕГОРИИ"),
        ("ID способа получения Playerok", "да", "ID", "ID_СПОСОБА"),
        ("Цена, ₽", "да", "целое > 0", "150"),
        ("Описание", "нет", "текст ≤5000 + подстановки", "Выдача сразу"),
        ("Количество", "нет", f"целое 1–{MAX_ITEMS_PER_RUN} (пусто = 1)", "10"),
        ("Варианты (JSON)", "нет", "массив объектов", '[{"name":"A","count":2}]'),
        ("Опции (JSON)", "нет", "массив опций категории", "[]"),
        ("Данные товара (JSON)", "нет", "массив полей ITEM_DATA", "[]"),
        ("Публиковать", "нет", "да / нет (по умолчанию нет)", "нет"),
        ("Интервал, мин", "нет", "15…10080: 30 · 45 мин · 2 ч · 1 д", "30"),
        ("Старт", "нет", "ГГГГ-ММ-ДД ЧЧ:ММ, ваш часовой пояс", "2026-12-10 09:00"),
        ("Остановить в", "нет", "ГГГГ-ММ-ДД ЧЧ:ММ (нужен интервал)", "2026-12-10 21:00"),
        ("Макс. запусков", "нет", f"целое 1–{MAX_RUNS} (нужен интервал)", "5"),
    ]
    for row in spec:
        guide.append(list(row))
    guide.append(["* Метка желательна для повторяющихся правил: по ней правило находится при остановке и обновлении."])
    guide.column_dimensions["A"].width = 34
    for col, width in {"B": 14, "C": 44, "D": 30}.items():
        guide.column_dimensions[col].width = width
    guide["A1"].font = Font(name="Aptos Display", size=14, bold=True, color="243B53")
    _style_header(guide, 13)
    _format_sheet_from(guide, 14)
    guide.sheet_view.showGridLines = False

    examples = wb.create_sheet("Примеры")
    examples.append(list(RULE_HEADERS))
    for row in _EXAMPLE_ROWS:
        examples.append(list(row))
    examples.append([])
    examples.append(["Строка 1: 10 одинаковых товаров один раз, черновики. Строка 2: каждые 30 минут по 3 товара, 10 декабря с 09:00 до 21:00, с публикацией."])
    examples.append(["Строка 3: каждые 2 часа набор из 3 товаров (2 «Базовых» + 1 «Премиум» по 250 ₽), всего 5 запусков. ID_КАТЕГОРИИ/ID_СПОСОБА — заглушки."])
    examples.append(["Бот обрабатывает ТОЛЬКО лист «Правила». Лист «Примеры» справочный."])
    _style_header(examples)
    for idx, width in enumerate(widths, start=1):
        examples.column_dimensions[get_column_letter(idx)].width = width
    for row in examples.iter_rows(min_row=2, max_row=1 + len(_EXAMPLE_ROWS)):
        for c in row:
            c.number_format = "@" if c.column in text_cols else "General"
            c.alignment = Alignment(vertical="top", wrap_text=True)
            c.fill = PatternFill("solid", fgColor="FFF9DB")
    examples.sheet_view.showGridLines = False

    _build_json_examples(wb)
    wb["Примеры JSON"].title = "Справочник JSON"
    ref = wb["Справочник JSON"]
    ref.append(["Варианты (JSON)", '[{"name":"Набор A","count":2},{"name":"Набор B","price":250,"description":"Особый","count":1}]',
                "Разные товары одним правилом. Ключи: name, price, description, count (1–50), options, data_fields. Незаданное берётся из строки правила."])
    ref.append(["Свои данные у каждого товара", '[{"name":"Ключ 1","data_fields":[{"id":"ID_ПОЛЯ","label":"Ключ","type":"ITEM_DATA","input_type":"INPUT","copyable":true,"hidden":true,"required":true,"value":"AAAA-1111"}]},'
                '{"name":"Ключ 2","data_fields":[{"id":"ID_ПОЛЯ","label":"Ключ","type":"ITEM_DATA","input_type":"INPUT","copyable":true,"hidden":true,"required":true,"value":"BBBB-2222"}]}]',
                "Когда у каждого товара свой логин/ключ — используйте data_fields внутри варианта. Значения хранятся зашифрованно."])
    ref.append(["Подстановки в названии", "Ключ #{n} из {total} · {date} · {n:03}", "{n} номер в запуске, {total} всего в запуске, {run} номер запуска, {date} ГГГГ-ММ-ДД, {time} ЧЧ:ММ."])
    for row in ref.iter_rows(min_row=5):
        for c in row:
            c.font = Font(name="Aptos", size=10, color="243B53")
            c.alignment = Alignment(vertical="top", wrap_text=True)
            if c.column == 2:
                c.number_format = "@"
        ref.row_dimensions[row[0].row].height = 70
    output = BytesIO()
    wb.save(output)
    return output.getvalue()


def _format_sheet_from(ws, first_row: int) -> None:
    from openpyxl.styles import Alignment, Font
    for row in ws.iter_rows(min_row=first_row):
        for c in row:
            c.font = Font(name="Aptos", size=10, color="243B53")
            c.alignment = Alignment(vertical="top", wrap_text=True)


def build_rules_log_workbook(tasks: list[dict]) -> bytes:
    """Журнал запусков по правилам: state каждого правила + история последних запусков."""
    openpyxl = _workbook_module()
    wb = openpyxl.Workbook()
    state = wb.active
    state.title = "Правила"
    state.append(["Метка", "Состояние", "Следующий запуск (UTC)", "Выполнено запусков", "Лимит запусков", "Остановка (UTC)",
                  "Интервал, мин", "Последняя ошибка"])
    log = wb.create_sheet("Журнал запусков")
    log.append(["Метка", "Запуск №", "Время (UTC)", "Создано", "Пропущено (уже было)", "Ошибок", "Итог"])
    for task in tasks:
        st = task.get("settings", {})
        state.append([st.get("rule_key", ""), st.get("state_label", ""), st.get("next_run_at") or "—",
                      st.get("runs_completed", 0), st.get("max_runs") or "∞", st.get("stop_at") or "—",
                      st.get("interval_minutes") or "разово", st.get("last_error", "")])
        for entry in st.get("history", []):
            log.append([st.get("rule_key", ""), entry.get("run"), entry.get("at"), entry.get("created", 0),
                        entry.get("skipped", 0), entry.get("failed", 0), entry.get("note", "")])
    for ws, widths in ((state, (22, 22, 26, 20, 16, 24, 14, 60)), (log, (22, 10, 26, 10, 22, 10, 80))):
        _style_header(ws)
        _format_sheet(ws)
        for idx, width in enumerate(widths):
            ws.column_dimensions[openpyxl.utils.get_column_letter(idx + 1)].width = width
        ws.freeze_panes = "A2"
    output = BytesIO()
    wb.save(output)
    return output.getvalue()
