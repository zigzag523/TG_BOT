"""Pure draft-only simulation of one synthetic deal event.

This module does not instantiate the runner, access storage, claim events, or
predict actual delivery. Unknown inputs are conservative; the legacy runner's
price fallback remains a separate issue (#52).
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from modules.event_workflows import EventWorkflowError, EventWorkflowRunner, TRIGGERS, validate_workflow

_SAMPLE_FIELDS = {"direction", "status", "item_id", "buyer_id", "price"}
_KNOWN_STATUSES = set().union(*TRIGGERS.values(), {"SENT", "PENDING"})
_BASE_WARNING = ("Это только вымышленный пример, не история продаж. Проверка не создаёт сценарий, "
                 "не ставит шаги в очередь, не отправляет уведомления и не подтверждает доступность "
                 "реальных событий или принадлежность карточки перед включением.")
_PRICE_WARNING = ("Неизвестная или некорректная сумма не равна 0 ₽. Текущий исполнитель может подменить её "
                  "нулём; нельзя надёжно предсказать результат такого реального события.")


def _result(outcome: str, reasons: list[str], warnings: list[str], steps: list[dict] | None = None) -> dict:
    steps = steps or []
    return {
        "mode": "synthetic", "outcome": outcome, "reasons": reasons, "warnings": warnings,
        "projected_notifications": len(steps) if outcome == "matched" else 0 if outcome == "skipped" else None,
        "steps": steps,
    }


def _choice(value, allowed: set[str], label: str, invalid: list[str]) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or value.strip().upper() not in allowed:
        invalid.append(f"Некорректное значение «{label}» в примере.")
        return None
    return value.strip().upper()


def _identifier(value, label: str, invalid: list[str]) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        invalid.append(f"Некорректный {label} в примере.")
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > 128 or any(ch.isspace() for ch in text):
        invalid.append(f"Некорректный {label} в примере.")
        return None
    return text


def _price(value, invalid: list[str]) -> Decimal | None:
    if value is None or value == "":
        return None
    if type(value) not in (str, int, float):
        invalid.append("Некорректная сумма примера.")
        return None
    text = str(value).strip().replace(",", ".")
    if not text:
        return None
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", text):
        invalid.append("Сумма примера должна быть неотрицательным числом с точностью до копеек.")
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        invalid.append("Некорректная сумма примера.")
        return None


def _draft_shape_is_valid(settings: dict) -> bool:
    # The UI accepts whole numbers and text. Refuse ambiguous coercions in
    # preview rather than silently showing a different draft than the seller entered.
    def text(value):
        return value is None or isinstance(value, str)

    def whole(value):
        return (value is None or type(value) is int or
                (isinstance(value, str) and (not value.strip() or re.fullmatch(r"[+-]?[0-9]+", value.strip()))))

    if not isinstance(settings, dict):
        return False
    if any(not text(settings.get(key)) for key in ("trigger", "item_id", "buyer_id", "message")):
        return False
    if any(not whole(settings.get(key)) for key in ("min_price", "max_price")):
        return False
    actions = settings.get("actions")
    if actions is None:
        return True
    return isinstance(actions, list) and all(
        isinstance(action, dict) and text(action.get("type")) and text(action.get("message"))
        and whole(action.get("delay_minutes")) for action in actions
    )


def preview_workflow(settings: dict, sample: dict) -> dict:
    """Validate a draft and project a relative notification timeline for one sample."""
    warnings = [_BASE_WARNING]
    if not _draft_shape_is_valid(settings):
        return _result("invalid", ["Некорректные параметры сценария: нужны текст и целые числа без неявного преобразования."], warnings)
    try:
        clean = validate_workflow(settings)
    except EventWorkflowError as error:
        return _result("invalid", [str(error)], warnings)
    except (ValueError, TypeError, OverflowError):
        return _result("invalid", ["Некорректные параметры сценария."], warnings)
    if not isinstance(sample, dict) or set(sample) - _SAMPLE_FIELDS:
        return _result("invalid", ["Пример содержит неизвестные параметры."], warnings)

    invalid: list[str] = []
    direction = _choice(sample.get("direction"), {"IN", "OUT"}, "направление сделки", invalid)
    status = _choice(sample.get("status"), _KNOWN_STATUSES, "статус сделки", invalid)
    item_id = _identifier(sample.get("item_id"), "ID карточки", invalid)
    buyer_id = _identifier(sample.get("buyer_id"), "ID покупателя", invalid)
    amount = _price(sample.get("price"), invalid)
    if amount is None:
        warnings.append(_PRICE_WARNING)
    if clean["max_price"] == 0:
        warnings.append("В текущем исполнителе 0 в верхней границе суммы означает отсутствие ограничения.")
    if invalid:
        return _result("invalid", invalid, warnings)

    skip: list[str] = []
    unknown: list[str] = []
    if direction is None:
        unknown.append("Неизвестно направление сделки.")
    elif direction != "OUT":
        skip.append("Сценарии продавца обрабатывают только исходящие продажи (OUT).")
    if status is None:
        unknown.append("Неизвестен статус сделки.")
    elif status not in TRIGGERS[clean["trigger"]]:
        skip.append("Статус сделки не соответствует выбранному событию.")

    for field, actual, label in (("item_id", item_id, "ID карточки"), ("buyer_id", buyer_id, "ID покупателя")):
        if clean[field]:
            if actual is None:
                unknown.append(f"Неизвестен {label}, поэтому условие не проверено.")
            elif actual != clean[field]:
                skip.append(f"{label} не соответствует фильтру.")

    minimum, maximum = clean["min_price"], clean["max_price"] or None
    price_in_message = any("{price}" in step["message"] for step in clean["actions"])
    if amount is None:
        if minimum > 0 or maximum is not None or price_in_message:
            unknown.append("Сумма нужна для проверки диапазона или текста уведомления.")
    elif amount < minimum or (maximum is not None and amount > maximum):
        skip.append("Сумма находится за пределами диапазона.")

    if buyer_id is None and any("{buyer_id}" in step["message"] for step in clean["actions"]):
        unknown.append("Неизвестен ID покупателя для текста уведомления.")

    if skip:
        # A known false condition is sufficient to skip, even if another input
        # is missing. We still report unknown values as warnings, not matches.
        return _result("skipped", skip, warnings + unknown)
    if unknown:
        return _result("unknown", unknown, warnings)

    values = {"status": status or "неизвестно", "item": "Тестовый товар",
              "price": f"{amount:g}" if amount is not None else "неизвестно",
              "deal_id": "preview-example", "buyer_id": (buyer_id or "")[:64]}
    steps = []
    after = 0
    for index, action in enumerate(clean["actions"], 1):
        delay = action["delay_minutes"]
        after += delay
        # Reuse only the existing pure text renderer, never the runtime runner.
        steps.append({"number": index, "delay_minutes": delay, "after_minutes": after,
                      "message": EventWorkflowRunner._render_message(action["message"], values)})
    return _result("matched", ["Известные условия соответствуют этому примеру."], warnings, steps)
