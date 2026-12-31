"""Безопасный Excel-обмен: экспорт, сверка, создание и пересоздание карточек.

Excel-файлы не содержат секретов подключения. Создание новых карточек формирует черновики;
пересоздание выполняется отдельным сценарием с проверкой новой карточки до удаления старой.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from io import BytesIO
import json
import re
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZipFile

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000
HEADERS = ("ID", "Название", "Цена, ₽", "Статус", "Дата создания", "Дата активации", "Возраст, дней")

# Значения соответствуют ItemStatuses из PlayerokAPI.
ITEM_STATUSES: tuple[str, ...] = (
    "PENDING_APPROVAL", "PENDING_MODERATION", "APPROVED", "DECLINED",
    "BLOCKED", "EXPIRED", "SOLD", "DRAFT",
)
STATUS_LABELS = {
    "ALL": "Все статусы",
    "PENDING_APPROVAL": "Ожидает модерации",
    "PENDING_MODERATION": "Изменения на проверке",
    "APPROVED": "Активные",
    "DECLINED": "Отклонённые",
    "BLOCKED": "Заблокированные",
    "EXPIRED": "Истёкшие",
    "SOLD": "Проданные",
    "DRAFT": "Черновики",
}

IMPORT_HEADERS = (
    "ID категории Playerok", "ID способа получения Playerok", "Название товара",
    "Цена, ₽", "Описание", "Опции (JSON)", "Данные товара (JSON)",
)
RECREATE_HEADERS = ("ID старой карточки",) + IMPORT_HEADERS
# Friendly headers are used by Mini App templates with a hidden, signed-by-structure
# setup sheet. Legacy ID headers remain supported for command-line/manual imports.
FRIENDLY_IMPORT_HEADERS = (
    "Категория (выбрана в Mini App)", "Способ получения (выбран в Mini App)",
    "Название товара", "Цена, ₽", "Описание", "Опции (JSON)", "Данные товара (JSON)",
)
FRIENDLY_RECREATE_HEADERS = ("ID старой карточки",) + FRIENDLY_IMPORT_HEADERS
MAX_CREATE_ROWS = 50
MAX_RECREATE_ROWS = 10


class ExcelInputError(ValueError):
    """Понятная ошибка пользовательского Excel-файла."""


def _parse_item_reference(value: str) -> tuple[str, str | None]:
    """(id_или_префикс, slug). slug заполнен только для ссылок."""
    reference = str(value or "").strip()
    if not reference:
        raise ExcelInputError("Укажите ID товара или ссылку Playerok.")
    if len(reference) > 512 or any(ch.isspace() for ch in reference):
        raise ExcelInputError("Некорректный ID товара или ссылка Playerok.")

    is_url = ("://" in reference or "/" in reference
              or reference.casefold().startswith(("www.", "playerok.com")))
    if not is_url:
        if len(reference) > 128:
            raise ExcelInputError("ID товара слишком длинный.")
        return reference, None

    try:
        parsed = urlsplit(reference if "://" in reference else f"https://{reference.lstrip('/')}")
    except ValueError:
        raise ExcelInputError("Некорректная ссылка Playerok.") from None
    host = (parsed.hostname or "").casefold()
    if parsed.scheme not in {"http", "https"} or host not in {"playerok.com", "www.playerok.com"}:
        raise ExcelInputError("Принимается только ссылка на товар Playerok (playerok.com/products/...).")

    parts = [unquote(part) for part in (parsed.path or "").split("/") if part]
    try:
        product_index = next(i for i, part in enumerate(parts) if part.casefold() in {"products", "product"})
        slug = parts[product_index + 1]
    except (StopIteration, IndexError):
        raise ExcelInputError("Не удалось извлечь ID товара. Нужна ссылка вида playerok.com/products/...") from None

    match = re.match(r"^([0-9a-f]{12})(?:-|$)", slug, flags=re.IGNORECASE)
    if not match:
        raise ExcelInputError("В ссылке Playerok не найден корректный ID товара.")
    return match.group(1).lower(), slug


def extract_playerok_item_id(value: str) -> str:
    """Извлекает ID товара из ID или ссылки Playerok /products/<slug> (для ссылки — 12-символьный префикс)."""
    return _parse_item_reference(value)[0]


def extract_playerok_item_ref(value: str) -> str:
    """Для ссылки — полный slug (по нему Playerok находит товар), иначе ID как есть."""
    item_id, slug = _parse_item_reference(value)
    return slug or item_id


def _workbook_module():
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - environment-specific
        raise RuntimeError("Для Excel установите openpyxl.") from exc
    return openpyxl


def _style_header(ws, row: int = 1) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill

    for cell in ws[row]:
        cell.fill = PatternFill("solid", fgColor="243B53")
        cell.font = Font(name="Aptos", size=10, bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[row].height = 32


def _write_literal(cell, value: str) -> None:
    """Записывает пользовательский текст именно как текст (защита от формул в Excel)."""
    cell.value = "" if value is None else str(value)
    cell.data_type = "s"
    cell.number_format = "@"


def _format_sheet(ws) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill

    ws.sheet_view.showGridLines = False
    ws.freeze_panes = "A2"
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.font = Font(name="Aptos", size=10, color="243B53")
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if cell.row % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="F3F6F9")


def build_items_workbook(items: list[dict], status: str = "ALL", duplicate_groups: dict | None = None,
                         now: datetime | None = None, *, integrity_key: str | bytes | None = None,
                         user_id: int | None = None, connection_id: int | None = None,
                         duplicate_details_checked: int = 0, duplicate_details_truncated: bool = False) -> bytes:
    """Создаёт оформленный экспорт; выбранный фильтр сохраняется в книге для корректной сверки."""
    openpyxl = _workbook_module()
    status = str(status or "ALL").upper()
    if status not in {"ALL", *ITEM_STATUSES}:
        raise ValueError("Недопустимый статус экспорта.")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Товары"
    ws.sheet_properties.tabColor = "2F855A"
    ws.append(list(HEADERS))
    now = now or datetime.now(timezone.utc)
    for item in items:
        row = ws.max_row + 1
        _write_literal(ws.cell(row, 1), item.get("id", ""))
        _write_literal(ws.cell(row, 2), item.get("name", ""))
        price = item.get("price")
        try:
            ws.cell(row, 3, float(Decimal(str(price)))) if price is not None else ws.cell(row, 3, None)
        except (InvalidOperation, ValueError, TypeError):
            ws.cell(row, 3, None)
        ws.cell(row, 3).number_format = '#,##0.00;[Red]-#,##0.00;–'
        _write_literal(ws.cell(row, 4), item.get("status", ""))
        created_at = str(item.get("created_at") or "")
        approval = str(item.get("approval_date") or "")
        _write_literal(ws.cell(row, 5), created_at)
        _write_literal(ws.cell(row, 6), approval)
        age = None
        if approval:
            try:
                approved_at = datetime.fromisoformat(approval.replace("Z", "+00:00"))
                if approved_at.tzinfo is None:
                    approved_at = approved_at.replace(tzinfo=timezone.utc)
                age = max(0, (now.astimezone(timezone.utc) - approved_at.astimezone(timezone.utc)).days)
            except (TypeError, ValueError, OverflowError):
                age = None
        ws.cell(row, 7, age)
        ws.cell(row, 7).number_format = '0'
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:G{max(2, ws.max_row)}"
    for col, width in {"A": 34, "B": 52, "C": 16, "D": 26, "E": 28, "F": 28, "G": 18}.items():
        ws.column_dimensions[col].width = width
    _style_header(ws)
    _format_sheet(ws)
    status_colors = {
        "APPROVED": ("E6FFFA", "276749"), "SOLD": ("EBF8FF", "2B6CB0"),
        "EXPIRED": ("FFF5F5", "C53030"), "BLOCKED": ("FED7D7", "9B2C2C"),
        "DECLINED": ("FEEBC8", "975A16"), "DRAFT": ("FAF5FF", "6B46C1"),
        "PENDING_APPROVAL": ("FFFAF0", "975A16"),
        "PENDING_MODERATION": ("FFFFF0", "975A16"),
    }
    from openpyxl.styles import Font, PatternFill
    for row_no in range(2, ws.max_row + 1):
        cell = ws.cell(row_no, 4)
        style = status_colors.get(str(cell.value or "").upper())
        if style:
            cell.fill = PatternFill("solid", fgColor=style[0])
            cell.font = Font(name="Aptos", size=10, bold=True, color=style[1])
    if ws.max_row > 1:
        from openpyxl.worksheet.table import Table, TableStyleInfo
        table = Table(displayName="PlayerokItems", ref=f"A1:G{ws.max_row}")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True,
                                               showColumnStripes=False)
        ws.add_table(table)

    info = wb.create_sheet("Сведения")
    info.append(["Параметр", "Значение"])
    info.append(["Источник", "Подключённый аккаунт Playerok"])
    info.append(["Фильтр статуса", status])
    info.append(["Название фильтра", STATUS_LABELS[status]])
    info.append(["Количество товаров", len(items)])
    info.append(["Для сверки", "Загрузите этот файл в бота и выберите «Сверка с Playerok»."])
    info.append(["Возраст", "Возраст рассчитан от даты активации/одобрения Playerok; если дата не предоставлена, поле пустое."])
    info.append(["Безопасность", "Экспорт и сверка не изменяют товары на Playerok."])
    info.append(["Поиск дублей", "Сравниваются только название и цена по всей выборке; описания, логины и секретные поля не читаются."])
    info.column_dimensions["A"].width = 28
    info.column_dimensions["B"].width = 88
    _style_header(info)
    _format_sheet(info)

    guide = wb.create_sheet("Инструкция")
    guide.append(["Как работать с экспортом"])
    guide.append(["1. Лист «Товары» содержит только товары выбранного статуса."])
    guide.append(["2. Фильтруйте строки по столбцам — фильтры уже включены."])
    guide.append(["3. Столбец «Возраст, дней» помогает находить старые карточки для пересоздания."])
    guide.append(["4. Не меняйте ID, если планируете сверку. Сверка сопоставляет товары по ID."])
    guide.append(["5. Загружайте исходный файл через меню Excel → «Сверка с Playerok»."])
    guide.append(["6. Сверка сравнит только выбранный при экспорте статус и ничего не изменит на площадке."])
    guide.append(["7. Не вставляйте в файл cookies, токены или пароль от аккаунта Playerok."])
    guide.append(["8. На листе «Дубли» собраны карточки с одинаковыми нормализованными названием и ценой. Это повод проверить вручную, а не доказательство дубля."])
    guide.append(["9. Для скорости и приватности бот не запрашивает описания товаров и не анализирует логины."])
    guide.column_dimensions["A"].width = 110
    _style_header(guide)
    _format_sheet(guide)

    if integrity_key is not None:
        # Подпись связывает ID/статус строк с конкретным пользователем и его подключением.
        import hashlib
        import hmac
        import json as _json
        if user_id is None or connection_id is None:
            raise ValueError("Для подписанного Excel-экспорта нужны user_id и connection_id.")
        immutable = sorted((str(item.get("id") or ""), str(item.get("status") or "").upper()) for item in items)
        signed_payload = _json.dumps({"user_id": int(user_id), "connection_id": int(connection_id),
                                      "items": immutable}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        key = integrity_key.encode("utf-8") if isinstance(integrity_key, str) else bytes(integrity_key)
        signature = hmac.new(key, signed_payload.encode("utf-8"), hashlib.sha256).hexdigest()
        meta = wb.create_sheet("_integrity")
        meta.sheet_state = "veryHidden"
        meta.append(["user_id", int(user_id)])
        meta.append(["connection_id", int(connection_id)])
        meta.append(["signature", signature])
        meta.append(["id", "status"])
        for item_id, item_status in immutable:
            meta.append([item_id, item_status])

    duplicates = wb.create_sheet("Дубли")
    duplicates.append(["Группа", "Признак", "ID карточки", "Название", "Цена", "Статус"])
    _style_header(duplicates)
    duplicate_groups = duplicate_groups or {}
    # Excel export intentionally does not inspect descriptions/logins; only public card fields.
    for group in duplicate_groups.get("by_name_price", []):
        for item in group.get("items", []):
            duplicates.append(["Название + цена", group.get("name") or "", str(item.get("id") or ""),
                               str(item.get("name") or ""), group.get("price"), item.get("status", "")])
    if duplicates.max_row == 1:
        duplicates.append(["—", "Дубли не обнаружены в проверенной выборке", "", "", None, ""])
    duplicates.freeze_panes = "A2"
    duplicates.auto_filter.ref = f"A1:F{duplicates.max_row}"
    for col, width in {"A": 24, "B": 34, "C": 34, "D": 48, "E": 16, "F": 24}.items():
        duplicates.column_dimensions[col].width = width
    _format_sheet(duplicates)

    output = BytesIO()
    wb.save(output)
    return output.getvalue()


def _safe_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return str(int(value))
    return str(value).strip()


def _validate_xlsx(payload: bytes | bytearray) -> None:
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        raise ExcelInputError("Файл пустой.")
    if len(payload) > MAX_UPLOAD_BYTES:
        raise ExcelInputError("Файл слишком большой. Максимум 5 МБ.")
    try:
        with ZipFile(BytesIO(payload)) as archive:
            entries = archive.infolist()
            names = [info.filename for info in entries]
            if "xl/workbook.xml" not in names or any(n.lower().endswith("vbaproject.bin") for n in names):
                raise ExcelInputError("Нужен обычный файл .xlsx без макросов.")
            # Ограничения применяются до передачи архива openpyxl. Это защищает от
            # архивов с тысячами пустых записей и чрезмерно раздутыми XML-частями.
            if len(entries) > 256 or len(set(names)) != len(names):
                raise ExcelInputError("Excel-файл имеет некорректную структуру.")
            total_uncompressed = 0
            for info in entries:
                total_uncompressed += info.file_size
                if info.file_size > 20 * 1024 * 1024:
                    raise ExcelInputError("Одна из частей Excel-файла слишком большая.")
                if info.file_size > 1024 * 1024 and info.compress_size == 0:
                    raise ExcelInputError("Excel-файл имеет подозрительную степень сжатия.")
                if (info.file_size > 1024 * 1024 and info.compress_size
                        and info.file_size / info.compress_size > 1000):
                    raise ExcelInputError("Excel-файл имеет подозрительную степень сжатия.")
            if total_uncompressed > 25 * 1024 * 1024:
                raise ExcelInputError("Содержимое файла слишком большое.")
            if archive.testzip() is not None:
                raise ExcelInputError("Файл повреждён. Скачайте или сохраните Excel заново.")
            # Заявленный размер листа проверяем по XML до передачи архива openpyxl:
            # read_only-режим игнорирует <dimension>, поэтому защита внутри листа
            # не срабатывает на специально раздутом диапазоне.
            _validate_declared_dimensions(archive, names)
    except BadZipFile as exc:
        raise ExcelInputError("Файл повреждён или не является .xlsx.") from exc


_DIMENSION_RE = re.compile(rb"<dimension[^>]*\bref=\"([^\"]{1,64})\"")
_CELL_REF_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d{1,9})$")


def _column_index(letters: str) -> int:
    index = 0
    for char in letters.upper():
        index = index * 26 + (ord(char) - ord("A") + 1)
    return index


def _validate_declared_dimensions(archive: ZipFile, names: list[str]) -> None:
    """Отклоняет листы, объявленный диапазон которых больше допустимого."""
    for name in names:
        if not (name.startswith("xl/worksheets/") and name.endswith(".xml")):
            continue
        match = _DIMENSION_RE.search(archive.read(name))
        if match is None:
            continue                                  # размер определится по фактическим ячейкам
        bounds = match.group(1).decode("ascii", "ignore").split(":")
        if len(bounds) > 2:
            raise ExcelInputError("Excel-файл имеет некорректную структуру.")
        rows = columns = 1
        for part in bounds:
            cell = _CELL_REF_RE.match(part)
            if cell is None:
                raise ExcelInputError("Excel-файл имеет некорректную структуру.")
            rows = max(rows, int(cell.group(2)))
            columns = max(columns, _column_index(cell.group(1)))
        if rows > MAX_ROWS + 1 or columns > 32:
            raise ExcelInputError(
                f"Лист Excel слишком большой: допустимо до {MAX_ROWS} строк и 32 столбцов."
            )


def _validate_worksheet_size(ws, *, max_rows: int, max_columns: int = 32) -> None:
    """Отклоняет листы с раздутым dimension до потенциально дорогого iter_rows()."""
    rows = getattr(ws, "max_row", None) or 1
    columns = getattr(ws, "max_column", None) or 1
    if rows > max_rows or columns > max_columns:
        raise ExcelInputError(
            f"Лист «{ws.title}» слишком большой: допустимо до {max_rows} строк и {max_columns} столбцов."
        )


def read_items_export_status(payload: bytes) -> str:
    """Возвращает статус, которым был отфильтрован экспорт; старые файлы считаются ALL."""
    _validate_xlsx(payload)
    openpyxl = _workbook_module()
    try:
        wb = openpyxl.load_workbook(BytesIO(payload), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ExcelInputError("Не удалось прочитать Excel-файл.") from exc
    try:
        if "Сведения" not in wb.sheetnames:
            return "ALL"
        ws = wb["Сведения"]
        _validate_worksheet_size(ws, max_rows=200, max_columns=8)
        for row in ws.iter_rows(min_row=2, values_only=True):
            if row and _safe_cell(row[0]).casefold() == "фильтр статуса":
                status = _safe_cell(row[1]).upper() if len(row) > 1 else ""
                if status not in {"ALL", *ITEM_STATUSES}:
                    raise ExcelInputError("В сведениях файла указан неизвестный статус. Скачайте экспорт заново.")
                return status
        return "ALL"
    finally:
        wb.close()


def parse_items_workbook(payload: bytes) -> list[dict]:
    """Читает лист Товары из экспорта и проверяет ID, цены, формулы и размер."""
    _validate_xlsx(payload)
    openpyxl = _workbook_module()
    try:
        formulas = openpyxl.load_workbook(BytesIO(payload), read_only=True, data_only=False)
        values = openpyxl.load_workbook(BytesIO(payload), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ExcelInputError("Не удалось прочитать Excel-файл.") from exc
    try:
        if "Товары" not in values.sheetnames:
            raise ExcelInputError("Не найден лист «Товары». Используйте файл экспорта бота.")
        formula_ws = formulas["Товары"]
        _validate_worksheet_size(formula_ws, max_rows=MAX_ROWS + 1)
        _validate_worksheet_size(values["Товары"], max_rows=MAX_ROWS + 1)
        for row in formula_ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    raise ExcelInputError("Формулы запрещены. Вставляйте готовые значения.")
        ws = values["Товары"]
        rows = ws.iter_rows(values_only=True)
        header = next(rows, None)
        if not header:
            raise ExcelInputError("Лист «Товары» пустой.")
        indexes = {_safe_cell(v).casefold(): i for i, v in enumerate(header)}
        required = ("id", "название", "цена, ₽", "статус")
        aliases = {"цена, ₽": "цена"}
        for alias, target in aliases.items():
            if alias not in indexes and target in indexes:
                indexes[alias] = indexes[target]
        if any(key not in indexes for key in required):
            raise ExcelInputError("Нужны столбцы: ID, Название, Цена, Статус.")
        result, seen = [], set()
        data_rows = 0
        for row_no, row in enumerate(rows, start=2):
            if not row or not any(v is not None and str(v).strip() for v in row):
                continue
            data_rows += 1
            if data_rows > MAX_ROWS:
                raise ExcelInputError(f"В файле больше {MAX_ROWS} строк с товарами.")
            item_id = _safe_cell(row[indexes["id"]] if indexes["id"] < len(row) else "")
            if not item_id:
                raise ExcelInputError(f"В строке {row_no} отсутствует ID товара.")
            if len(item_id) > 128:
                raise ExcelInputError(f"Слишком длинный ID в строке {row_no}.")
            if item_id in seen:
                raise ExcelInputError(f"ID {item_id} повторяется в файле.")
            seen.add(item_id)
            name = _safe_cell(row[indexes["название"]] if indexes["название"] < len(row) else "")
            status = _safe_cell(row[indexes["статус"]] if indexes["статус"] < len(row) else "").upper()
            raw_price = row[indexes["цена, ₽"]] if indexes["цена, ₽"] < len(row) else None
            price = None
            if raw_price is not None and str(raw_price).strip() != "":
                try:
                    p = Decimal(str(raw_price).replace(" ", "").replace(",", "."))
                    if not p.is_finite() or p < 0 or p > Decimal("1000000000000"):
                        raise InvalidOperation
                    price = float(p)
                except (InvalidOperation, ValueError):
                    raise ExcelInputError(f"Некорректная цена в строке {row_no}.")
            entry = {"id": item_id, "name": name, "price": price, "status": status}
            if "логин" in indexes:
                login = _safe_cell(row[indexes["логин"]] if indexes["логин"] < len(row) else "")
                if login:
                    entry["login"] = login[:64]
            result.append(entry)
        if not result:
            raise ExcelInputError("В файле нет строк с товарами.")
        return result
    finally:
        formulas.close()
        values.close()


def reconcile_items(source: list[dict], live: list[dict]) -> dict:
    source_by_id = {str(x["id"]): x for x in source}
    live_by_id = {str(x["id"]): x for x in live}
    matched = changed = 0
    changes = []
    for item_id, old in source_by_id.items():
        current = live_by_id.get(item_id)
        if current is None:
            changes.append({"id": item_id, "kind": "missing_live", "name": old.get("name", "")})
            continue
        matched += 1
        fields = []
        if old.get("name") and str(old["name"]) != str(current.get("name") or ""):
            fields.append("название")
        if old.get("price") is not None and current.get("price") is not None:
            if abs(float(old["price"]) - float(current["price"])) > 0.000001:
                fields.append("цена")
        if old.get("status") and str(old["status"]).upper() != str(current.get("status") or "").upper():
            fields.append("статус")
        if fields:
            changed += 1
            changes.append({"id": item_id, "kind": "changed", "name": current.get("name") or old.get("name", ""),
                            "fields": fields})
    extra = [{"id": item_id, "kind": "new_live", "name": item.get("name", "")}
             for item_id, item in live_by_id.items() if item_id not in source_by_id]
    changes.extend(extra)
    return {"source_count": len(source), "live_count": len(live), "matched": matched,
            "changed": changed, "missing_live": sum(x["kind"] == "missing_live" for x in changes),
            "new_live": len(extra), "changes": changes}


def _build_instruction_sheet(wb, *, recreate: bool, user_friendly: bool = False) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill

    ws = wb.create_sheet("Инструкция")
    title = "Шаблон пересоздания карточек" if recreate else "Шаблон импорта новых карточек"
    ws.append([title])
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=4)
    ws["A1"].font = Font(name="Aptos Display", size=16, bold=True, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor="243B53")
    ws["A1"].alignment = Alignment(vertical="center")
    ws.row_dimensions[1].height = 34
    ws.append(["Перед заполнением", "Что это значит", "Обязательно", "Где взять / пример"])
    _style_header(ws, 2)
    lines = []
    if recreate:
        lines.append(("ID старой карточки", "ID товара, который нужно заменить. После успешной проверки новая карточка заменит старую.", "Да", "Скопируйте ID старой карточки из Playerok."))
    if user_friendly:
        lines.extend([
            ("Категория", "Название категории, которую вы уже выбрали в Mini App. Это подпись для вас; технический ID хранится внутри шаблона.", "Автоматически", "До скачивания выберите игру и категорию по названию в Mini App."),
            ("Способ получения", "Человеческое название способа получения для выбранной категории. Технический ID уже записан внутри файла.", "Автоматически", "Выберите способ получения в Mini App. Не нужно искать ID на Playerok."),
        ])
    else:
        lines.extend([
            ("ID категории Playerok", "Внутренний ID категории, в которой создаётся карточка.", "Да", "Используйте шаблон Mini App либо /excel_import_from со ссылкой на похожий товар."),
            ("ID способа получения Playerok", "Внутренний ID способа получения; он должен относиться к выбранной категории.", "Да", "Используйте шаблон Mini App либо /excel_import_from со ссылкой на похожий товар."),
        ])
    lines.extend([
        ("Название товара", "Заголовок карточки, который увидит покупатель. До 140 символов.", "Да", "Например: Аккаунт с прогрессом"),
        ("Цена, ₽", "Целое положительное число в рублях. Не указывайте комиссию отдельно.", "Да", "Например: 350"),
        ("Описание", "Описание товара. Можно оставить пустым.", "Нет", "Текст без HTML-разметки"),
        ("Опции (JSON)", "Выбранные характеристики категории. Это массив объектов с полями ID, group, label, type, field и value.", "Если нужны категорией", "Если категория не требует опций — оставьте [] . Пример заполнения — лист «Примеры JSON»."),
        ("Данные товара (JSON)", "Данные продавца ITEM_DATA. Поля OBTAINING_DATA заполняет покупатель; их сюда не добавлять.", "Если требует категория", "Если категория не требует данных продавца — оставьте [] . Пример — лист «Примеры JSON»."),
    ])
    for row in lines:
        ws.append(list(row))
    for col, width in {"A": 34, "B": 78, "C": 18, "D": 66}.items():
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A3"
    ws.sheet_view.showGridLines = False
    for row in ws.iter_rows(min_row=3):
        for cell in row:
            cell.font = Font(name="Aptos", size=10, color="243B53")
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if cell.row % 2:
                cell.fill = PatternFill("solid", fgColor="F3F6F9")
        ws.row_dimensions[row[0].row].height = 42
    start = ws.max_row + 2
    row_limit = MAX_RECREATE_ROWS if recreate else MAX_CREATE_ROWS
    action_name = "пересозданий" if recreate else "новых черновиков"
    warnings = [
        f"За одну загрузку допускается до {row_limit} строк ({action_name}). Один товар — одна строка на листе «Импорт».",
        "Порядок работы: заполните лист «Импорт» и загрузите .xlsx обратно в Mini App. После проверки предпросмотр и кнопка подтверждения действуют 15 минут; если срок истёк, загрузите файл повторно.",
        ("В шаблоне Mini App категория и способ получения уже записаны в служебный скрытый лист. Выбирайте их по названиям до скачивания; видимые подписи не нужно редактировать." if user_friendly else
         "В шаблоне из команды бота технические ID нужно заполнить вручную либо получить шаблон командой /excel_import_from ССЫЛКА_ИЛИ_ID своей похожей карточки."),
        "Если используете шаблон из Mini App, не копируйте лист «Пример строки» в «Импорт»: пример не содержит действительных ID.",
        "Два JSON-столбца: «Опции» — выбранные характеристики, «Данные товара» — данные, которые продавец обязан заполнить. Если категория не требует их, оставьте [] — это пустой JSON-массив.",
        "Пустая строка в шаблоне не создаёт товар. Пример строки и JSON вынесены на отдельные справочные листы и не попадут в импорт.",
        "Импорт новых товаров: сначала предпросмотр, затем отдельное подтверждение. Новые карточки останутся в черновиках — бот их не публикует.",
        "Пересоздание: новая карточка создаётся и проверяется до удаления старой. Если проверка не пройдёт, старая карточка останется.",
        "При неопределённом ответе Playerok бот остановит пакет. Не загружайте файл повторно, пока не проверите результат на площадке.",
        "Не помещайте сюда cookies, JWT, токены и пароль от аккаунта Playerok. Данные товара для покупателя указывайте только в полях карточки.",
    ]
    ws.cell(start, 1, "Важно")
    ws.cell(start, 1).font = Font(bold=True, color="C53030")
    for offset, line in enumerate(warnings, start=1):
        ws.cell(start + offset, 1, f"• {line}")
        ws.merge_cells(start_row=start + offset, start_column=1, end_row=start + offset, end_column=4)
        ws.cell(start + offset, 1).alignment = Alignment(wrap_text=True, vertical="top")
        ws.row_dimensions[start + offset].height = 32


def _build_import_example_sheet(wb, *, recreate: bool, user_friendly: bool = False) -> None:
    """Справочный пример целой строки; этот лист никогда не участвует в импорте."""
    from openpyxl.styles import Alignment, Font, PatternFill

    ws = wb.create_sheet("Пример строки")
    headers = ((FRIENDLY_RECREATE_HEADERS if recreate else FRIENDLY_IMPORT_HEADERS)
               if user_friendly else (RECREATE_HEADERS if recreate else IMPORT_HEADERS))
    ws.append(list(headers))
    values = (["OLD_ITEM_ID", "Категория из Mini App", "Способ из Mini App", "Пример названия", 350,
               "Пример описания", "[]", "[]"] if recreate and user_friendly else
              ["OLD_ITEM_ID", "ID_КАТЕГОРИИ", "ID_СПОСОБА", "Пример названия", 350,
               "Пример описания", "[]", "[]"] if recreate else
              ["Категория из Mini App", "Способ из Mini App", "Пример названия", 350,
               "Пример описания", "[]", "[]"] if user_friendly else
              ["ID_КАТЕГОРИИ", "ID_СПОСОБА", "Пример названия", 350,
               "Пример описания", "[]", "[]"])
    ws.append(values)
    _style_header(ws)
    ws.freeze_panes = "A2"
    ws.sheet_view.showGridLines = False
    widths = (28, 24, 30, 40, 15, 56, 48, 48) if recreate else (24, 30, 40, 15, 56, 48, 48)
    price_col = 5 if recreate else 4
    from openpyxl.utils import get_column_letter
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
        cell = ws.cell(2, idx)
        cell.alignment = Alignment(vertical="top", wrap_text=True)
        if idx == price_col:
            cell.number_format = "#,##0"
        else:
            cell.number_format = "@"
    ws.row_dimensions[2].height = 36
    for cell in ws[2]:
        cell.fill = PatternFill("solid", fgColor="FFF9DB")
        cell.font = Font(name="Aptos", size=10, color="975A16")
    note_row = 4
    ws.cell(note_row, 1, ("Внимание: подписи категории и способа получения — пример. Реальные ID находятся в скрытых данных шаблона Mini App; OLD_ITEM_ID — заглушка." if user_friendly else
                         "Внимание: ID_КАТЕГОРИИ, ID_СПОСОБА и OLD_ITEM_ID — заглушки, не реальные ID."))
    ws.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=len(headers))
    ws.cell(note_row + 1, 1, ("Это справочный пример. Заполняйте только лист «Импорт»; не переносите строки с этого листа." if user_friendly else
                              "Скопируйте структуру на лист «Импорт», замените заглушки действительными ID и заполните данные своего товара."))
    ws.merge_cells(start_row=note_row + 1, start_column=1, end_row=note_row + 1, end_column=len(headers))
    ws.cell(note_row + 2, 1, "Бот обрабатывает только лист «Импорт». Листы «Пример строки» и «Примеры JSON» — справочные.")
    ws.merge_cells(start_row=note_row + 2, start_column=1, end_row=note_row + 2, end_column=len(headers))
    for row_no in range(note_row, note_row + 3):
        ws.cell(row_no, 1).alignment = Alignment(wrap_text=True, vertical="top")
        ws.cell(row_no, 1).font = Font(name="Aptos", size=10, bold=(row_no == note_row),
                                       color="C53030" if row_no == note_row else "243B53")
        ws.row_dimensions[row_no].height = 28


def _build_json_examples(wb) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill

    ws = wb.create_sheet("Примеры JSON")
    ws.append(["Поле", "Пример значения", "Пояснение"])
    _style_header(ws)
    option = [{"id": "ID_ОПЦИИ", "group": "ID_ГРУППЫ", "label": "Сервер", "type": "SELECTOR",
               "field": "server", "value": "Europe", "value_range_limit": None}]
    data_field = [{"id": "ID_ПОЛЯ", "label": "Логин", "type": "ITEM_DATA", "input_type": "INPUT",
                   "copyable": True, "hidden": False, "required": True, "value": "example-login"}]
    rows = [
        ("Опции (JSON)", json.dumps(option, ensure_ascii=False), "Массив объектов. type: SELECTOR или SWITCH. IDs и значения должны соответствовать настройкам категории."),
        ("Данные товара (JSON)", json.dumps(data_field, ensure_ascii=False), "Передаются только поля type=ITEM_DATA и input_type=INPUT. Значения должны соответствовать типу поля."),
        ("Нет опций/полей", "[]", "Используйте пустой массив, только если выбранная категория действительно не требует этих данных."),
    ]
    for row in rows:
        ws.append(list(row))
    for col, width in {"A": 28, "B": 110, "C": 82}.items():
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    ws.sheet_view.showGridLines = False
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.font = Font(name="Aptos", size=10, color="243B53")
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if cell.column == 2:
                cell.number_format = "@"
                cell.data_type = "s"
        ws.row_dimensions[row[0].row].height = 70


def build_import_template_workbook(*, recreate: bool = False, prefill: dict | None = None) -> bytes:
    """Создаёт рабочий XLSX. Шаблоны Mini App показывают названия, а ID держат в скрытом листе."""
    openpyxl = _workbook_module()
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    prefill = prefill or {}
    # Only Mini App templates have display labels. Command-based legacy
    # templates may have IDs but no verified names, so keep those IDs visible.
    user_friendly = bool(prefill.get("category_id") and prefill.get("obtaining_id")
                         and prefill.get("category_name") and prefill.get("obtaining_name"))
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Импорт"
    ws.sheet_properties.tabColor = "3182CE"
    headers = ((FRIENDLY_RECREATE_HEADERS if recreate else FRIENDLY_IMPORT_HEADERS)
               if user_friendly else (RECREATE_HEADERS if recreate else IMPORT_HEADERS))
    ws.append(list(headers))

    options_json = json.dumps(prefill.get("options", []), ensure_ascii=False)
    data_fields_json = json.dumps(prefill.get("data_fields", []), ensure_ascii=False)
    if user_friendly:
        display_category = str(prefill.get("category_name") or "Выбрана в Mini App")[:120]
        display_obtaining = str(prefill.get("obtaining_name") or "Выбран в Mini App")[:120]
        first = ([None, display_category, display_obtaining, None, None, None, options_json, data_fields_json]
                 if recreate else [display_category, display_obtaining, None, None, None, options_json, data_fields_json])
        # Hidden metadata is shared by all rows; sellers never need to discover Playerok IDs.
        setup = wb.create_sheet("_PA_SETUP")
        setup.append(["key", "value"])
        setup_rows = [
            ("version", "1"), ("game_name", str(prefill.get("game_name") or "")[:120]),
            ("category_id", str(prefill.get("category_id") or "")[:128]),
            ("category_name", display_category),
            ("obtaining_id", str(prefill.get("obtaining_id") or "")[:128]),
            ("obtaining_name", display_obtaining), ("options_json", options_json),
            ("data_fields_json", data_fields_json),
        ]
        for key, value in setup_rows:
            setup.append([key, value])
        setup.sheet_state = "veryHidden"
    elif recreate:
        first = [None, prefill.get("category_id"), prefill.get("obtaining_id"), None, None, None,
                 options_json, data_fields_json]
    else:
        first = [prefill.get("category_id"), prefill.get("obtaining_id"), None, None, None,
                 options_json, data_fields_json]
    ws.append(first if prefill else [None] * len(headers))
    ws.freeze_panes = "A2"
    row_limit = MAX_RECREATE_ROWS if recreate else MAX_CREATE_ROWS
    ws.auto_filter.ref = f"A1:{openpyxl.utils.get_column_letter(len(headers))}{row_limit + 1}"
    ws.sheet_view.showGridLines = False
    if recreate:
        widths = (28, 36, 34, 40, 15, 56, 48, 48)
        comments = [
            "ID старой карточки, которую нужно заменить. Для этого ID будет проверено владение.",
            "Категория уже выбрана по названию в Mini App. Не вводите сюда ID.",
            "Способ получения уже выбран по названию. Не вводите сюда ID.",
            "Название новой карточки (до 140 символов).", "Целая цена в рублях, больше нуля.",
            "Описание карточки; допускается пустое значение.",
            "JSON-массив характеристик категории. Если не требуется, оставьте [].",
            "JSON-массив данных, которые продавец должен заполнить. Если не требуется, оставьте [].",
        ]
    else:
        widths = (36, 34, 40, 15, 56, 48, 48)
        comments = [
            "Категория уже выбрана по названию в Mini App. Не вводите сюда ID.",
            "Способ получения уже выбран по названию. Не вводите сюда ID.",
            "Название новой карточки (до 140 символов).", "Целая цена в рублях, больше нуля.",
            "Описание карточки; допускается пустое значение.",
            "JSON-массив характеристик категории. Если не требуется, оставьте [].",
            "JSON-массив данных, которые продавец должен заполнить. Если не требуется, оставьте [].",
        ]
    for idx, (width, comment) in enumerate(zip(widths, comments), start=1):
        col = openpyxl.utils.get_column_letter(idx)
        ws.column_dimensions[col].width = width
        ws.cell(1, idx).comment = Comment(comment, "Playerok Assistant")
        ws.cell(2, idx).alignment = Alignment(vertical="top", wrap_text=True)
        for row_no in range(2, row_limit + 2):
            cell = ws.cell(row_no, idx)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.number_format = "#,##0" if idx == (5 if recreate else 4) else "@"
    _style_header(ws)
    ws.row_dimensions[2].height = 54
    for row_no in range(2, row_limit + 2):
        ws.row_dimensions[row_no].height = 28
        if row_no % 2 == 0:
            for idx in range(1, len(headers) + 1):
                ws.cell(row_no, idx).fill = PatternFill("solid", fgColor="FFF9DB")
    price_col = 5 if recreate else 4
    price_letter = openpyxl.utils.get_column_letter(price_col)
    dv = DataValidation(type="whole", operator="greaterThan", formula1="0", allow_blank=True)
    dv.error = "Цена должна быть целым числом больше нуля."
    dv.errorTitle = "Некорректная цена"
    dv.prompt = "Введите цену в рублях, например 350."
    dv.promptTitle = "Цена товара"
    ws.add_data_validation(dv)
    dv.add(f"{price_letter}2:{price_letter}{row_limit + 1}")

    _build_instruction_sheet(wb, recreate=recreate, user_friendly=user_friendly)
    _build_import_example_sheet(wb, recreate=recreate, user_friendly=user_friendly)
    _build_json_examples(wb)
    output = BytesIO()
    wb.save(output)
    return output.getvalue()


def _parse_json_objects(raw, *, row_no: int, field_name: str, kind: str) -> list[dict]:
    if raw in (None, ""):
        return []
    text = str(raw).strip()
    if len(text) > 32_000:
        raise ExcelInputError(f"Строка {row_no}: {field_name} слишком большой (максимум 32 КБ).")
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        raise ExcelInputError(f"Строка {row_no}: {field_name} должен быть корректным JSON.")
    max_items = 100 if kind == "options" else 48
    if not isinstance(parsed, list) or len(parsed) > max_items or any(not isinstance(x, dict) for x in parsed):
        raise ExcelInputError(
            f"Строка {row_no}: {field_name} должен быть массивом объектов (до {max_items})."
        )
    for index, row in enumerate(parsed, start=1):
        if kind == "options":
            required = ("id", "group", "label", "type", "field", "value")
            missing = [key for key in required if key not in row or row[key] is None or str(row[key]).strip() == ""]
            if missing:
                raise ExcelInputError(f"Строка {row_no}: опция №{index} — заполните {', '.join(missing)}.")
            if str(row["type"]).upper() not in {"SELECTOR", "SWITCH"}:
                raise ExcelInputError(f"Строка {row_no}: у опции №{index} type должен быть SELECTOR или SWITCH.")
        else:
            required = ("id", "label", "type", "input_type", "copyable", "hidden", "required", "value")
            missing = [key for key in required if key not in row]
            if missing:
                raise ExcelInputError(f"Строка {row_no}: поле данных №{index} — отсутствуют {', '.join(missing)}.")
            if str(row["type"]).upper() != "ITEM_DATA":
                raise ExcelInputError(f"Строка {row_no}: поле данных №{index} должно иметь type=ITEM_DATA. OBTAINING_DATA заполняет покупатель.")
            if str(row["input_type"]).upper() not in {"INPUT", "TEXTAREA"}:
                raise ExcelInputError(f"Строка {row_no}: поле данных №{index} должно иметь input_type=INPUT или TEXTAREA.")
            for key in ("copyable", "hidden", "required"):
                if not isinstance(row[key], bool):
                    raise ExcelInputError(f"Строка {row_no}: {key} в поле данных №{index} должен быть true или false.")
            if row["required"] and (not isinstance(row["value"], str) or not row["value"].strip()):
                label = str(row.get("label") or f"№{index}")[:160]
                raise ExcelInputError(f"Строка {row_no}: заполните обязательное поле «{label}» в данных товара.")
        for key, value in row.items():
            if isinstance(value, str) and len(value) > 10_000:
                raise ExcelInputError(f"Строка {row_no}: слишком длинное значение {key} в {field_name}.")
    return parsed


def _load_creation_sheet(payload: bytes, *, recreate: bool):
    _validate_xlsx(payload)
    openpyxl = _workbook_module()
    try:
        formulas = openpyxl.load_workbook(BytesIO(payload), read_only=True, data_only=False)
        values = openpyxl.load_workbook(BytesIO(payload), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ExcelInputError("Не удалось прочитать Excel-файл.") from exc
    try:
        if "Импорт" not in values.sheetnames:
            command = "/recreate_items" if recreate else "/excel_import"
            raise ExcelInputError(f"Не найден лист «Импорт». Сначала скачайте шаблон кнопкой в меню или командой {command}.")
        form_ws = formulas["Импорт"]
        max_import_rows = (MAX_RECREATE_ROWS if recreate else MAX_CREATE_ROWS) + 100
        _validate_worksheet_size(form_ws, max_rows=max_import_rows)
        _validate_worksheet_size(values["Импорт"], max_rows=max_import_rows)
        for row in form_ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    raise ExcelInputError("Формулы запрещены. Вставляйте готовые значения.")
        ws = values["Импорт"]
        rows = ws.iter_rows(values_only=True)
        header = next(rows, None)
        if not header:
            raise ExcelInputError("Лист «Импорт» пустой.")
        indexes = {_safe_cell(v).casefold(): i for i, v in enumerate(header) if _safe_cell(v)}
        setup: dict[str, str] = {}
        if "_PA_SETUP" in values.sheetnames:
            setup_ws = values["_PA_SETUP"]
            _validate_worksheet_size(setup_ws, max_rows=20)
            for key, value in setup_ws.iter_rows(min_row=2, max_col=2, values_only=True):
                key_text = _safe_cell(key).casefold()
                if key_text and value is not None:
                    setup[key_text] = _safe_cell(value)
        metadata_category = setup.get("category_id", "")
        metadata_obtaining = setup.get("obtaining_id", "")
        metadata_options = setup.get("options_json", "")
        metadata_data_fields = setup.get("data_fields_json", "")
        aliases = {
            "category": ("id категории playerok", "id категории", "game_category_id", "category_id"),
            "obtaining": ("id способа получения playerok", "id способа получения", "obtaining_type_id"),
            "name": ("название товара", "название", "name"),
            "price": ("цена, ₽", "цена", "price"),
            "description": ("описание", "description"),
            "options": ("опции (json)", "опции json", "options_json"),
            "fields": ("данные товара (json)", "поля json", "data_fields_json"),
            "old_id": ("id старой карточки", "id старого товара", "old_item_id"),
        }
        resolved = {key: next((indexes[x] for x in variants if x in indexes), None)
                    for key, variants in aliases.items()}
        required = ("name", "price")
        if (any(resolved[k] is None for k in required)
                or (not (metadata_category and metadata_obtaining)
                    and (resolved["category"] is None or resolved["obtaining"] is None))
                or (recreate and resolved["old_id"] is None)):
            expected = ", ".join(RECREATE_HEADERS if recreate else IMPORT_HEADERS)
            raise ExcelInputError(
                "В этом файле нет выбранной категории/способа получения. Скачайте новый шаблон из Mini App "
                f"или добавьте технические ID. Также нужны столбцы: {expected}."
            )
        result, old_ids, errors = [], set(), []
        limit = MAX_RECREATE_ROWS if recreate else MAX_CREATE_ROWS
        data_rows = 0
        for row_no, row in enumerate(rows, start=2):
            if not row or not any(v is not None and str(v).strip() for v in row):
                continue
            data_rows += 1
            if data_rows > limit:
                raise ExcelInputError(f"За один запуск можно обработать не более {limit} строк.")

            def cell(key):
                idx = resolved[key]
                return row[idx] if idx is not None and idx < len(row) else None

            row_errors = []
            category = metadata_category or _safe_cell(cell("category"))
            obtaining = metadata_obtaining or _safe_cell(cell("obtaining"))
            name = _safe_cell(cell("name"))
            description = _safe_cell(cell("description"))
            if not category or not obtaining or not name:
                row_errors.append("проверьте выбранные категорию и способ получения и заполните название товара")
            if any(len(x) > 128 for x in (category, obtaining)) or len(name) > 140 or len(description) > 5000:
                row_errors.append("превышена допустимая длина поля (ID ≤128, название ≤140, описание ≤5000)")
            if any(ch in category + obtaining for ch in "\r\n\t"):
                row_errors.append("ID категории и способа получения должны быть одной строкой")
            price = None
            try:
                price_raw = cell("price")
                price_decimal = Decimal(str(price_raw).replace(" ", "").replace(",", "."))
                if not price_decimal.is_finite() or price_decimal <= 0 or price_decimal != price_decimal.to_integral_value():
                    raise InvalidOperation
                price = int(price_decimal)
            except (InvalidOperation, ValueError, TypeError):
                row_errors.append("цена должна быть положительным целым числом в рублях")
            try:
                options_raw = cell("options")
                if options_raw in (None, "") and metadata_options:
                    options_raw = metadata_options
                options = _parse_json_objects(options_raw, row_no=row_no, field_name="Опции (JSON)", kind="options")
            except ExcelInputError as error:
                row_errors.append(str(error).replace(f"Строка {row_no}: ", ""))
                options = []
            try:
                fields_raw = cell("fields")
                if fields_raw in (None, "") and metadata_data_fields:
                    fields_raw = metadata_data_fields
                data_fields = _parse_json_objects(fields_raw, row_no=row_no, field_name="Данные товара (JSON)", kind="fields")
            except ExcelInputError as error:
                row_errors.append(str(error).replace(f"Строка {row_no}: ", ""))
                data_fields = []
            old_id = ""
            if recreate:
                old_id = _safe_cell(cell("old_id"))
                if not old_id or len(old_id) > 128:
                    row_errors.append("укажите корректный ID старой карточки (до 128 символов)")
                elif old_id in old_ids:
                    row_errors.append(f"ID старой карточки {old_id} повторяется")
                else:
                    old_ids.add(old_id)
            if row_errors:
                errors.extend(f"Строка {row_no}: {message}" for message in row_errors)
                continue
            item = {"game_category_id": category, "obtaining_type_id": obtaining, "name": name,
                    "price": price, "description": description, "options": options,
                    "data_fields": data_fields, "attachments": [], "_excel_row": row_no}
            if recreate:
                item["old_item_id"] = old_id
            result.append(item)
        if errors:
            shown = errors[:80]
            suffix = f"\n…и ещё {len(errors) - len(shown)} ошибок." if len(errors) > len(shown) else ""
            raise ExcelInputError("Ошибки валидации Excel:\n" + "\n".join(f"• {x}" for x in shown) + suffix)
        if not result:
            raise ExcelInputError("В файле нет заполненных строк. Добавьте товары на листе «Импорт».")
        return result
    finally:
        formulas.close()
        values.close()


def parse_creation_workbook(payload: bytes) -> list[dict]:
    return _load_creation_sheet(payload, recreate=False)


def parse_recreation_workbook(payload: bytes) -> list[dict]:
    return _load_creation_sheet(payload, recreate=True)


def build_import_report_workbook(results: list[dict]) -> bytes:
    """Отчёт обработки строк импорта: пригоден для фильтрации и повторной проверки."""
    openpyxl = _workbook_module()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Результат импорта"
    headers = ("Строка", "Товар", "Результат", "Новый ID", "Ошибка")
    ws.append(list(headers))
    for result in results:
        row = ws.max_row + 1
        ws.cell(row, 1, int(result.get("row", 0) or 0))
        _write_literal(ws.cell(row, 2), result.get("name", ""))
        _write_literal(ws.cell(row, 3), result.get("result", ""))
        _write_literal(ws.cell(row, 4), result.get("new_id", ""))
        _write_literal(ws.cell(row, 5), result.get("error", ""))
    _style_header(ws)
    _format_sheet(ws)
    ws.auto_filter.ref = f"A1:E{max(2, ws.max_row)}"
    for col, width in {"A": 10, "B": 42, "C": 24, "D": 36, "E": 72}.items():
        ws.column_dimensions[col].width = width
    if ws.max_row > 1:
        from openpyxl.worksheet.table import Table, TableStyleInfo
        table = Table(displayName="ImportResults", ref=f"A1:E{ws.max_row}")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium4", showRowStripes=True, showColumnStripes=False)
        ws.add_table(table)
    summary = wb.create_sheet("Сводка")
    summary.append(["Результат", "Количество"])
    summary.append(["Всего строк", len(results)])
    for label in ("Создан и проверен", "Ранее обработан — пропущен", "Не отправлено", "Неопределённый результат", "Не выполнялось", "Ошибка"):
        summary.append([label, sum(1 for x in results if x.get("result") == label)])
    _style_header(summary)
    _format_sheet(summary)
    summary.column_dimensions["A"].width = 42
    summary.column_dimensions["B"].width = 18
    output = BytesIO()
    wb.save(output)
    return output.getvalue()


def derive_excel_key(secret: str | bytes) -> bytes:
    """Отдельный ключ подписи Excel: секрет лицензий не используется напрямую для другой цели."""
    import hashlib
    import hmac
    raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    return hmac.new(raw, b"pa-excel-integrity-v1", hashlib.sha256).digest()


def parse_items_edit_workbook(payload: bytes, *, integrity_key: str | bytes,
                              user_id: int, connection_id: int,
                              legacy_integrity_keys: tuple[str | bytes, ...] = ()) -> list[dict]:
    """Читает только подписанную выгрузку владельца; разрешено менять название/цену, не ID/статус."""
    import hashlib
    import hmac
    import json as _json

    rows = parse_items_workbook(payload)
    if len(rows) > 10:
        raise ExcelInputError("Для редактирования допускается не более 10 карточек за один запуск (как в bulk).")
    openpyxl = _workbook_module()
    try:
        wb = openpyxl.load_workbook(BytesIO(payload), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ExcelInputError("Не удалось прочитать контрольные данные файла.") from exc
    try:
        if "_integrity" not in wb.sheetnames:
            raise ExcelInputError("Для правки нужен свежий Excel-экспорт из этого аккаунта Playerok.")
        meta = wb["_integrity"]
        _validate_worksheet_size(meta, max_rows=MAX_ROWS + 10, max_columns=4)
        meta_rows = list(meta.iter_rows(values_only=True))
        if len(meta_rows) < 4:
            raise ExcelInputError("Контрольные данные Excel повреждены. Скачайте экспорт заново.")
        try:
            signed_user_id = int(meta_rows[0][1])
            signed_connection_id = int(meta_rows[1][1])
            signature = str(meta_rows[2][1] or "")
        except (IndexError, TypeError, ValueError):
            raise ExcelInputError("Контрольные данные Excel повреждены. Скачайте экспорт заново.") from None
        immutable = []
        original: dict[str, str] = {}
        for row in meta_rows[4:]:
            if not row or not row[0]:
                continue
            item_id, item_status = str(row[0]), str(row[1] or "").upper()
            if item_id in original:
                raise ExcelInputError("Контрольные данные содержат повтор ID. Скачайте экспорт заново.")
            original[item_id] = item_status
            immutable.append((item_id, item_status))
        immutable.sort()
        signed_payload = _json.dumps({"user_id": signed_user_id, "connection_id": signed_connection_id,
                                      "items": immutable}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        valid = False
        for candidate in (integrity_key, *legacy_integrity_keys):      # прежние выгрузки (подписаны напрямую секретом) ещё принимаются
            key = candidate.encode("utf-8") if isinstance(candidate, str) else bytes(candidate)
            expected = hmac.new(key, signed_payload.encode("utf-8"), hashlib.sha256).hexdigest()
            valid = hmac.compare_digest(signature, expected) or valid
        if (signed_user_id != int(user_id) or signed_connection_id != int(connection_id) or not valid):
            raise ExcelInputError("Этот файл создан для другого пользователя/подключения или контрольные ID были изменены.")
        for row in rows:
            item_id = str(row["id"])
            if item_id not in original or str(row.get("status") or "").upper() != original[item_id]:
                raise ExcelInputError("ID и статус изменять нельзя. Скачайте исходную выгрузку и меняйте только название/цену.")
        return rows
    finally:
        wb.close()


def build_deals_workbook(rows: list[dict], settings: dict, start: str, end: str, period_label: str) -> bytes:
    """Финансовый Excel по сделкам: суммы, себестоимость, комиссия и прибыль с фильтром статуса."""
    from modules.profit import sale_amounts

    openpyxl = _workbook_module()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Сделки"
    headers = ("ID сделки", "ID товара", "Название", "Статус сделки", "Оплачено", "Подтверждено",
               "Возврат", "Отменено", "Сумма, ₽", "Себестоимость, ₽", "Комиссия, %",
               "Комиссия, ₽", "Прибыль до комиссии, ₽", "Прибыль после комиссии, ₽", "Зачислено, ₽")
    ws.append(list(headers))
    totals = {"confirmed_amount": 0.0, "pending_amount": 0.0, "refund_amount": 0.0, "failed_amount": 0.0,
              "cost": 0.0, "commission": 0.0, "gross": 0.0, "net": 0.0,
              "cost_known": 0, "commission_known": 0, "profit_known": 0, "net_known": 0, "gross_missing": 0}
    for source in rows:
        price = float(source["price"]) if source.get("price") is not None else None
        cost = float(source["cost_price"]) if source.get("cost_price") is not None else None
        is_confirmed = (str(source.get("status") or "").upper() == "CONFIRMED" or
                        str(source.get("category") or "").lower() == "success")
        fee = rate = gross = net = credit = None
        if is_confirmed:
            amount, actual_fee, credit = sale_amounts(source)
            if amount is None:
                totals["gross_missing"] += 1
            price = float(amount) if amount is not None else None
            fee = float(actual_fee) if actual_fee is not None else None
            rate = fee / price * 100 if price and fee is not None else None
            if cost is not None:
                gross = price - cost if price is not None else None
                net = float(credit - Decimal(str(cost))) if credit is not None else None
        row_no = ws.max_row + 1
        for col, key in ((1, "playerok_deal_id"), (2, "item_id"), (3, "item_name"), (4, "status"),
                         (5, "paid_at"), (6, "success_at"), (7, "refund_at"), (8, "cancel_at")):
            _write_literal(ws.cell(row_no, col), source.get(key, ""))
        for col, value in ((9, price), (10, cost), (11, rate), (12, fee), (13, gross), (14, net), (15, credit)):
            ws.cell(row_no, col, value)
            ws.cell(row_no, col).number_format = '#,##0.00;[Red]-#,##0.00;–'
        deal_status = str(source.get("status") or "").upper()
        if price is not None:
            if is_confirmed:
                totals["confirmed_amount"] += price
            elif deal_status in {"PAID", "SENT"}:
                totals["pending_amount"] += price
            elif deal_status == "ROLLED_BACK":
                totals["refund_amount"] += price
            elif deal_status == "FAILED":
                totals["failed_amount"] += price
        if is_confirmed and cost is not None:
            totals["cost"] += cost
            totals["cost_known"] += 1
        if fee is not None:
            totals["commission"] += fee
            totals["commission_known"] += 1
        if gross is not None:
            totals["gross"] += gross
            totals["profit_known"] += 1
        if net is not None:
            totals["net"] += net
            totals["net_known"] += 1
    _style_header(ws)
    _format_sheet(ws)
    ws.auto_filter.ref = f"A1:O{max(2, ws.max_row)}"
    ws.freeze_panes = "A2"
    for col, width in {"A": 30, "B": 30, "C": 44, "D": 22, "E": 22, "F": 22, "G": 22,
                       "H": 22, "I": 17, "J": 20, "K": 16, "L": 18, "M": 22, "N": 24, "O": 18}.items():
        ws.column_dimensions[col].width = width
    if ws.max_row > 1:
        from openpyxl.worksheet.table import Table, TableStyleInfo
        table = Table(displayName="PlayerokDeals", ref=f"A1:O{ws.max_row}")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True, showColumnStripes=False)
        ws.add_table(table)

    summary = wb.create_sheet("Итоги")
    summary.append(["Показатель", "Значение"])
    summary_rows = [
        ("Период", period_label), ("Начало (UTC)", start), ("Конец (UTC, не включительно)", end),
        ("Количество сделок", len(rows)),
        ("Подтверждённые продажи, ₽", None if totals["gross_missing"] else totals["confirmed_amount"]),
        ("Оплачено, ждёт подтверждения, ₽", totals["pending_amount"]), ("Возвраты, ₽", totals["refund_amount"]),
        ("Неудачные сделки, ₽", totals["failed_amount"]),
        ("Себестоимость указана в подтверждённых продажах, шт.", totals["cost_known"]),
        ("Учтённая себестоимость подтверждённых продаж, ₽", totals["cost"]),
        ("Комиссия известна, шт.", totals["commission_known"]),
        ("Учтённая комиссия, ₽", totals["commission"] if totals["commission_known"] else None),
        ("Прибыль до комиссии, ₽", totals["gross"] if totals["profit_known"] else None),
        ("Прибыль после комиссии, ₽", totals["net"] if totals["net_known"] else None),
        ("Продажи с известной прибылью после комиссии, шт.", totals["net_known"]),
        ("Важно", "Итоги прибыли включают только известные значения. Для чистой прибыли нужны зачисление и себестоимость."),
    ]
    for row in summary_rows:
        summary.append(list(row))
    _style_header(summary)
    _format_sheet(summary)
    summary.column_dimensions["A"].width = 42
    summary.column_dimensions["B"].width = 96
    output = BytesIO()
    wb.save(output)
    return output.getvalue()
