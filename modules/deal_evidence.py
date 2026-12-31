"""Local observed deal record for a seller's manual support preparation."""
from __future__ import annotations

from datetime import datetime, timezone
import re

STATUSES = {"PAID", "SENT", "CONFIRMED", "ROLLED_BACK", "FAILED"}


def valid_deal_reference(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def _local_timestamp(value, now):
    if not isinstance(value, str) or len(value) > 40:
        return "неизвестно"
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp > now:
            return "неизвестно"
        return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError):
        return "неизвестно"


def local_deal_evidence(deal_id: str, row: dict, now: datetime) -> str:
    """No raw content, buyer identity, payment time, delivery proof or invented reasons."""
    if not valid_deal_reference(deal_id):
        raise ValueError("invalid_deal_id")
    now = now.astimezone(timezone.utc)
    status = row.get("status")
    status = status if isinstance(status, str) and status in STATUSES else "UNKNOWN"
    return "\n".join((
        "Черновик сведений по сделке — локальная история TG_BOT",
        f"ID сделки: {deal_id}",
        f"Сохранённый статус: {status}",
        f"Первое локальное сохранение (включая импорт): {_local_timestamp(row.get('created_at'), now)}",
        f"Последнее локальное изменение записи: {_local_timestamp(row.get('updated_at'), now)}",
        f"Сформировано UTC: {now.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "Актуальный статус Playerok, точное время оплаты, фактическая выдача и получение товара не подтверждены этим снимком.",
        "Что дополнить вручную: суть обращения, проверенные доказательства исполнения и актуальные требования площадки. Не добавляйте пароли или данные для выдачи.",
        "Это не официальный документ и не отправленное обращение.",
    ))
