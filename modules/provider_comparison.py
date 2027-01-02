"""Read-only comparison of persisted supplier catalogues.

The comparison deliberately runs against per-user SQLite snapshots through UserContext.
It never accesses provider credentials and never creates supplier orders.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import unicodedata
import re
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from typing import Any

from core.identifiers import is_uuid
from plugins.g2bulk_fields import verified_fields
from core.permissions import UserContext
from modules.partner_catalogs import PROVIDERS as PARTNERS, scoped_key, snapshot
from modules.platform_vouchers import BRANDS, COUNTRY as CARD_COUNTRY, REGION as CARD_REGION, EXCLUDED as CARD_EXCLUDED, brand_of, identify

MOBILE_GAMES = ("PUBG Mobile", "Mobile Legends", "Free Fire", "Roblox", "Genshin Impact")
SUPPORTED_GAMES = MOBILE_GAMES + tuple(BRANDS)
_UNIT_ALIASES = (
    # Product-specific currencies must be checked before broad/default context.
    ("world of wonder coins", "wow_coin"), ("world of wonder coin", "wow_coin"),
    ("wow coins", "wow_coin"), ("wow coin", "wow_coin"),
    ("unknown cash", "uc"), ("unknowncash", "uc"),
    ("genesis crystals", "genesis_crystal"), ("genesiscrystals", "genesis_crystal"),
    ("genesis crystal", "genesis_crystal"), ("genesiscrystal", "genesis_crystal"),
    ("primogems", "primogem"), ("primogem", "primogem"),
    ("crystals", "crystal"), ("crystal", "crystal"),
    ("diamonds", "diamond"), ("diamond", "diamond"),
    ("robux", "robux"), ("uc", "uc"), ("usd", "usd"),
    ("gems", "gem"), ("gem", "gem"),
)
_UNIT_LABELS = {
    "uc": "UC", "wow_coin": "WOW Coins", "diamond": "Diamonds",
    "robux": "Robux", "crystal": "Crystals", "genesis_crystal": "Genesis Crystals",
    "primogem": "Primogems", "gem": "Gems", "usd": "USD",
}
_PASS_MARKERS = ("elite pass", "royale pass", "battle pass", "monthly pass", "season pass",
                 "pass lv", "pass lvl", "welkin moon", "blessing of the welkin", "membership",
                 "subscription", "подписка", "элитный пропуск", "пропуск")


# A shared brand or denomination is insufficient evidence across editions.
_OTHER_EDITION = re.compile(
    r"\b(?:mobile *legends *adventure|mlbb *adventure|pubg *(?:mobile|m) *(?:lite|india)|"
    r"bgmi|battlegrounds *mobile *india|pubg *new *state|free *fire *max)\b"
)


def _game_words(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def normalize_game(value: Any) -> str | None:
    text = _game_words(value)
    if _OTHER_EDITION.search(text):
        return None
    compact = text.replace(" ", "")
    # Supplier catalogues often shorten the brand to `PUBG`; in this comparison
    # context PUBG unambiguously means PUBG Mobile (desktop PUBG is not supported).
    if "pubg" in text and ("mobile" in text or compact in {"pubg", "pubgm", "pubgmobile"}):
        return "PUBG Mobile"
    if "mobile legends" in text or "mlbb" in compact:
        return "Mobile Legends"
    if "free fire" in text or "freefire" in compact:
        return "Free Fire"
    if "roblox" in text:
        return "Roblox"
    if "genshin" in text:
        return "Genshin Impact"
    return None


def _first_text(row: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()
    return ""


_NUMBER_PATTERN = re.compile(
    r"(?<!\d)\d{1,3}(?:[\s,]\d{3})+(?:[.,]\d+)?|(?<!\d)\d+(?:[.,]\d+)?"
)
_AMBIGUOUS_NOMINAL = re.compile(
    r"%|(?<!\w)-\d|(?<![A-Za-z])[x×*]\s*\d|\d\s*[x×*](?![A-Za-z])|\b(?:lv|lvl|level|days?|hours?|weeks?|months?|"
    r"duration|first[- ]time|first[- ](?:top[ -]?up|purchase|recharge)|new account|double|"
    r"уровень|уровня|дней|дня|часов|недель|месяцев|первое пополнение|двойной)\b",
    re.I,
)


def _numbers(text: str) -> list[tuple[Decimal, int, int]] | None:
    found = []
    for match in _NUMBER_PATTERN.finditer(text):
        raw = re.sub(r"\s+", "", match.group(0)).replace(",", ".")
        # Comma between groups of three is a thousands separator, not decimal.
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", match.group(0)):
            raw = match.group(0).replace(",", "")
        try:
            value = Decimal(raw)
        except InvalidOperation:
            return None
        if not value.is_finite() or value <= 0:
            return None
        found.append((value, match.start(), match.end()))
    return found


def _explicit_addition(text: str, left_end: int, right_start: int, unit: str) -> bool:
    if text.count("+") != 1:
        return False
    middle = text[left_end:right_start].casefold()
    if "+" not in middle:
        return False
    for alias, canonical in sorted(_UNIT_ALIASES, key=lambda row: -len(row[0])):
        if canonical == unit:
            middle = re.sub(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", "", middle)
    middle = re.sub(r"\b(?:bonus|бонус)\b", "", middle)
    return not re.sub(r"[\s()+]", "", middle)


def _units_in_text(text: str) -> set[str]:
    normalized = str(text or "").casefold().replace("_", " ").replace("-", " ")
    found = {canonical for alias, canonical in _UNIT_ALIASES
             if re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", normalized)}
    # The generic `crystal` alias also matches the tail of `genesis crystals`.
    if "genesis_crystal" in found:
        found.discard("crystal")
    return found


def _unit_in_text(text: str) -> str | None:
    units = _units_in_text(text)
    return next(iter(units)) if len(units) == 1 else None


def _is_named_pass(title: str) -> bool:
    folded = str(title or "").casefold().replace("_", " ").replace("-", " ")
    return any(marker in folded for marker in _PASS_MARKERS)


def parse_denomination(game: str, title: Any, context: str = "", *, delivery: str | None = None) -> tuple[str, str] | None:
    """Extract a currency denomination only when the unit is explicit.

    A game default is deliberately not enough: PUBG's Elite Pass and WOW Coins
    are different products from UC. Context may supply a unit only for a numeric
    title (e.g. `60`) and never overrides a unit or product type in the title.
    """
    title_text = str(title or "").strip()
    if not title_text or _is_named_pass(title_text) or _AMBIGUOUS_NOMINAL.search(title_text):
        return None
    title_unit = _unit_in_text(title_text)
    if title_unit:
        unit = title_unit
    else:
        # A title such as "60 WOW Coins" must never inherit UC from the parent
        # product/category context. Only bare numeric SKU titles may inherit a unit.
        if _is_named_pass(str(context or "")):
            return None
        compact_title = re.sub(r"[\s.,+:/_-]", "", title_text)
        if not compact_title.isdigit():
            return None
        unit = _unit_in_text(context)
    nums = _numbers(title_text)
    if not nums or not unit or len(nums) > 2:
        return None
    if len(nums) == 1:
        # A bonus with no explicit size, a trailing + or a multiplier is not
        # evidence of the final face amount.
        if "+" in title_text or re.search(r"\b(?:bonus|бонус)\b", title_text, re.I):
            return None
        total = nums[0][0]
    else:
        # A second number is never implicitly added or ignored. Accept the
        # documented/simple two-number arithmetic notation only.
        if not _explicit_addition(title_text, nums[0][2], nums[1][1], unit):
            return None
        total = nums[0][0] + nums[1][0]
    return format(total.normalize(), "f"), unit


def _slug_product(value: str) -> str:
    text = str(value or "").casefold()
    text = re.sub(r"\b(pubg\s*mobile|pubgm|mobile\s*legends|mlbb|free\s*fire|genshin\s*impact|roblox)\b", " ", text)
    text = re.sub(r"[^a-z0-9а-яё]+", "_", text, flags=re.IGNORECASE).strip("_")
    return re.sub(r"_+", "_", text)[:100]


def _product_identity(game: str, title: Any, context: str = "", *, delivery: str | None = None) -> dict[str, str] | None:
    title_text = str(title or "").strip()
    denomination = parse_denomination(game, title_text, context, delivery=delivery)
    if denomination:
        quantity, unit = denomination
        unit_label = _UNIT_LABELS.get(unit, unit.replace("_", " ").title())
        kind = "gift_card" if unit == "usd" and normalize_delivery(delivery) == "gift_card_code" else "currency"
        return {"product_type": kind, "product_key": f"{kind}:{unit}:{quantity}",
                "quantity": quantity, "unit": unit, "nominal": f"{quantity} {unit_label}"}

    pass_source = title_text if _is_named_pass(title_text) else str(context or "").strip()
    if _is_named_pass(pass_source):
        folded_pass = pass_source.casefold()
        level_match = re.search(r"(?:lv|lvl|level)\s*\.?\s*([0-9]+)\s*(?:[-–]|to)\s*([0-9]+)",
                                folded_pass)
        if "elite pass" in folded_pass:
            slug = (f"elite_pass_lv{level_match.group(1)}_{level_match.group(2)}"
                    if level_match else "elite_pass")
        elif "royale pass" in folded_pass:
            slug = "royale_pass"
        elif "battle pass" in folded_pass:
            slug = "battle_pass"
        elif "welkin moon" in folded_pass or "blessing of the welkin" in folded_pass:
            slug = "welkin_moon"
        else:
            slug = _slug_product(pass_source)
        return {"product_type": "pass", "product_key": f"pass:{slug}",
                "quantity": "", "unit": "", "nominal": (title_text if _is_named_pass(title_text) else pass_source)[:120]}

    return None


# Restriction targets need not be in the regional alias table.
_REGION_RESTRICTION = re.compile(
    r"\b(?:except(?:ing|ions?)?|excl(?:ude[ds]?|uding|usions?)?|without|not|non|no|only|"
    r"restricted|blocked|unavailable|unsupported|minus|кроме|без|не|только|исключ\w*|"
    r"недоступ\w*|огранич\w*|запрещ\w*)\b", re.I,
)


def normalize_region(value: Any) -> str | None:
    """Country, store region and wider server region are not interchangeable."""
    raw = str(value or "").strip().casefold()
    # Short codes such as ID/IN/MY/NA can occur in ordinary product text.
    # Only treat these as country/region evidence when the whole field is the code.
    exact_codes = {
        "ae": "UAE", "sg": "SINGAPORE", "id": "INDONESIA", "in": "INDIA",
        "my": "MALAYSIA", "ph": "PHILIPPINES", "th": "THAILAND", "vn": "VIETNAM",
        "jp": "JAPAN", "kr": "SOUTH_KOREA", "tw": "TAIWAN", "hk": "HONG_KONG",
        "br": "BRAZIL", "mx": "MEXICO", "gb": "UK", "ca": "CANADA", "au": "AUSTRALIA",
        "na": "NORTH_AMERICA",
    }
    if raw in exact_codes:
        return exact_codes[raw]
    text = f" {raw} "
    # Match whole regional phrases first so that e.g. Southeast Asia does not
    # also match the broader word Asia, nor MENA the Middle East alone.
    phrases = (
        (r"\b(?:south[ -]?east asia|southeast asia)\b|юго[ -]восточная азия", " sea_region "),
        (r"\bmiddle east\s*(?:and|&)\s*north africa\b|ближний восток и северная африка", " mena_region "),
        (r"\beuropean union\b|европейский союз", " eu_region "),
        (r"\b(?:north|northern) america\b|северная америка", " north_america_region "),
        (r"\bsouth america\b|южная америка", " south_america_region "),
        (r"\blatin america\b|латинская америка", " latam_region "),
        (r"\bsouth korea\b|южная корея", " south_korea_region "),
        (r"\bnorth korea\b|северная корея", " north_korea_region "),
    )
    for pattern, replacement in phrases:
        text = re.sub(pattern, replacement, text)
    # Collapse MENA and Southeast Asia first, before testing list separators.
    if (_REGION_RESTRICTION.search(text)
            or re.search(r"[/|,;&+−–—]|\s-\s|\b(?:and|or|и|или)\b", text)
            or re.search(r"\b(?:global|worldwide|eu|asia|cis|sea)-[a-z]{2,}\b", text)):
        return None
    groups = {
        "GLOBAL": (r"\bglobal\b", r"\bworldwide\b", "глобал", "весь мир"),
        "EUROPE": (r"\beurope\b", r"\beuropean\b", "европ"),
        "EU": (r"\beu\b", r"\beu_region\b", r"\bес\b"),
        "TURKEY": (r"\bturkey\b", r"\bturkiye\b", r"\btr\b", "турц"),
        "USA": (r"\busa\b", r"\bunited states\b", r"\bus\b", "сша"),
        "RUSSIA": (r"\brussia\b", r"\brussian\b", r"\bru\b", "росси", "рф"),
        "CIS": (r"\bcis\b", r"\bsng\b", "снг"),
        "ASIA": (r"\basia\b", "ази"),
        "SEA": (r"\bsea\b", r"\bsea_region\b", r"\bюва\b"),
        "MENA": (r"\bmena\b", r"\bmena_region\b"),
        "MIDDLE_EAST": (r"\bmiddle east\b", "ближн.*восток"),
        "UAE": (r"\buae\b", r"\bunited arab emirates\b", "оаэ"),
        "LATAM": (r"\blatam\b", r"\blatam_region\b"),
        "NORTH_AMERICA": (r"\bnorth_america_region\b",),
        "SOUTH_AMERICA": (r"\bsouth_america_region\b",),
        "UK": (r"\buk\b", r"\bunited kingdom\b", "великобрит"),
        "BRAZIL": (r"\bbrazil\b", "бразил"),
        "MEXICO": (r"\bmexico\b", "мексик"),
        "INDONESIA": (r"\bindonesia\b", "индонез"),
        "INDIA": (r"\bindia\b", "индия"),
        "SINGAPORE": (r"\bsingapore\b", "сингапур"),
        "MALAYSIA": (r"\bmalaysia\b", "малайз"),
        "PHILIPPINES": (r"\bphilippines\b", "филиппин"),
        "THAILAND": (r"\bthailand\b", "таиланд"),
        "VIETNAM": (r"\bvietnam\b", "вьетнам"),
        "JAPAN": (r"\bjapan\b", "япони"),
        "KOREA": (r"\bkorea\b", "корея"),
        "SOUTH_KOREA": (r"\bsouth_korea_region\b",),
        "NORTH_KOREA": (r"\bnorth_korea_region\b",),
        "TAIWAN": (r"\btaiwan\b", "тайван"),
        "HONG_KONG": (r"\bhong kong\b", "гонконг"),
        "CANADA": (r"\bcanada\b", "канад"),
        "AUSTRALIA": (r"\baustralia\b", "австрал"),
        "SAUDI_ARABIA": (r"\bsaudi arabia\b", "саудовская аравия"),
    }
    matches = [name for name, patterns in groups.items()
               if any(re.search(pattern, text) is not None for pattern in patterns)]
    return matches[0] if len(matches) == 1 else None


def _yupay_region(*rows: dict[str, Any]) -> str:
    """Resolve each structured value independently; unknown/conflicting fields are not evidence."""
    values = [row[key] for row in rows
              for key in ("region", "region_name", "region_code")
              if row.get(key) is not None and row.get(key) != ""]
    regions = {normalize_region(value) if isinstance(value, str)
               and not re.fullmatch(r"[A-Za-z]{2}(?:\s+[A-Za-z]{2})+", value.strip()) else None
               for value in values}
    # Canonical identifiers with underscores need converting back to a known phrase.
    return next(iter(regions)).replace("_", " ") if len(regions) == 1 and None not in regions else ""


def normalize_delivery(value: Any, context: str = "") -> str | None:
    text = f"{str(value or '').casefold()} {str(context or '').casefold()}".replace("-", "_")
    if "login_topup" in text or "login topup" in text or "по логину" in text:
        return "login_topup"
    if "banking_card_topup" in text:
        return "banking_card_topup"
    if "banking_card" in text or "виртуальная карта" in text:
        return "banking_card"
    if re.search(r"\besim\b", text):
        return "esim"
    if any(token in text for token in ("gift_card", "gift card", "giftcard", "подарочн")):
        return "gift_card_code"
    if ("redeem_code" in text or "redeemcode" in text
            or re.search(r"\b(code|codes|redeem|код|коды)\b", text)
            or "игровая валюта (коды)" in text):
        return "redeem_code"
    if any(token in text for token in ("direct_topup", "top_up", "topup", "player_id", "player id", "пополнен")):
        return "direct_topup"
    return None


def normalize_variant(value: Any) -> str | None:
    # Slugs such as `pubg_mobile_auto` are provider metadata too; underscores
    # otherwise prevent the word-boundary check from recognizing AUTO.
    text = str(value or "").casefold().replace("_", " ").replace("-", " ")
    if re.search(r"\b(auto|авто|автомат)\b", text):
        return "auto"
    if re.search(r"\b(fast|быстр)\b", text):
        return "fast"
    return None


def _price_and_currency(row: dict[str, Any], default_currency: str | None, *, provider=None, reference=False) -> tuple[Decimal | None, str | None]:
    raw = row.get("price")
    currency = row.get("currency") or default_currency
    if isinstance(raw, dict):
        currency = raw.get("currency") or currency
        raw = raw.get("amount", raw.get("value", raw.get("price")))
    if raw is None:
        for key in ("price_usd", "wholesale_price", "unit_price", "amount"):
            if row.get(key) is not None:
                raw = row[key]
                if key.endswith("_usd"):
                    currency = "USD"
                break
    try:
        price = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None, str(currency or "").upper() or None
    currency = str(currency or "").upper()
    if not price.is_finite() or price <= 0 or price.adjusted() > 12:
        return None, currency or None
    supported = currency in {"USD", "RUB"} or (reference and currency == "?")
    if provider == PARTNERS["gamesdrop"]:
        supported = currency in {"USD", "RUB", "EUR", "KZT"}
    elif provider == PARTNERS["gtd"]:
        supported = currency == "USDT"
    elif provider == PARTNERS["digiflazz"]:
        supported = currency == "IDR"
    elif provider == PARTNERS["reloadly"]:
        supported = bool(re.fullmatch("[A-Z]{3}", currency))
    if not supported:
        return None, currency or None
    return price, currency


def _stock(row: dict[str, Any]) -> tuple[bool, bool]:
    raw = next((row.get(key) for key in ("stock", "quantity", "available", "is_available")
                if row.get(key) is not None and row.get(key) != ""), None)
    if raw is None:
        return False, False
    if isinstance(raw, bool):
        return True, raw
    if isinstance(raw, (int, float, Decimal)):
        return True, raw > 0
    text = str(raw).casefold().strip()
    if text in {"available", "in_stock", "true", "есть", "в наличии"}:
        return True, True
    if text in {"unavailable", "out_of_stock", "false", "нет", "нет в наличии"}:
        return True, False
    try:
        return True, Decimal(text) > 0
    except InvalidOperation:
        return False, False


def _infer_yupay_delivery(required_fields: Any) -> tuple[str | None, str | None]:
    """Infer fulfilment only from exact buyer-input field identifiers."""
    if not isinstance(required_fields, list):
        return None, None
    keys: set[str] = set()
    for field in required_fields:
        if not isinstance(field, dict):
            continue
        raw = field.get("key")
        if isinstance(raw, str):
            keys.add(re.sub(r"[^a-z0-9]+", "_", raw.casefold()).strip("_"))
    credential_keys = {"password", "account_password", "account_login", "login_password",
                       "credentials", "account_credentials"}
    player_id_keys = {"player_id", "userid", "user_id", "uid", "role_id", "game_id"}
    if keys & credential_keys:
        return "login_topup", "Определено по required_fields: обязательные данные доступа к аккаунту"
    if keys & player_id_keys:
        return "direct_topup", "Определено по required_fields: ID игрока/персонажа"
    return None, None


def _catalog_freshness(raw_timestamp: Any, *, max_age_minutes: int = 30) -> tuple[bool | None, int | None]:
    if not isinstance(raw_timestamp, str) or not raw_timestamp.strip():
        return None, None
    try:
        loaded = datetime.fromisoformat(raw_timestamp.replace("Z", "+00:00"))
        if loaded.tzinfo is None:
            loaded = loaded.replace(tzinfo=timezone.utc)
        age_seconds = max(0, int((datetime.now(timezone.utc) - loaded.astimezone(timezone.utc)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None, None
    age_minutes = age_seconds // 60
    return age_minutes <= max_age_minutes, age_minutes


_TITLE_LIMIT = 180


def _candidate(out: list[dict[str, Any]], diagnostic: dict[str, int], *, provider: str,
               game_value: Any, title: Any, price_row: dict[str, Any], default_currency: str | None,
               region_text: str = "", delivery_value: Any = None, delivery_context: str = "",
               variant_text: str = "", extra_context: str = "", source_id: Any = None,
               category_text: str = "", currency_assumed: bool = False,
               sku_kind: Any = None, raw_delivery_value: Any = None,
               delivery_evidence: str = "", stock_override: tuple[bool, bool, str] | None = None,
               category_slug: str | None = None, cache_loaded_at: Any = None,
               catalog_id=None, catalog_family=None) -> None:
    game = game_value if isinstance(game_value, str) and game_value in BRANDS else normalize_game(game_value)
    if game is None or (game in MOBILE_GAMES and any(
            _OTHER_EDITION.search(_game_words(part)) for part in (title, category_text, extra_context))):
        diagnostic["other_game"] += 1
        return
    delivery_context = f"{delivery_context or ''} {category_text or ''}"
    delivery = normalize_delivery(delivery_value, delivery_context)
    identity = None if game in BRANDS else _product_identity(game, title, extra_context, delivery=delivery)
    region = normalize_region(region_text)
    # A supplier's default GLOBAL must not override an explicit exclusion in a note.
    context = f"{title} {category_text} {extra_context}"
    if game in MOBILE_GAMES and re.search(
            r"\b(?:except|excl(?:ude[ds]?|uding)?|кроме|исключ\w*|"
            r"(?:non|not|не)[ -]+(?:global|worldwide|глобал\w*)|"
            r"(?:global|worldwide|глобал\w*)\s*(?:[/|+&]|[-–—]\s+|without\b|без\b))", context, re.I):
        region = None
    if game in BRANDS:
        if not ((provider == "G2Bulk" and catalog_family == "products")
                or (provider in ("ReSellCodes", "YuPay", PARTNERS["reloadly"])
                    and catalog_family == "gift_cards")):
            return
        card = identify(game, category_text, title, price_row, region_text, provider)
        if card is None:
            return
        identity, region = card
        delivery = "gift_card_code"
        if not identity or not source_id or currency_assumed:
            identity = {"product_type": "gift_card", "product_key": f"opaque:{provider}:{source_id}",
                        "unit": "", "quantity": "", "nominal": title}
    if provider == PARTNERS["reloadly"] and game not in BRANDS:
        face = price_row["face_currency"].lower()
        quantity = title.split()[0]
        identity = {"product_type": "gift_card", "product_key": f"gift_card:{face}:{quantity}",
                    "unit": face, "quantity": quantity, "nominal": title}
    if identity is None and provider in (PARTNERS["topix"], PARTNERS["digiflazz"]):
        # Show opaque vendor denominations, never join them to other providers by number.
        identity = {"product_type": "unknown", "product_key": f"opaque:{provider}:{source_id}",
                    "unit": "", "quantity": "", "nominal": title}
    if identity is None:
        diagnostic["unparsed_denomination"] += 1
        if len(diagnostic.setdefault("unparsed_samples", [])) < 12:
            diagnostic["unparsed_samples"].append(str(title or source_id or "—")[:120])
        return
    price, currency = _price_and_currency(price_row, default_currency, provider=provider,
                                          reference=game in BRANDS and currency_assumed)
    if price is None or currency is None:
        diagnostic["invalid_price"] += 1
        if not currency:
            diagnostic["missing_currency"] += 1
        return
    stock_known, available = _stock(price_row)
    if provider == "YuPay" and isinstance(price_row.get("in_stock"), bool):
        advertised = price_row["in_stock"]
        # A numeric zero or an explicit negative indication outranks an optimistic flag.
        stock_known, available = True, advertised and (
            available or (not stock_known and price_row.get("stock") is None))
    raw_stock = next((price_row.get(key) for key in ("stock", "quantity", "available", "is_available", "in_stock")
                      if price_row.get(key) is not None and price_row.get(key) != ""), None)
    stock_value = str(raw_stock)[:48] if isinstance(raw_stock, (str, int, float, bool)) else ""
    stock_mode = "reported" if stock_known else "unknown"
    if stock_override is not None:
        stock_known, available, stock_value = stock_override
        stock_mode = "on_demand" if stock_value == "по запросу" else "inferred"
    cache_fresh, cache_age_minutes = _catalog_freshness(cache_loaded_at)
    out.append({
        "provider": provider, "game": game, **identity,
        "platform": str(price_row.get("platform") or price_row.get("platformCode") or "").strip().lower() or None,
        "title": str(title or "")[:_TITLE_LIMIT], "price": format(price, "f"), "currency": currency,
        "region": region, "delivery": delivery,
        "raw_delivery": str((delivery_value if raw_delivery_value is None else raw_delivery_value) or "")[:80],
        "delivery_evidence": str(delivery_evidence or "")[:120],
        "sku_kind": str(sku_kind or "")[:40],
        "variant": normalize_variant(variant_text), "stock_known": stock_known,
        "available": available, "stock_value": stock_value, "stock_mode": stock_mode,
        "category": str(category_text or "")[:160], "category_slug": str(category_slug or "")[:80],
        "currency_assumed": bool(currency_assumed),
        "cache_fresh": cache_fresh, "cache_age_minutes": cache_age_minutes,
        "cache_loaded_at": str(cache_loaded_at or "")[:64],
        "updated_at": _first_text(price_row, "updated_at", "updatedAt", "last_updated")[:64],
        "source_id": str(source_id or "")[:120],
        "catalog_id": catalog_id, "catalog_family": catalog_family,
    })
    diagnostic["candidates"] += 1


def _metadata_conflict(left: dict[str, Any], right: dict[str, Any]) -> bool:
    for field in ("region", "delivery", "variant", "platform"):
        a, b = left.get(field), right.get(field)
        if a is not None and b is not None and a != b:
            return True
    return False


def _pair_reasons(left: dict[str, Any], right: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    for field, label in (("region", "регион"), ("delivery", "способ выдачи"), ("variant", "режим Auto/Fast")):
        if left.get(field) is None or right.get(field) is None:
            reasons.append(f"{label} не подтверждён у обоих поставщиков")
    for offer in (left, right):
        if not offer["stock_known"]:
            reasons.append(f"{offer['provider']}: API не передаёт остаток")
        elif not offer["available"]:
            reasons.append(f"{offer['provider']}: товара нет в наличии")
    return reasons


_SUPPORTED_PLATFORMS = {"mobile", "android", "ios", "pc", "steam", "xbox", "playstation", "switch"}


def _same_platform(offers):
    platforms = {row.get("platform") for row in offers}
    if offers and all(row.get("game") in BRANDS for row in offers):
        return len(platforms) == 1  # Fixed platform vouchers need no device type.
    return len(platforms) == 1 and platforms <= _SUPPORTED_PLATFORMS


def _route_metadata_eligible(row):
    return (bool(row.get("region") and row.get("delivery"))
            and (row.get("game") in BRANDS or row.get("platform") in _SUPPORTED_PLATFORMS)
            and not row.get("preview") and not row.get("currency_assumed")
            and row.get("stock_mode") != "on_demand"
            and row.get("country_compatibility") != "blocked"
            and (not row.get("activation_country") or row.get("country_compatibility") == "allowed"))


def _comparison_eligible(row):
    return (_route_metadata_eligible(row)
            and row.get("stock_known") is True and row.get("available") is True
            and row.get("cache_fresh") is True and not row.get("cache_refresh_failed"))


def _group_reasons(offers: list[dict[str, Any]]) -> list[str]:
    """Explain which catalogue attributes prevent a safe price comparison."""
    reasons: list[str] = []
    if not _same_platform(offers):
        reasons.append("платформа не подтверждена у всех поставщиков")
    if any(row.get("partner") for row in offers):
        for row in offers:
            if row["provider"] in (PARTNERS["shop2topup"], PARTNERS["gamesdrop"]) and row.get("reason"):
                reasons.append(row["provider"] + " — " + row["reason"])
        if any(row.get("preview") and (row["provider"] != PARTNERS["shop2topup"] or not row.get("reason"))
               for row in offers):
            reasons.append("условия или время цены API не подтверждены")
    for field, label in (("region", "регион"), ("delivery", "способ выдачи")):
        values = [offer.get(field) for offer in offers]
        if any(value is None for value in values):
            reasons.append(f"{label} не подтверждён у всех поставщиков")
        elif len(set(values)) > 1:
            reasons.append(f"{label} различается у поставщиков")
    variants = [offer.get("variant") for offer in offers]
    if any(value is not None for value in variants):
        if any(value is None for value in variants):
            reasons.append("режим Auto/Fast не подтверждён у всех поставщиков")
        elif len(set(variants)) > 1:
            reasons.append("режим Auto/Fast различается у поставщиков")
    for offer in offers:
        if offer.get("preview") and not offer.get("partner"):
            reasons.append(f"{offer['provider']}: предложение справочное")
        if offer.get("stock_mode") == "on_demand":
            reasons.append(f"{offer['provider']}: доступность требует подтверждения")
        if (offer.get("country_compatibility") == "blocked"
                or offer.get("activation_country") and offer.get("country_compatibility") != "allowed"):
            reasons.append(f"{offer['provider']}: страна активации не подтверждена")
        if offer.get("cache_refresh_failed") is True:
            reasons.append(f"{offer['provider']}: обновление не удалось; цена справочная")
        elif offer.get("cache_fresh") is False:
            reasons.append(f"{offer['provider']}: снимок цен старше 30 минут, обнови каталог")
        elif offer.get("cache_fresh") is None:
            reasons.append(f"{offer['provider']}: время загрузки каталога неизвестно")
        if offer.get("currency_assumed"):
            reasons.append(f"{offer['provider']}: валюта цены задана вручную")
        if not offer["stock_known"]:
            reasons.append(f"{offer['provider']}: API не передаёт остаток")
        elif not offer["available"]:
            reasons.append(f"{offer['provider']}: товара нет в наличии")
    return list(dict.fromkeys(reasons))


def _identity_confirmed(offers: list[dict[str, Any]]) -> bool:
    """Require identical, explicit region and fulfilment; Auto/Fast if specified."""
    if len(offers) < 2:
        return False
    if not _same_platform(offers) or any(not _route_metadata_eligible(row) for row in offers):
        return False
    for field in ("region", "delivery"):
        values = [offer.get(field) for offer in offers]
        if any(value is None for value in values) or len(set(values)) != 1:
            return False
    variants = [offer.get("variant") for offer in offers]
    if any(value is not None for value in variants):
        if any(value is None for value in variants) or len(set(variants)) != 1:
            return False
    return True


def _metadata_specificity(offer: dict[str, Any]) -> int:
    return sum(offer.get(field) is not None for field in ("region", "delivery", "variant", "platform"))


def _metadata_similarity(left: dict[str, Any], right: dict[str, Any]) -> int:
    return sum(left.get(field) is not None and left.get(field) == right.get(field)
               for field in ("region", "delivery", "variant", "platform"))


def _g2bulk_topup(row):
    return row.get("provider") == "G2Bulk" and row.get("catalog_family") == "topups"


def _g2bulk_topup_id(code, name):
    """Keep the full exact route even when the display title is truncated."""
    if (not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", code)
            or not isinstance(name, str) or not name.strip() or not name.isprintable()):
        return ""
    route = json.dumps([code, name], ensure_ascii=True, separators=(",", ":"))
    return "topup:" + hashlib.sha256(route.encode()).hexdigest()


def _g2bulk_comparison_routes(offers):
    """Select a peer per equivalent route set without removing catalog rows."""
    best = {}
    for row in offers:
        if not _g2bulk_topup(row) or not row.get("topup_info"):
            yield row
            continue
        if (not row.get("region") or row.get("delivery") != "direct_topup"
                or not row.get("currency") or row.get("currency_assumed")
                or row.get("preview") or row.get("cache_fresh") is not True
                or not row.get("stock_known") or not row.get("available")):
            yield row
            continue
        info = row["topup_info"]
        key = (row["region"], row["delivery"], row.get("variant"), row.get("platform"),
               row["currency"], tuple(sorted(info["fields"])), info["notes"])
        current = best.get(key)
        if current is None or (Decimal(row["price"]), row["source_id"]) < (
                Decimal(current["price"]), current["source_id"]):
            best[key] = row
    yield from best.values()


def _build_pairs(candidates: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
    """Build one comparison row per compatible SKU cluster, supporting 2+ providers.

    Known metadata conflicts never get merged. Missing metadata may be grouped as a
    candidate, but such a group is never price-ranked. A comparable group requires an
    explicit matching region and fulfilment method; Auto/Fast must match when present.
    Duplicate offers for the same provider and variant usually keep the lower
    price. G2Bulk game routes remain separate even at the same denomination.
    """
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for offer in candidates:
        grouped.setdefault((offer["game"], offer["product_key"]), []).append(offer)

    pairs: list[dict[str, Any]] = []
    single_source_groups = 0
    incompatible_pairs = 0
    for (game, product_key), offers in grouped.items():
        identity = offers[0]
        quantity, unit = identity.get("quantity", ""), identity.get("unit", "")
        providers = {offer["provider"] for offer in offers}
        if len(providers) < 2:
            single_source_groups += 1
            continue

        clusters: list[list[dict[str, Any]]] = []
        ordered = sorted(_g2bulk_comparison_routes(offers), key=lambda row: (
            -_metadata_specificity(row), row["provider"], row["region"] or "",
            row["delivery"] or "", row["variant"] or "", row["title"],
            row.get("source_id", "") if _g2bulk_topup(row) else "",
        ))
        for offer in ordered:
            compatible: list[tuple[int, int, list[dict[str, Any]]]] = []
            duplicate_cluster: list[dict[str, Any]] | None = None
            for cluster in clusters:
                if any(_metadata_conflict(offer, existing) for existing in cluster):
                    continue
                same_provider = next((existing for existing in cluster
                                      if existing["provider"] == offer["provider"]), None)
                if same_provider is not None:
                    # Matching denominations do not make two G2Bulk routes interchangeable.
                    if _g2bulk_topup(offer) or _g2bulk_topup(same_provider):
                        continue
                    same_variant = all(same_provider.get(field) == offer.get(field)
                                       for field in ("region", "delivery", "variant", "platform"))
                    explicit_service_match = (
                        same_provider.get("region") is not None
                        and offer.get("region") is not None
                        and same_provider.get("delivery") is not None
                        and offer.get("delivery") is not None
                    )
                    if (same_variant and explicit_service_match
                            and same_provider.get("currency") == offer.get("currency")
                            and same_provider.get("category_slug") == offer.get("category_slug")):
                        duplicate_cluster = cluster
                    continue
                compatible.append((
                    sum(_metadata_similarity(offer, existing) for existing in cluster),
                    -len(cluster), cluster,
                ))
            if duplicate_cluster is not None:
                existing = next(row for row in duplicate_cluster if row["provider"] == offer["provider"])
                if (not _comparison_eligible(offer), not _route_metadata_eligible(offer), Decimal(offer["price"])) < (
                        not _comparison_eligible(existing), not _route_metadata_eligible(existing), Decimal(existing["price"])):
                    duplicate_cluster[duplicate_cluster.index(existing)] = offer
                continue
            if compatible:
                compatible.sort(key=lambda item: (item[0], item[1]), reverse=True)
                # An offer with missing region/delivery may fit several distinct
                # clusters equally well. Never attach it arbitrarily to one region
                # or fulfillment method: keep it standalone and show it as unmatched.
                best_score = compatible[0][0]
                equally_good = [item for item in compatible if item[0] == best_score]
                if len(equally_good) == 1:
                    equally_good[0][2].append(offer)
                else:
                    clusters.append([offer])
            else:
                clusters.append([offer])

        sku_has_pair = False
        for cluster in clusters:
            cluster_providers = {offer["provider"] for offer in cluster}
            if len(cluster_providers) < 2:
                continue
            # Incomplete new sources must not suppress an existing confirmed comparison.
            # They remain visible with prices under unmatched offers.
            if any(row.get("partner") for row in cluster):
                eligible = [row for row in cluster if _comparison_eligible(row)]
                legacy = [row for row in cluster if not row.get("partner")]
                for subset in (eligible, legacy):
                    if _identity_confirmed(subset) and not _group_reasons(subset):
                        cluster = subset
                        break
            sku_has_pair = True
            reasons = _group_reasons(cluster)
            identity_confirmed = _identity_confirmed(cluster)
            sorted_offers = sorted(cluster, key=lambda item: (item["provider"], item["title"]))
            pairs.append({
                "game": game, "quantity": quantity, "unit": unit,
                "product_type": identity.get("product_type", "currency"),
                "product_key": product_key,
                "nominal": identity.get("nominal") or f"{quantity} {unit}",
                "region": sorted({row.get("region") for row in cluster if row.get("region")})[0]
                    if all(row.get("region") is not None for row in cluster)
                    and len({row.get("region") for row in cluster}) == 1 else None,
                "delivery": sorted({row.get("delivery") for row in cluster if row.get("delivery")})[0]
                    if all(row.get("delivery") is not None for row in cluster)
                    and len({row.get("delivery") for row in cluster}) == 1 else None,
                "offers": sorted_offers,
                "prices_fresh": all(row.get("cache_fresh") is True for row in cluster),
                "identity_confirmed": identity_confirmed,
                "confirmed": identity_confirmed and not reasons,
                "reasons": reasons,
            })

        if not sku_has_pair:
            single_source_groups += 1
        for index, left in enumerate(offers):
            for right in offers[index + 1:]:
                if left["provider"] != right["provider"] and _metadata_conflict(left, right):
                    incompatible_pairs += 1

    pairs.sort(key=lambda row: (not row["confirmed"], row["game"], row["product_type"],
                                Decimal(row["quantity"]) if row.get("quantity") else Decimal("0"),
                                row["nominal"].casefold(), tuple(offer["provider"] for offer in row["offers"])))
    return pairs, single_source_groups, incompatible_pairs


def _shop_preview(row):
    fields = row.get("required_fields")
    note = row.get("region_note")
    reasons = ["Сверьте ограничения региона" if note else "Регион не подтверждён"]
    if fields is None:
        reasons.append("требования не получены")
    elif fields:
        labels = {"server": "сервер", "server_id": "ID сервера", "player_id": "ID игрока", "zone_id": "ID зоны"}
        required = ", ".join(labels.get(key, key) for key in fields)
        reasons.append(("нужен " if len(fields) == 1 else "нужны ") + required)
    return dict(category_id=row.get("category_id"), region_note=note, required_fields=fields,
                reason=" · ".join(reasons), preview=True)


def _partner_offers(candidates, diag, provider, cache, game):
    payload = cache.get("payload", {})
    if payload.get("game") != game:
        return
    for row in payload.get("rows", []):
        if game in BRANDS:
            if provider != PARTNERS["reloadly"] or brand_of(row["game"]) != game:
                continue
        elif normalize_game(row["game"]) != game:
            continue
        diag["raw_offers"] += 1
        # Keep unknown delivery unknown, even when category text looks like a code.
        before = len(candidates)
        _candidate(candidates, diag, provider=provider, game_value=game, title=row["title"],
                   price_row=row, default_currency=None, region_text=row["region"],
                   delivery_value=row["delivery"], source_id=row["source_id"],
                   category_text=row["game"] if game in BRANDS else "",
                   catalog_family="gift_cards" if game in BRANDS else None,
                   cache_loaded_at=cache.get("last_success_at"))
        if len(candidates) == before:
            continue
        offer = candidates[-1]
        observed = row.get("observed")
        expires = row.get("expires")
        preview = (row.get("preview") or cache.get("sync_status") != "ok"
                   or row["game"].casefold() != game.casefold()
                   or not re.fullmatch(r"[1-9][0-9]*\s*(?:uc|diamonds?|robux|genesis crystals?|usd)",
                                       row["title"], re.I)
                   or row["region"].upper() not in {"GLOBAL", "EUROPE", "TURKEY", "USA", "RUSSIA",
                                                    "CIS", "ASIA", "MENA", "TR", "US", "RU"})
        if provider in ("GamesDrop", "SHOP2TOPUP"):
            try:
                now = datetime.now(timezone.utc)
                age = (now - datetime.fromisoformat(observed)).total_seconds()
                if not 0 <= age <= 1800 or (expires and datetime.fromisoformat(expires) <= now):
                    preview = True
            except (TypeError, ValueError, OverflowError):
                preview = True
        if provider == PARTNERS["reloadly"]:
            if game not in BRANDS:
                # ISO country codes are not interchangeable with wider regional groups.
                offer["region"] = row["region"] or None
            elif row["region"] == "GLOBAL" or offer["region"] != row["region"]:
                # No country-specific identity when the API and product label
                # do not establish the same country.
                offer.update(product_key=f"opaque:{provider}:{row['source_id']}",
                             region=None, quantity="", unit="", nominal=row["title"])
        if provider == PARTNERS["gamesdrop"]:
            cost_status = row.get("gamesdrop_cost_status")
            if cost_status != "same_currency":
                preview = True
                offer["reason"] = {
                    "wallet_fx": "Валюта баланса отличается: итоговое списание зависит от конвертации",
                    "wallet_profile": "Профиль расчётов в котировке не совпадает с балансом",
                }.get(cost_status, "Валюта и режим баланса не подтверждены; обновите каталог")
        if provider == PARTNERS["gamesdrop"] and row.get("activation_country"):
            country = row.get("activation_country")
            compatibility = row.get("country_compatibility")
            if isinstance(country, str) and re.fullmatch("[A-Z]{2}", country):
                offer.update(activation_country=country,
                             country_compatibility=compatibility if compatibility in ("allowed", "blocked") else "unverified")
                preview = preview or compatibility != "allowed" or country != payload.get("activation_country")
            else:
                preview = True
        elif provider == PARTNERS["gamesdrop"] and payload.get("activation_country"):
            preview = True
        if provider == PARTNERS["shop2topup"]:
            preview = True
            offer.update(_shop_preview(row))
        offer.update(partner=True, supplier_type=row.get("supplier_type"), preview=bool(preview),
                     category=row["game"], basis=row.get("basis"),
                     updated_at=observed or "", expires_at=expires or "")


def _yupay_platform_vouchers(candidates, diag, brand, selected_game, cache):
    """Only documented fixed voucher prices in the cached catalogue.

    v1 does not guarantee a country field. Names alone stay reference-only;
    never infer a precise region from the currency or account login.
    """
    brand_name = _first_text(brand, "name", "slug")
    if (brand.get("category_slug") != "gift-cards" or brand_of(brand_name) != selected_game
            or CARD_EXCLUDED.search(brand_name.upper())):
        return
    products = brand.get("products", [])
    for product in products if isinstance(products, list) else []:
        if not isinstance(product, dict):
            continue
        product_name = _first_text(product, "name", "slug")
        if (CARD_EXCLUDED.search(product_name.upper().replace("-", " "))
                or brand_of(product_name) not in (None, selected_game)
                or product.get("required_fields")
                or any(row.get(field) and normalize_delivery(row[field]) not in ("redeem_code", "gift_card_code")
                       for row in (brand, product) for field in ("delivery_type", "fulfillment_type"))):
            continue
        diag["categories"] += 1
        skus = product.get("skus", [])
        if isinstance(skus, list) and skus:
            diag["offer_categories"] += 1
        for sku in skus if isinstance(skus, list) else []:
            if not isinstance(sku, dict):
                continue
            diag["raw_offers"] += 1
            if sku.get("kind") != "fixed":
                diag["variable_price_skus"] += 1
                continue
            title = _first_text(sku, "name")
            source = sku.get("sku_id")
            price = sku.get("price_usd")
            if (not is_uuid(source) or not title or not isinstance(price, str)
                    or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", price)):
                continue
            fields = ("region", "region_name", "region_code", "country", "country_code")
            region = " ".join(str(row[key]) for row in (brand, product, sku)
                              for key in fields if isinstance(row.get(key), str) and row[key].strip())
            countries = {CARD_COUNTRY[match] for match in CARD_REGION.findall(region.upper())}
            names = {CARD_COUNTRY[match] for match in
                     CARD_REGION.findall(f"{brand_name} {product_name} {title}".upper())}
            stock = sku.get("stock")
            row = {**sku, "price": price, "currency": "USD",
                   "stock": stock if type(stock) is int and stock >= 0 else None}
            before = len(candidates)
            _candidate(candidates, diag, provider="YuPay", game_value=selected_game,
                       title=title, price_row=row, default_currency="USD", region_text=region,
                       delivery_value="gift_card_code", source_id=source, category_text=brand_name,
                       catalog_id=product.get("product_id"), catalog_family="gift_cards",
                       category_slug="gift-cards", sku_kind="fixed",
                       delivery_evidence="Поле category_slug API", cache_loaded_at=cache.get("last_success_at"))
            if len(candidates) == before:
                continue
            offer = candidates[-1]
            offer["category"] = f"{brand_name} · {product_name}"[:160]
            # The SKU is authoritative for denomination. A product-level amount
            # must not contradict it, nor a country embedded in any name.
            product_identity = identify(selected_game, brand_name, product_name, row, region, "YuPay")
            conflict = bool(product_identity and product_identity[0]
                            and product_identity[0]["product_key"] != offer["product_key"])
            if re.search(r"\d", product_name) and (not product_identity or not product_identity[0]):
                conflict = True
            if (len(countries) != 1 or names - countries or offer["region"] not in countries
                    or product.get("required_fields") != [] or conflict
                    or type(stock) is not int or stock <= 0):
                offer.update(product_key=f"opaque:YuPay:{source}", quantity="", unit="", nominal=title,
                             region=None, preview=True)


def compare_cached_provider_catalogs(ctx: UserContext, selected_game: str,
                                     g2bulk_currency_override: str | None = None) -> dict[str, Any]:
    """Compare cached user-scoped catalogs; optional G2Bulk currency is an explicit UI assumption."""
    if selected_game not in SUPPORTED_GAMES:
        raise ValueError("Неизвестная игра для сравнения поставщиков.")
    currency_override = str(g2bulk_currency_override or "").strip().upper() or None
    if currency_override not in {None, "USD", "RUB"}:
        raise ValueError("Для G2Bulk можно выбрать только USD или RUB.")
    candidates: list[dict[str, Any]] = []
    stats: dict[str, dict[str, Any]] = {}
    diagnostic_fields = ("categories", "offer_categories", "raw_offers", "candidates",
                         "unparsed_denomination", "invalid_price", "other_game", "missing_currency",
                         "currency_assumed", "variable_price_skus")
    diagnostics = {provider: {key: 0 for key in diagnostic_fields}
                   for provider in ("ReSellCodes", "FoxReload", "YuPay", "G2Bulk")}
    provider_cache_keys = {
        "ReSellCodes": "resellcodes_rest", "FoxReload": "foxreload_rest", "YuPay": "yupay_reseller",
        "G2Bulk": "g2bulk_public",
    }

    rsc_before = ctx.scope.get_plugin_connection("resellcodes_rest") or {}
    rsc_cache = ctx.scope.get_provider_catalog_cache("resellcodes_rest") or {}
    cached = rsc_cache if rsc_cache.get("credential_verified") is True else {}
    payload = cached.get("payload") if isinstance(cached.get("payload"), dict) else {}
    diag = diagnostics["ReSellCodes"]
    categories_map = payload.get("categories_by_game") if isinstance(payload.get("categories_by_game"), dict) else {}
    offers_map = payload.get("offers_by_category") if isinstance(payload.get("offers_by_category"), dict) else {}
    for entry in categories_map.values():
        if not isinstance(entry, dict):
            continue
        categories = entry.get("categories", [])
        for category in categories if isinstance(categories, list) else []:
            if not isinstance(category, dict):
                continue
            game_value = category.get("game") or category.get("brand")
            if (game_value if selected_game in BRANDS else normalize_game(game_value)) != selected_game:
                continue
            diag["categories"] += 1
            category_id = str(category.get("category_id") or "")
            family = "gift_cards" if category.get("fulfillment_type") == "gift_card_code" else "topups"
            offer_entry = offers_map.get(f"{family}:{category_id}")
            offer_data = offer_entry.get("data") if isinstance(offer_entry, dict) else None
            offers = offer_data.get("offers", []) if isinstance(offer_data, dict) else []
            if isinstance(offer_data, dict):
                diag["offer_categories"] += 1
            category_region = category.get("region")
            if not category_region and family == "topups":
                # ReSellCodes documents GLOBAL as the default region for game top-up
                # subcategories when the API omits region.
                category_region = "GLOBAL"
            category_context = " ".join(str(value) for value in (
                category.get("name"), category.get("note"), category_region,
                category.get("variant"), category.get("category_id")
            ) if value)
            category_region = category_region or category.get("region_name")
            if not category_region and family == "gift_cards" and selected_game not in BRANDS:
                category_region = category_context
            for offer in offers if isinstance(offers, list) else []:
                if not isinstance(offer, dict):
                    continue
                diag["raw_offers"] += 1
                _candidate(candidates, diag, provider="ReSellCodes", game_value=game_value,
                           title=_first_text(offer, "name", "title", "offer_name", "offer_id"),
                           price_row=offer, default_currency="USD", region_text=category_region,
                           delivery_value=category.get("fulfillment_type"), delivery_context=category_context,
                           variant_text=category.get("variant") or category_context,
                           extra_context=category_context, source_id=offer.get("offer_id"),
                           catalog_id=category_id, catalog_family=family,
                           category_text=category.get("name") or category.get("category_id"),
                           cache_loaded_at=(offer_entry.get("loaded_at") if isinstance(offer_entry, dict) else None)
                           or (None if selected_game in BRANDS else cached.get("last_success_at")))
    # Compatibility with the previous full-catalog snapshot format used before lazy category loading.
    legacy_offers = payload.get("offers")
    if diag["raw_offers"] == 0 and isinstance(legacy_offers, list):
        legacy_categories = payload.get("categories") if isinstance(payload.get("categories"), list) else []
        category_by_id = {str(row.get("category_id")): row for row in legacy_categories
                          if isinstance(row, dict) and row.get("category_id") is not None}
        diag["categories"] += sum(
            1 for row in legacy_categories if isinstance(row, dict)
            and normalize_game(row.get("game") or row.get("brand")) == selected_game
        )
        for offer in legacy_offers:
            if not isinstance(offer, dict):
                continue
            category = category_by_id.get(str(offer.get("category_id")), {})
            game_value = offer.get("game") or category.get("game") or offer.get("brand") or category.get("brand")
            if normalize_game(game_value) != selected_game:
                continue
            diag["raw_offers"] += 1
            legacy_fulfillment = offer.get("fulfillment_type") or category.get("fulfillment_type")
            legacy_region = offer.get("region") or category.get("region")
            if not legacy_region and legacy_fulfillment == "direct_topup":
                legacy_region = "GLOBAL"
            context = " ".join(str(value) for value in (
                offer.get("category_name"), category.get("name"), legacy_region,
                offer.get("variant"), category.get("variant")
            ) if value)
            _candidate(candidates, diag, provider="ReSellCodes", game_value=game_value,
                       title=_first_text(offer, "name", "title", "offer_name", "offer_id"),
                       price_row=offer, default_currency="USD", region_text=legacy_region,
                       delivery_value=legacy_fulfillment,
                       delivery_context=context, variant_text=offer.get("variant") or category.get("variant") or context,
                       extra_context=context, source_id=offer.get("offer_id"),
                       category_text=category.get("name") or category.get("category_id"),
                       cache_loaded_at=cached.get("last_success_at"))

    fox_before = ctx.scope.get_plugin_connection("foxreload_rest") or {}
    fox_cache = ctx.scope.get_provider_catalog_cache("foxreload_rest") or {}
    cached = fox_cache if fox_cache.get("credential_verified") is True else {}
    payload = cached.get("payload") if isinstance(cached.get("payload"), dict) else {}
    diag = diagnostics["FoxReload"]
    categories_map = payload.get("categories_by_game") if isinstance(payload.get("categories_by_game"), dict) else {}
    products_map = payload.get("products_by_category") if isinstance(payload.get("products_by_category"), dict) else {}
    category_lookup: dict[str, dict[str, Any]] = {}
    for game_entry in categories_map.values():
        if not isinstance(game_entry, dict):
            continue
        categories = game_entry.get("categories", [])
        for category in categories if isinstance(categories, list) else []:
            if isinstance(category, dict) and category.get("id") is not None:
                category_lookup[str(category["id"])] = category
                if normalize_game(category.get("game")) == selected_game:
                    diag["categories"] += 1
    for category_id, product_entry in products_map.items():
        if not isinstance(product_entry, dict):
            continue
        data = product_entry.get("data") if isinstance(product_entry.get("data"), dict) else {}
        category = category_lookup.get(str(category_id))
        if category is None:
            category = data.get("category") if isinstance(data.get("category"), dict) else {}
        game_value = category.get("game") or data.get("game")
        if normalize_game(game_value) != selected_game:
            continue
        diag["offer_categories"] += 1
        data_category = data.get("category") if isinstance(data.get("category"), dict) else {}
        category_name = str(category.get("name") or data_category.get("name") or "")
        products = data.get("products", [])
        for product in products if isinstance(products, list) else []:
            if not isinstance(product, dict):
                continue
            diag["raw_offers"] += 1
            attrs = product.get("attributes") if isinstance(product.get("attributes"), dict) else {}
            region_attrs = [str(value) for key, value in attrs.items()
                            if str(key).casefold() in {"region", "region_name", "region_code", "country", "country_code"}
                            and isinstance(value, (str, int, float))]
            attr_text = " ".join(f"{key} {value}" for key, value in attrs.items())
            product_category_id = product.get("categoryId") or product.get("category_id")
            product_category = category_lookup.get(str(product_category_id)) if product_category_id is not None else None
            product_category = product_category or {}
            category_path = product.get("_pa_category_path") or product_category.get("path") or product.get("_pa_category") or category_name
            category_tags = product.get("_pa_category_tags") if isinstance(product.get("_pa_category_tags"), list) else product_category.get("tags", [])
            tag_text = " ".join(str(tag) for tag in category_tags if isinstance(tag, (str, int, float)))
            region_context = " ".join(str(value) for value in (
                category_path, product.get("_pa_region"), product_category.get("region"),
                product.get("region"), *region_attrs, tag_text
            ) if value)
            context = " ".join(str(value) for value in (category_path, tag_text, attr_text) if value)
            title = " ".join(str(value) for value in (
                _first_text(product, "name", "title", "product_name", "sku_name"),
                _first_text(product, "description"),
            ) if value)
            _candidate(candidates, diag, provider="FoxReload", game_value=game_value, title=title,
                       price_row=product, default_currency=data.get("currency") or product.get("currency") or "RUB",
                       region_text=region_context, delivery_value=product.get("deliveryType") or product.get("delivery_type"),
                       delivery_context=context, variant_text=context, extra_context=context,
                       source_id=product.get("id") or product.get("slug"),
                       category_text=category_path, catalog_id=category_id,
                       cache_loaded_at=product_entry.get("loaded_at") or cached.get("last_success_at"))
    # Compatibility with the legacy flat FoxReload catalogue cached by earlier releases.
    legacy_products = payload.get("products")
    if diag["raw_offers"] == 0 and isinstance(legacy_products, list):
        matched_categories = payload.get("matched_categories") if isinstance(payload.get("matched_categories"), list) else []
        matched_by_id = {str(row.get("id")): row for row in matched_categories
                         if isinstance(row, dict) and row.get("id") is not None}
        diag["categories"] += sum(
            1 for row in matched_categories if isinstance(row, dict)
            and normalize_game(row.get("game")) == selected_game
        )
        for product in legacy_products:
            if not isinstance(product, dict):
                continue
            category = matched_by_id.get(str(product.get("category_id")), {})
            game_value = product.get("_pa_game") or category.get("game")
            if normalize_game(game_value) != selected_game:
                continue
            diag["raw_offers"] += 1
            context = " ".join(str(value) for value in (
                product.get("_pa_category"), category.get("name"), product.get("region")
            ) if value)
            _candidate(candidates, diag, provider="FoxReload", game_value=game_value,
                       title=" ".join(str(value) for value in (
                           _first_text(product, "name", "title", "product_name", "sku_name"),
                           _first_text(product, "description")) if value),
                       price_row=product, default_currency=product.get("currency") or payload.get("currency") or "RUB",
                       region_text=context, delivery_value=product.get("deliveryType") or product.get("delivery_type"),
                       delivery_context=context, variant_text=context, extra_context=context,
                       source_id=product.get("id") or product.get("slug"),
                       category_text=product.get("_pa_category") or category.get("name"),
                       cache_loaded_at=cached.get("last_success_at"))

    from modules.yupay_catalog import game_cache_key
    yupay_before = ctx.scope.get_plugin_connection("yupay_reseller") or {}
    cached_v2 = ctx.scope.get_provider_catalog_cache(game_cache_key(selected_game)) or {}
    cached = cached_v2 if cached_v2.get("last_success_at") else (ctx.scope.get_provider_catalog_cache("yupay_reseller") or {})
    payload = cached.get("payload") if isinstance(cached.get("payload"), dict) else {}
    yupay_cache = cached
    diag = diagnostics["YuPay"]
    if payload.get("catalog_schema_version") == 2:
        diag.update(complete=payload["complete"], partial=payload["partial"],
                    brands_loaded=payload["done"], brands_total=payload["total"])
    brands = payload.get("brands", [])
    for brand in brands if isinstance(brands, list) else []:
        if not isinstance(brand, dict):
            continue
        if selected_game in BRANDS:
            before_brand = len(candidates)
            _yupay_platform_vouchers(candidates, diag, brand, selected_game, {**cached, "last_success_at": None if brand.get("last_refresh_failed") else brand.get("loaded_at")} if payload.get("catalog_schema_version") == 2 else cached)
            if brand.get("last_refresh_failed"):
                for offer in candidates[before_brand:]:
                    offer.update(cache_fresh=False, preview=True, cache_refresh_failed=True)
            continue
        brand_text = " ".join(str(value) for value in (brand.get("name"), brand.get("slug")) if value)
        for product in brand.get("products", []) if isinstance(brand.get("products"), list) else []:
            if not isinstance(product, dict):
                continue
            product_text = " ".join(str(value) for value in (product.get("name"), product.get("slug")) if value)
            game_value = normalize_game(brand_text) and brand_text or normalize_game(f"{brand_text} {product_text}") and f"{brand_text} {product_text}"
            robux_alias = (
                not game_value and selected_game == "Roblox"
                and payload.get("catalog_schema_version") == 2
                and brand.get("section") == "vouchers"
                and brand.get("category_slug") == "gift-cards"
                and re.fullmatch(r"robux(?:-[a-z0-9]{1,16}){0,4}", str(brand.get("slug") or ""))
                and re.match(r"^robux\b", str(brand.get("name") or ""), re.I)
            )
            if robux_alias:
                game_value = "Roblox"
            if normalize_game(game_value) != selected_game:
                continue
            diag["categories"] += 1
            skus = product.get("skus", [])
            if isinstance(skus, list) and skus:
                diag["offer_categories"] += 1
            for sku in skus if isinstance(skus, list) else []:
                if not isinstance(sku, dict):
                    continue
                diag["raw_offers"] += 1
                if str(sku.get("kind") or "").casefold() in {"unit", "amount"}:
                    # unit/amount rows expose a rate, not the final SKU total.
                    # No arbitrary quantity/amount is assumed for comparison.
                    diag["variable_price_skus"] += 1
                    if len(diag.setdefault("unparsed_samples", [])) < 12:
                        diag["unparsed_samples"].append(
                            f"{sku.get('name') or sku.get('sku_code') or 'YuPay SKU'} — итог зависит от количества/суммы"
                        )
                    continue
                # YuPay category_slug documents the delivery channel. SKU kind is
                # only a pricing model and must never be interpreted as fulfilment.
                category_slug = str(product.get("category_slug") or brand.get("category_slug")
                                    or sku.get("category_slug") or "").casefold().strip()
                raw_explicit_delivery = (sku.get("delivery_type") or sku.get("fulfillment_type")
                                         or product.get("delivery_type") or product.get("fulfillment_type")
                                         or brand.get("delivery_type") or brand.get("fulfillment_type"))
                explicit_delivery = raw_explicit_delivery
                if not explicit_delivery and category_slug == "top-ups":
                    explicit_delivery = "direct_topup"
                elif not explicit_delivery and category_slug == "gift-cards":
                    explicit_delivery = "gift_card_code"
                inferred_delivery, inferred_delivery_evidence = _infer_yupay_delivery(product.get("required_fields"))
                delivery_value = explicit_delivery or inferred_delivery
                variant_value = (sku.get("variant") or product.get("variant") or brand.get("variant"))
                # Region is only taken from dedicated structured fields. Product/brand
                # names and descriptions are not region evidence.
                region_context = _yupay_region(brand, product, sku)
                context = " ".join(str(value) for value in (
                    brand_text, product_text, category_slug, sku.get("description")
                ) if value)
                title = " ".join(str(value) for value in (
                    _first_text(sku, "name", "title", "sku_name", "sku_code"),
                    _first_text(sku, "description"),
                ) if value)
                if robux_alias:
                    denomination = parse_denomination("Roblox", title, context, delivery=delivery_value)
                    if category_slug != "gift-cards" or not denomination or denomination[1] != "robux":
                        continue
                before_sku = len(candidates)
                _candidate(candidates, diag, provider="YuPay", game_value=game_value, title=title,
                           price_row=sku, default_currency="USD", region_text=region_context,
                           delivery_value=delivery_value, delivery_context="",
                           variant_text=variant_value or "", extra_context=f"{context} {product_text}",
                           source_id=sku.get("sku_code") or sku.get("id"), category_text=product_text,
                           sku_kind=sku.get("kind"), raw_delivery_value=raw_explicit_delivery or "",
                           delivery_evidence=("Поле category_slug API" if category_slug in {"top-ups", "gift-cards"}
                                              else "Поле способа выдачи API" if explicit_delivery
                                              else inferred_delivery_evidence or ""),
                           stock_override=((True, True, "по запросу")
                                           if category_slug == "top-ups" and sku.get("stock") is None and not isinstance(sku.get("in_stock"), bool) else None),
                           category_slug=category_slug,
                           cache_loaded_at=(None if brand.get("last_refresh_failed") else brand.get("loaded_at")) if payload.get("catalog_schema_version") == 2 else cached.get("last_success_at"))
                if brand.get("last_refresh_failed") and len(candidates) > before_sku:
                    candidates[-1].update(cache_fresh=False, preview=True, cache_refresh_failed=True)

    if cached_v2.get("last_success_at") and cached_v2.get("sync_status") == "error":
        for offer in candidates:
            if offer["provider"] == "YuPay":
                offer.update(cache_fresh=False, preview=True, cache_refresh_failed=True)

    # G2Bulk has two read-only catalogues: game top-ups and voucher products.
    # Newly read exact API amount/unit_price uses the documented USD. Old
    # snapshots without currency retain manual/reference-only behaviour.
    cached = ctx.scope.get_provider_catalog_cache("g2bulk_public") or {}
    payload = cached.get("payload") if isinstance(cached.get("payload"), dict) else {}
    diag = diagnostics["G2Bulk"]
    categories = payload.get("categories", [])
    if isinstance(categories, list):
        diag["categories"] += sum(1 for row in categories if isinstance(row, dict)
                                   and normalize_game(row.get("title") or row.get("name")) == selected_game)
    games = payload.get("games", [])
    visible_routes = {}
    ambiguous_routes = {""}
    for game_entry in games if isinstance(games, list) else []:
        if not isinstance(game_entry, dict):
            continue
        game_value = game_entry.get("target_game") or game_entry.get("name")
        if normalize_game(game_value) != selected_game:
            continue
        # Old snapshots could have assigned a shared brand to another edition.
        provider_name = game_entry.get("name")
        if provider_name and normalize_game(provider_name) != selected_game:
            continue
        diag["categories"] += 1
        catalogues = game_entry.get("catalogues", [])
        if isinstance(catalogues, list) and catalogues:
            diag["offer_categories"] += 1
        info = verified_fields(game_entry.get("topup_info"))
        game_currency = game_entry.get("currency") or payload.get("currency")
        for item in catalogues if isinstance(catalogues, list) else []:
            if not isinstance(item, dict):
                continue
            diag["raw_offers"] += 1
            code = game_entry.get("code")
            route = _g2bulk_topup_id(code, item.get("name"))
            title = _first_text(item, "name", "title", "sku", "code")
            if route:
                # The seller sees the game code and shortened title, never the
                # full route hash. Count collisions before filtering by price.
                label = unicodedata.normalize("NFKC", title[:_TITLE_LIMIT])
                visible = (code, " ".join(label.split()).casefold())
                if visible in visible_routes:
                    ambiguous_routes.update((route, visible_routes[visible]))
                visible_routes[visible] = route
                if len(title) > _TITLE_LIMIT:
                    ambiguous_routes.add(route)
            item_currency = item.get("currency") or game_currency
            currency_assumed = False
            if not item_currency and currency_override:
                item_currency = currency_override
                currency_assumed = True
                diag["currency_assumed"] += 1
            if not item_currency:
                diag["missing_currency"] += 1
                if len(diag.setdefault("unparsed_samples", [])) < 12:
                    diag["unparsed_samples"].append(f"{item.get('name') or item.get('id') or 'SKU'} — валюта API не указана")
                continue
            price_row = {**item, "price": item.get("amount", item.get("price")), "currency": item_currency}
            context = " ".join(str(value) for value in (
                item.get("deliveryType"), item.get("variant")
            ) if value)
            product_context = " ".join(str(value) for value in (
                game_entry.get("name"), game_entry.get("code"),
                item.get("product_type"), item.get("productType"),
                item.get("category"), item.get("category_name"),
            ) if value)
            before = len(candidates)
            _candidate(candidates, diag, provider="G2Bulk", game_value=game_value,
                       title=title, price_row=price_row,
                       default_currency=None, region_text=item.get("region"),
                       delivery_value=item.get("deliveryType") or "direct_topup",
                       delivery_context=context, variant_text=item.get("variant") or "",
                       extra_context=product_context, source_id=route,
                       catalog_family="topups", catalog_id=code if route else None,
                       category_text=game_entry.get("name") or game_entry.get("code"),
                       currency_assumed=currency_assumed,
                       cache_loaded_at=cached.get("last_success_at"))
            if len(candidates) > before:
                offer = candidates[-1]
                offer["topup_info"] = info
                # Free text can restrict a region. Never derive a positive match
                # from it, or interpret an exclusion as an allowed country.
                note = info["notes"] if info else ""
                region = item.get("region")
                if (not info or not isinstance(region, str)
                        or not re.fullmatch(r"[a-zA-Z]{2,24}", region)
                        or (note and note.casefold() != region.casefold())
                        or any(normalize_region(label) not in (None, offer["region"])
                               for label in (game_entry.get("name"), offer["title"]))):
                    offer["region"] = None
            if len(candidates) > before and cached.get("sync_status") == "error":
                candidates[-1].update(cache_fresh=False, preview=True, cache_refresh_failed=True)

    public_products = payload.get("products", [])
    products_currency = payload.get("products_currency") or payload.get("currency")
    for product in public_products if isinstance(public_products, list) else []:
        if not isinstance(product, dict):
            continue
        category_title = str(product.get("category_title") or product.get("category_name") or "")
        product_title = _first_text(product, "title", "name", "product_name")
        category_meta = next((row for row in categories if isinstance(row, dict)
                              and str(row.get("id")) == str(product.get("category_id"))), {}) if isinstance(categories, list) else {}
        category_title = category_title or str(category_meta.get("title") or category_meta.get("name") or "")
        game_value = (brand_of(category_title) if selected_game in BRANDS
                      else normalize_game(product.get("game") or category_title))
        if game_value != selected_game:
            continue
        diag["raw_offers"] += 1
        item_currency = product.get("currency") or products_currency
        currency_assumed = False
        if selected_game in BRANDS:
            # OpenAPI Product.unit_price is USD. Old snapshots also mapped price/amount
            # into that field, so never backfill their missing currency from the face.
            documented = product.get("api_unit_price") is True
            currency_assumed = (not documented and not item_currency) or product.get("api_unit_price") is False
            if documented and item_currency and str(item_currency).upper() != "USD":
                currency_assumed = True
            if not item_currency and not documented:
                diag["missing_currency"] += 1
            item_currency = item_currency or ("USD" if documented else "?")
        elif not item_currency and currency_override:
            item_currency = currency_override
            currency_assumed = True
            diag["currency_assumed"] += 1
        if not item_currency:
            diag["missing_currency"] += 1
            if len(diag.setdefault("unparsed_samples", [])) < 12:
                diag["unparsed_samples"].append(f"{product_title or product.get('id') or 'SKU'} — валюта API не указана")
            continue
        price_row = {**product, "price": product.get("unit_price", product.get("price", product.get("amount"))),
                     "currency": item_currency}
        context = " ".join(str(value) for value in (category_title, product.get("description")) if value)
        if selected_game in BRANDS and product.get("stock") == -1:
            price_row["stock"] = "available"
        before = len(candidates)
        _candidate(candidates, diag, provider="G2Bulk", game_value=game_value,
                   catalog_family="products" if selected_game in BRANDS else None,
                   title=product_title, price_row=price_row, default_currency=None,
                   region_text=product.get("region"), delivery_value=product.get("deliveryType") or "code",
                   delivery_context=context, variant_text=product.get("variant") or context,
                   extra_context=context, source_id=product.get("id"),
                   category_text=category_title or "G2Bulk voucher product",
                   currency_assumed=currency_assumed,
                   cache_loaded_at=cached.get("last_success_at"))
        if len(candidates) > before and cached.get("sync_status") == "error":
            candidates[-1].update(cache_fresh=False, preview=True, cache_refresh_failed=True)

    for key, name in PARTNERS.items():
        provider_cache_keys[name] = scoped_key(ctx.scope, key)
        diagnostics[name] = {field: 0 for field in diagnostic_fields}

    partner_revisions = {}
    for provider, cache_key in provider_cache_keys.items():
        if provider in PARTNERS.values():
            if selected_game in BRANDS and ctx.team_role is not None:
                connection, cache = None, {}
            else:
                connection, cache = snapshot(ctx.scope, cache_key, selected_game)
                if connection:
                    partner_revisions[cache_key] = connection
                _partner_offers(candidates, diagnostics[provider], provider, cache, selected_game)
        else:
            cache = yupay_cache if provider == "YuPay" else (ctx.scope.get_provider_catalog_cache(cache_key) or {})
            connection = ctx.scope.get_plugin_connection(cache_key) if cache_key != "g2bulk_public" else None
        if provider == "ReSellCodes":
            # The connection can rotate between extraction and the stats read.
            verified = (rsc_cache.get("credential_verified") is True and cache == rsc_cache
                        and rsc_before.get("status") == "active" and rsc_before == connection)
            if not verified:
                candidates = [offer for offer in candidates if offer["provider"] != provider]
        if provider == "FoxReload":
            verified = (fox_cache.get("credential_verified") is True and cache == fox_cache
                        and fox_before.get("status") == "active" and fox_before == connection)
            if not verified:
                candidates = [offer for offer in candidates if offer["provider"] != provider]
        if provider == "YuPay":
            connection = connection or {}
            revision_changed = (
                yupay_before.get("secret_ref") != connection.get("secret_ref")
                or yupay_before.get("status") != connection.get("status")
            )
            # Old V1 cache rows predate atomic credential binding. Even recent
            # snapshots may belong to the previous merchant; do not make them
            # eligible just because the current connection is active.
            legacy_unbound = (not cached_v2.get("last_success_at")
                              and connection.get("status") == "active"
                              and yupay_cache.get("payload", {}).get("credential_bound") is not True)
            if revision_changed or legacy_unbound:
                for offer in candidates:
                    if offer["provider"] == "YuPay":
                        offer.update(preview=True, cache_fresh=False, credential_unverified=True)
        stats[provider] = {
            **diagnostics[provider],
            **({"credential_verified": verified} if provider in {"ReSellCodes", "FoxReload"} else {}),
            "loaded": bool(cache.get("last_success_at")),
            "connected": bool(connection and connection.get("status") == "active"),
            "available": provider == "G2Bulk",
            "last_success_at": cache.get("last_success_at"),
            "sync_status": cache.get("sync_status", "never"),
            "last_error_code": cache.get("last_error_code"),
            **({"snapshot_game": (cache.get("payload") or {}).get("game"),
                "last_attempt_at": cache.get("last_attempt_at"),
                "credential_verified": bool(connection and cache.get("last_success_at"))}
               if provider in PARTNERS.values() else {}),
            **({"activation_country": (cache.get("payload") or {}).get("activation_country")}
               if provider == PARTNERS["gamesdrop"] else {}),
        }

    selected_candidates = [row for row in candidates if row["game"] == selected_game]
    # Keep indistinguishable routes in unmatched prices only. They must not
    # consume a peer, receive a link or replace a selectable offer.
    pair_candidates = []
    for offer in selected_candidates:
        if offer["provider"] == "G2Bulk":
            # Public catalogue is not authenticated account evidence, even when
            # the seller separately connects G2Bulk. Keep it as reference only.
            offer.update(preview=True, public_reference=True)
            continue
        if offer.get("credential_unverified"):
            # Reference-only: must not consume an eligible peer or receive a ref.
            continue
        if _g2bulk_topup(offer) and offer["source_id"] in ambiguous_routes:
            offer.update(region=None, preview=True)
        else:
            pair_candidates.append(offer)
    groups, single_source_groups, incompatible_pairs = _build_pairs(pair_candidates)
    # The same opaque ID identifies a SKU with or without a comparison peer.
    # No price, client-supplied URL, or guessed currency is part of the identity.
    def link_ref(offer):
        if (offer.get("public_reference") or offer.get("credential_unverified") or not offer.get("source_id") or not offer.get("region") or not offer.get("delivery")
                or offer.get("currency_assumed")
                or (offer["provider"] in ("FoxReload", "ReSellCodes") and not offer.get("catalog_id"))):
            return None
        fields = ("provider", "catalog_id", "catalog_family", "category", "category_slug", "source_id",
                  "game", "product_key", "region", "delivery", "variant", "platform", "currency", "title")
        values = [offer.get(key) for key in fields]
        if offer.get("activation_country"):
            values.append(offer["activation_country"])
        identity = json.dumps(values, ensure_ascii=False)
        return "v1-" + hashlib.sha256(identity.encode()).hexdigest()

    refs = Counter(ref for row in selected_candidates if (ref := link_ref(row)))
    paired_identities = set()
    for group in groups:
        if not group["identity_confirmed"]:
            continue
        for offer in group["offers"]:
            ref = link_ref(offer)
            if ref and refs[ref] == 1:
                offer["link_ref"] = ref
                paired_identities.add(ref)

    # Keep standalone estimates separate from groups and the cheapest-provider
    # ranking. The owner still explicitly confirms compatibility with their item.
    # Stock and freshness are evaluated at render time; an existing reference can
    # be refreshed after its price expires, but it cannot estimate stale data.
    standalone = []
    for offer in selected_candidates:
        ref = link_ref(offer)
        provider = stats[offer["provider"]]
        if (not ref or refs[ref] != 1 or ref in paired_identities or offer.get("preview")
                or offer.get("product_key", "").startswith("opaque:") or not offer.get("quantity")
                or not offer.get("unit") or not _route_metadata_eligible(offer)
                or not (provider["connected"] or provider["available"])):
            continue
        standalone.append({**offer, "link_ref": ref})
    def paired_key(row):
        # Groups retain the original candidate objects. Even malformed top-ups
        # without a route must not hide one another or a voucher with the same ID.
        if _g2bulk_topup(row):
            return ("g2bulk_topup", id(row))
        return (row["provider"], row["source_id"])

    paired_sources = {paired_key(offer) for group in groups for offer in group["offers"]}
    unmatched: dict[str, list[dict[str, Any]]] = {}
    for provider in provider_cache_keys:
        provider_rows = [row for row in selected_candidates if row["provider"] == provider]
        recognized_units = sorted({
            _UNIT_LABELS.get(row.get("unit", ""), str(row.get("unit", "")).replace("_", " ").title())
            for row in provider_rows if row.get("unit")
        })
        stats[provider]["recognized_units"] = recognized_units
        stats[provider]["recognized_nominals"] = [row["nominal"] for row in provider_rows[:12]]
        unpaired = [row for row in provider_rows if paired_key(row) not in paired_sources]
        stats[provider]["unpaired_candidates"] = len(unpaired)
        unmatched[provider] = [{"supplier_type": row.get("supplier_type"), "source_id": row.get("source_id"),
                                "stock_known": row.get("stock_known"), "available": row.get("available"),
                                "stock_mode": row.get("stock_mode"), "stock_value": row.get("stock_value"),
                                "quantity": row.get("quantity"), "unit": row.get("unit"),
                                "category": row.get("category"), "product_type": row.get("product_type"), "variant": row.get("variant"),
                                "basis": row.get("basis"), "expires_at": row.get("expires_at"),
                                "activation_country": row.get("activation_country"),
                                "country_compatibility": row.get("country_compatibility"),
                                "cache_loaded_at": row.get("cache_loaded_at"), "price": row["price"], "currency": row["currency"], "title": row["title"], "nominal": row["nominal"],
                                **(_shop_preview(row) if provider == PARTNERS["shop2topup"] else
                                   {"reason": row.get("reason") or "Нет подтверждённой пары или не проверены условия цены.",
                                    "preview": bool(row.get("preview"))} if provider == PARTNERS["gamesdrop"] else
                                   {"reason": ("Обновите каталог: принадлежность снимка текущему подключению не подтверждена."
                                               if row.get("credential_unverified") else
                                               "Публичный каталог без подтверждённого аккаунтного предложения; только справочно."
                                               if row.get("public_reference") else
                                               "Обновление каталога не удалось; цена справочная."
                                               if row.get("cache_refresh_failed") else
                                               "Нет подтверждённой пары или не проверены условия цены.")}),
                                **({"topup_info": row["topup_info"], "catalog_id": row["catalog_id"],
                                    "catalog_family": "topups", "preview": bool(row.get("preview"))}
                                   if _g2bulk_topup(row) else {}),
                                "region": row["region"], "delivery": row["delivery"],
                                **({"public_reference": True, "preview": True} if row.get("public_reference") else {})}
                               for row in unpaired[:40]]

    # Rentals are time-based products; report their status separately instead of
    # silently omitting them from a consumables comparison.
    kosell_cache = ctx.scope.get_provider_catalog_cache("kosell_rentals") or {}
    stats["KOSell Rentals"] = {
        "loaded": bool(kosell_cache.get("last_success_at")),
        "connected": bool((ctx.scope.get_plugin_connection("kosell_rentals") or {}).get("status") == "active"),
        "sync_status": kosell_cache.get("sync_status", "never"),
        "last_success_at": kosell_cache.get("last_success_at"),
        "last_error_code": kosell_cache.get("last_error_code"),
        "excluded_reason": "Аренда по времени не сравнивается с UC/кристаллами/кодами. Для неё нужен отдельный раздел сравнения аренды.",
    }
    if (stats["ReSellCodes"]["credential_verified"]
            and ctx.scope.get_plugin_connection("resellcodes_rest") != rsc_before):
        # Never serialize an already-built price or link under a different account.
        raise ValueError("Подключение ReSellCodes изменилось. Обновите сравнение.")
    if (stats["FoxReload"]["credential_verified"]
            and ctx.scope.get_plugin_connection("foxreload_rest") != fox_before):
        raise ValueError("Подключение FoxReload изменилось. Обновите сравнение.")
    if any(ctx.scope.get_plugin_connection(key) != revision for key, revision in partner_revisions.items()):
        raise ValueError("Подключение поставщика изменилось. Обновите сравнение.")
    return {
        "vouchers": selected_game in BRANDS,
        "gamesdrop_country_supported": ctx.team_role is None and selected_game in MOBILE_GAMES,
        "partners": ({"reloadly": PARTNERS["reloadly"]} if ctx.team_role is None else {})
        if selected_game in BRANDS else PARTNERS, "shop": str(ctx.scope.connection_id or 0),
        "game": selected_game, "groups": groups, "standalone_offers": standalone,
        "stats": stats, "unmatched": unmatched,
        "candidate_count": len(selected_candidates), "matched_groups": len(groups),
        "unique_skus_with_pairs": len({row["product_key"] for row in groups}),
        "recognized_units": sorted({_UNIT_LABELS.get(row.get("unit", ""), row.get("unit", ""))
                                    for row in selected_candidates if row.get("unit")}),
        "single_source_groups": single_source_groups, "incompatible_pairs": incompatible_pairs,
        "note": "Сравнение объединяет только одинаковый тип товара и номинал. Неоднозначные предложения не прикрепляются к региону/выдаче автоматически. KOSell Rentals показан отдельно от расходников.",
        "g2bulk_currency_override": currency_override,
    }
