"""Deterministic preflight checks for Playerok listing text and chat messages.

This is a conservative assistant, not an official Playerok moderation API.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>]+")
_BARE_DOMAIN_RE = re.compile(
    r"(?i)\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:com|ru|net|org|io|gg|me|app|store|xyz|info|site|online|pro|dev|link|cc)"
    r"(?:/[^\s<>]*)?"
)
_EMAIL_RE = re.compile(r"(?i)\b[\w.+-]{1,64}@[\w.-]{1,190}\.[a-z]{2,24}\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+7|8|7)[\s()-]?\d{3}[\s()-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}(?!\w)")
_HANDLE_RE = re.compile(r"(?i)(?:telegram|телеграм|тг|whatsapp|вотсап|discord|дискорд)\s*[:@]?\s*@?[a-z0-9_.-]{4,}")
_DIRECT_PAY_RE = re.compile(
    r"(?i)(?:перевед(?:и|ите|ите\s+мне)|оплат(?:и|ите)|скинь(?:те)?|перевод)"
    r".{0,45}(?:на\s+карт|по\s+номер|сбп|сбер|тинькофф|кошел[её]к|крипт|qiwi|юмани|yoomoney)"
)
_RISKY_PRODUCT_RE = re.compile(
    r"(?i)\b(?:аккаунт\s+(?:steam|telegram|discord|instagram|vk|вк|почт)|"
    r"vpn|proxy|прокси|впн|чит(?:ы|ов)?|читы|взлом|crack|keygen|пиратск|"
    r"криптовалют|ставк|казино|гарантированный\s+доход|рандомн(?:ый|ая)\s+(?:аккаунт|бокс|ключ))\b"
)
_OFF_PLATFORM_HINT_RE = re.compile(r"(?i)(?:вне\s+площадк|напрямую|личн(?:ые|ый)\s+контакт|без\s+комисси)")
_NO_LIABILITY_RE = re.compile(r"(?i)(?:не\s+несу\s+ответственност|без\s+гаранти|претензии\s+не\s+принимаю)")
_PLAYEROK_HOSTS = ("playerok.com", "playerok.ru")


def _is_playerok_url(url: str) -> bool:
    candidate = url if "://" in url else f"https://{url}"
    try:
        host = (urlsplit(candidate).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    return any(host == root or host.endswith("." + root) for root in _PLAYEROK_HOSTS)


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    title: str
    message: str
    blocking: bool = False

    def as_dict(self) -> dict:
        return {"code": self.code, "severity": self.severity, "title": self.title,
                "message": self.message, "blocking": self.blocking}


def review_text(text: str, *, kind: str = "listing") -> dict:
    """Returns deterministic findings; only explicit off-platform/payment patterns block sends."""
    if kind not in {"listing", "message"}:
        raise ValueError("kind must be listing or message")
    source = str(text or "")[:12000]
    findings: list[Finding] = []
    urls = [match.group(0).rstrip(".,!?:;)") for pattern in (_URL_RE, _BARE_DOMAIN_RE)
            for match in pattern.finditer(source)]
    foreign_urls = list(dict.fromkeys(url for url in urls if not _is_playerok_url(url)))
    if foreign_urls:
        findings.append(Finding("external_link", "critical", "Внешняя ссылка",
                                 "Сторонние ссылки и приглашения могут нарушать правила Playerok.", True))
    if _EMAIL_RE.search(source) or _PHONE_RE.search(source) or _HANDLE_RE.search(source):
        findings.append(Finding("external_contact", "critical", "Внешние контакты",
                                 "Не публикуйте телефон, почту или контакты мессенджеров для обхода чата Playerok.", True))
    if _DIRECT_PAY_RE.search(source) or (_OFF_PLATFORM_HINT_RE.search(source) and re.search(r"(?i)оплат|перевод|деньг|плат[её]ж", source)):
        findings.append(Finding("off_platform_payment", "critical", "Оплата вне Playerok",
                                 "Не предлагайте прямые переводы или оплату вне защищённой сделки Playerok.", True))
    if _RISKY_PRODUCT_RE.search(source):
        findings.append(Finding("restricted_category_review", "warning", "Проверьте категорию товара",
                                 "В тексте есть признаки категории, для которой могут действовать специальные запреты. Сверьте товар с актуальными правилами Playerok."))
    if _NO_LIABILITY_RE.search(source):
        findings.append(Finding("liability_disclaimer", "warning", "Отказ от ответственности",
                                 "Правила Playerok возлагают на продавца ответственность за качество товара и устанавливают собственную гарантию площадки."))
    if len(source) > (2000 if kind == "message" else 10000):
        findings.append(Finding("length", "warning", "Большой объём текста",
                                 "Сократите текст и оставьте только важную информацию."))
    blocking = any(item.blocking for item in findings)
    score = max(0, 100 - sum(45 if f.blocking else 15 for f in findings))
    return {"kind": kind, "score": score, "blocking": blocking,
            "findings": [item.as_dict() for item in findings],
            "disclaimer": "Автоматическая предварительная проверка по известным ограничениям; это не решение модерации Playerok."}
