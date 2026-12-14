"""Локальная проверка полноты и полезности текста карточки без выдумывания фактов.

Это не генеративный AI и не предсказание модерации Playerok: анализатор ищет
конкретные сведения, условия, повторы и рекламные фразы в предоставленном тексте.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CardIssue:
    code: str
    severity: str
    title: str
    suggestion: str


_CONTENT_GROUPS: dict[str, str] = {
    "contents": (
        r"\b(вход|комплект|состав|содержим|получите|переда[её]тся|количеств|"
        r"\d+\s*(?:шт|штук|единиц)|аккаунт|валют|предмет|набор|доступ|подписк)\w*"
    ),
    "delivery": (
        r"\b(выдач|передач|достав|автоматическ|после\s+оплат|в\s+течение|"
        r"срок|минут|часов|дней|получени|чат|почт|ссылк)\w*"
    ),
    "requirements": (
        r"\b(услови|ограничени|требовани|совместим|платформ|сервер|регион|"
        r"верси|уровен|доступ|поддержива|операционн|устройств)\w*"
    ),
    "support_terms": r"\b(поддержк|гаранти|возврат|обмен|провер|связ|правил|инструкц|безопасност)\w*",
}

_FACT_SIGNALS: dict[str, str] = {
    "included_content": (
        r"\b(в\s+комплект\s+вход|включ(?:ает|ено|ены)|содержит|"
        r"вы\s+получ(?:ите|аете)|переда[её]тся\s+\d+|количество\s*[:—-])"
    ),
    "numeric_details": (
        r"(?:\d+\s*(?:шт\.?|штук|единиц|уров(?:ень|ня)?|lvl|гб|gb|тб|tb|"
        r"дней|день|час(?:а|ов)?|минут|мин\.?|₽|руб\.?|процент(?:ов)?|%)|"
        r"(?:уровень|ранг|баланс|количество)\s*[:№#-]?\s*\d+)"
    ),
    "transfer_method": (
        r"\b(автоматическ\w*|после\s+оплат\w*|через\s+чат|в\s+личн\w*\s+сообщен|"
        r"на\s+почт\w*|по\s+ссылк\w*|передач\w*\s+(?:аккаунт|товар|доступ))"
    ),
    "platform_or_region": (
        r"\b(steam|epic\s+games|playstation|xbox|android|ios|windows|"
        r"регион\s+[а-яёa-z0-9-]+|сервер\s+[а-яёa-z0-9-]+|версия\s*[0-9][\w.:-]*)"
    ),
    "usage_conditions": (
        r"\b(одноразов\w*|повторн\w*\s+использован|срок\s+действ\w*|"
        r"действует\s+до|необходим\w*\s+подтвержден|ограничен\w*|"
        r"возврат\w*\s+не|без\s+возврат\w*|требуется\s+подтвержден)"
    ),
    "support_conditions": (
        r"\b(поддержк\w*\s+(?:с\s+\d|доступн|работа)|доступн\w*\s+поддержк\w*|"
        r"ответ\s+в\s+течение|связь\s+через|по\s+вопросам\s+.{0,50}\s+обращ)"
    ),
}

_GENERIC_PHRASES: tuple[str, ...] = (
    r"\bлучший\s+(?:выбор|товар|вариант)\b",
    r"\bотличн(?:ый|ая|ое)\s+(?:товар|вариант|предложени)\b",
    r"\bвысок(?:ое|ого)\s+качеств\w*\b",
    r"\bбыстро\s+и\s+качественно\b",
    r"\bбез\s+проблем\b",
    r"\bне\s+пожалеете\b",
    r"\bсам(?:ая|ый|ое)\s+низк(?:ая|ие|ий)\s+цен\w*\b",
    r"\bпишите\s+(?:в\s+)?(?:лс|личн\w*\s+сообщен)\b",
    r"\bвсё\s+просто\b",
    r"\b100\s*%\s*гаранти\w*\b",
    r"\bпроверенный\s+продавец\b",
    r"\bвыгодн(?:ая|ое|ый)\s+покупк\w*\b",
)

_STOP_WORDS = {
    "и", "в", "во", "на", "с", "со", "по", "для", "от", "до", "из", "к", "у",
    "а", "но", "или", "не", "без", "при", "это", "этот", "эта", "эти", "все",
    "всё", "как", "что", "так", "же", "мы", "вы", "вам", "вас", "он", "она",
    "они", "его", "ее", "её", "их", "быть", "будет", "есть", "можно", "после",
    "покупки", "покупатель", "покупателя", "товар", "товара", "продавец", "продавца",
}


def _word_tokens(value: str) -> list[str]:
    return re.findall(r"[a-zа-яё0-9][a-zа-яё0-9_-]{1,}", value.casefold(), flags=re.IGNORECASE)


def _matched_groups(text: str, patterns: dict[str, str]) -> list[str]:
    return [key for key, pattern in patterns.items()
            if re.search(pattern, text, flags=re.IGNORECASE | re.UNICODE)]


def _generic_phrase_count(text: str) -> int:
    return sum(len(re.findall(pattern, text, flags=re.IGNORECASE | re.UNICODE))
               for pattern in _GENERIC_PHRASES)


def review_card(item: dict[str, Any]) -> dict[str, Any]:
    name = str(item.get("name") or "").strip()[:300]
    description = str(item.get("description") or "").strip()[:10000]
    normalized = description.casefold()
    status = str(item.get("status") or "UNKNOWN").upper()[:32]
    price = item.get("price")
    issues: list[CardIssue] = []
    score = 100

    title_tokens = [token for token in _word_tokens(name) if token not in _STOP_WORDS]
    description_tokens = _word_tokens(description)
    substantive_tokens = [token for token in description_tokens if token not in _STOP_WORDS]
    unique_word_ratio = (len(set(substantive_tokens)) / len(substantive_tokens)) if substantive_tokens else 0.0
    informative_word_count = len(substantive_tokens)

    if len(name) < 12:
        score -= 18
        issues.append(CardIssue("title_short", "warning", "Название слишком короткое",
                                "Уточните, что именно продаётся, и добавьте реальные характеристики товара."))
    if len(name) > 110:
        score -= 12
        issues.append(CardIssue("title_long", "info", "Название может быть перегружено",
                                "Оставьте тип товара и 1–3 главные характеристики; уберите повторы и рекламные слова."))
    if name and name.upper() == name and any(ch.isalpha() for ch in name):
        score -= 8
        issues.append(CardIssue("title_caps", "info", "Название написано заглавными буквами",
                                "Используйте обычный регистр — так название легче читать."))
    if re.search(r"(.)\1{5,}", name):
        score -= 8
        issues.append(CardIssue("title_repeated", "warning", "В названии есть повторяющиеся символы",
                                "Уберите декоративные повторы символов."))
    generic_title = re.fullmatch(
        r"(?iu)(?:новый\s+)?(?:товар|аккаунт|предмет|услуга|подарок|продаю|название|тест)(?:\s+(?:товар|аккаунт|предмет|услуга))*[.! ]*",
        name,
    )
    if generic_title:
        score -= 15
        issues.append(CardIssue("title_generic", "warning", "Название не отличает карточку от других",
                                "Укажите игру, тип предмета или другую подтверждённую характеристику."))

    if len(description) < 80:
        score -= 22
        issues.append(CardIssue("description_short", "warning", "Описание короткое",
                                "Добавьте подтверждённые сведения: что получает покупатель, как проходит передача и какие есть условия."))
    elif len(description) < 240:
        score -= 8
        issues.append(CardIssue("description_medium", "info", "Описание можно сделать информативнее",
                                "Добавьте конкретику о комплектации, сроках передачи и ограничениях, если они применимы."))
    if description and len(description.splitlines()) <= 1 and len(description) > 180:
        score -= 6
        issues.append(CardIssue("description_wall", "info", "Описание трудно просматривать",
                                "Разбейте длинный абзац на короткие блоки с отдельными условиями."))
    if description and re.search(r"\n\s*[-•*]\s+", description) is None and len(description) > 300:
        issues.append(CardIssue("no_list", "info", "Нет структурированного списка",
                                "Оформите комплектацию или этапы получения списком, если в карточке несколько пунктов."))

    content_coverage = _matched_groups(description, _CONTENT_GROUPS)
    fact_signals = _matched_groups(normalized, _FACT_SIGNALS)
    generic_phrase_count = _generic_phrase_count(normalized)
    lines = [line.strip().casefold() for line in description.splitlines() if line.strip()]
    duplicate_line_ratio = (1 - len(set(lines)) / len(lines)) if len(lines) >= 3 else 0.0
    title_description_overlap = (
        len(set(title_tokens) & set(substantive_tokens)) / len(set(title_tokens))
        if title_tokens else 0.0
    )

    if description and informative_word_count < 15 and len(description) >= 80:
        score -= 10
        issues.append(CardIssue("description_low_information", "warning", "Мало содержательных слов",
                                "Замените общие фразы на названия, характеристики и условия, которые покупатель может проверить."))
    if description and len(description) >= 100:
        if len(fact_signals) == 0:
            score -= 25
            issues.append(CardIssue("description_no_concrete_facts", "warning", "Не обнаружены конкретные сведения",
                                    "Опишите реальные детали: состав, числовые параметры, способ передачи, регион или ограничения."))
        elif len(fact_signals) == 1:
            score -= 12
            issues.append(CardIssue("description_few_concrete_facts", "warning", "Указан только один тип конкретных сведений",
                                    "Добавьте ещё один применимый факт — например, способ передачи или условия использования."))
    if description and len(content_coverage) == 0 and len(description) >= 100:
        score -= 10
        issues.append(CardIssue("description_no_content_coverage", "warning", "Не раскрыта суть предложения",
                                "Объясните, что именно входит в покупку и что получит клиент после оплаты."))
    elif description and len(content_coverage) == 1 and len(description) >= 100:
        score -= 5
        issues.append(CardIssue("description_limited_coverage", "info", "Раскрыта только одна сторона предложения",
                                "Дополните описание применимыми сведениями о передаче, требованиях или поддержке."))
    if generic_phrase_count >= 2 and len(fact_signals) <= 1:
        score -= min(22, 10 + generic_phrase_count * 2)
        issues.append(CardIssue("description_generic_marketing", "warning", "Много рекламы, мало проверяемой информации",
                                "Сократите обещания вроде «лучший товар» и «без проблем». Вместо них укажите проверяемые факты."))
    if informative_word_count >= 20 and unique_word_ratio < 0.48:
        score -= 10
        issues.append(CardIssue("description_repetitive_vocabulary", "warning", "Текст перегружен повторами",
                                "Удалите повторяющиеся общие слова и оставьте отдельные факты о товаре."))
    if duplicate_line_ratio >= 0.25:
        score -= 8
        issues.append(CardIssue("description_repeated_lines", "warning", "В описании повторяются строки",
                                "Удалите дублирующиеся строки."))
    if len(title_tokens) >= 2 and len(description) >= 120 and title_description_overlap < 0.15:
        score -= 8
        issues.append(CardIssue("title_description_mismatch", "info", "Описание слабо связано с названием",
                                "Проверьте, что текст относится именно к этой карточке, а не скопирован из другого объявления."))
    if not description:
        score -= 30
        issues.append(CardIssue("description_empty", "warning", "Описание отсутствует",
                                "Заполните описание фактами о товаре до публикации."))
    if price is None:
        score -= 10
        issues.append(CardIssue("price_missing", "warning", "Цена не получена",
                                "Обновите карточку и проверьте цену в Playerok."))

    if status in {"BLOCKED", "DECLINED", "EXPIRED"}:
        issues.append(CardIssue("status_attention", "warning", f"Статус карточки: {status}",
                                "Сначала разберитесь со статусом карточки; улучшение текста само по себе его не изменит."))
    # Длинный рекламный текст не может получить высокий балл без фактической информации.
    if len(description) >= 100 and not fact_signals:
        score = min(score, 55)
    elif len(description) >= 100 and len(fact_signals) == 1:
        score = min(score, 72)
    score = max(0, min(100, score))
    if not issues:
        issues.append(CardIssue("looks_good", "success", "Явных проблем текста не найдено",
                                "Проверка нашла признаки конкретного содержания и не обнаружила выраженных проблем структуры."))

    return {
        "item_id": str(item.get("id") or "")[:128],
        "name": name[:200],
        "status": status,
        "score": score,
        "grade": "excellent" if score >= 85 else "good" if score >= 70 else "needs_work",
        "title_length": len(name),
        "description_length": len(description),
        "informative_word_count": informative_word_count,
        "unique_word_ratio": round(unique_word_ratio, 3),
        "title_description_overlap": round(title_description_overlap, 3),
        "content_coverage": content_coverage,
        "content_coverage_count": len(content_coverage),
        "content_coverage_total": len(_CONTENT_GROUPS),
        "fact_signals": fact_signals,
        "fact_signal_count": len(fact_signals),
        "generic_phrase_count": generic_phrase_count,
        "issues": [issue.__dict__ for issue in issues[:12]],
        "engine": "local_rules_v2",
        "disclaimer": "Внешняя AI-модель не используется. Это локальная проверка текстовых признаков: она не подтверждает достоверность сведений и не предсказывает модерацию или продажи.",
    }


def build_description_draft(current: str, seller_facts: str) -> str:
    """Build a cleaner draft using existing text plus facts explicitly supplied by the seller."""
    facts = str(seller_facts or "").strip()
    if not facts or len(facts) > 3000:
        raise ValueError("Добавьте факты о товаре (1–3000 символов).")
    original = str(current or "").strip()
    normalized = re.sub(r"\n{3,}", "\n\n", original)
    normalized = "\n".join(line.rstrip() for line in normalized.splitlines()).strip()
    if facts.casefold() in normalized.casefold():
        raise ValueError("Эти сведения уже есть в текущем описании.")
    sections = []
    if normalized:
        sections.append(normalized)
    sections.extend(("Дополнительная информация", facts))
    draft = "\n\n".join(sections)
    if len(draft) > 10000:
        raise ValueError("Итоговое описание превышает 10 000 символов.")
    return draft
