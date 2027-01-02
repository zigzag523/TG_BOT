"""Fixed, country-specific gift cards. Never infer face currency from purchase price."""
import re
from decimal import Decimal

BRANDS = {
    "Steam": r"steam",
    "PSN": r"psn|play\s*station(?:\s+(?:network|store))?",
    "Xbox": r"xbox(?:\s+live)?",
    "Nintendo eShop": r"nintendo(?:\s+e\s*shop)?",
    "Apple iTunes": r"(?:apple\s+)?app\s*store(?:\s*(?:&|and)\s*itunes)?|apple(?:\s+itunes)?|itunes",
    "Google Play": r"google\s*play",
}
GIFT_QUERIES = {"Roblox": ("Roblox",), "Steam": ("Steam",), "PSN": ("PSN", "PlayStation"),
                "Xbox": ("Xbox",), "Nintendo eShop": ("Nintendo",),
                "Apple iTunes": ("Apple", "App Store", "iTunes"), "Google Play": ("Google Play",)}
COUNTRIES = {
    "US": ("USA", "UNITED STATES", "UNITED STATES OF AMERICA"), "GB": ("UK", "UNITED KINGDOM"),
    "DE": ("GERMANY",), "FR": ("FRANCE",), "IT": ("ITALY",), "ES": ("SPAIN",),
    "TR": ("TURKEY", "TÜRKIYE"), "CA": ("CANADA",), "AU": ("AUSTRALIA",),
    "JP": ("JAPAN",), "BR": ("BRAZIL",), "IN": ("INDIA",), "PL": ("POLAND",),
    "HK": ("HONG KONG",), "SG": ("SINGAPORE",), "AE": ("UAE", "UNITED ARAB EMIRATES"),
    "SA": ("SAUDI ARABIA",), "MX": ("MEXICO",), "NL": ("NETHERLANDS",),
    "CN": ("CHINA",), "RU": ("RUSSIA", "RUSSIAN FEDERATION"), "ID": ("INDONESIA",),
}
CURRENCY = r"USD|GBP|EUR|TRY|CAD|AUD|JPY|BRL|INR|PLN|HKD|SGD|AED|SAR|MXN|CNY|RUB|IDR"
COUNTRY = {name: key for key, names in COUNTRIES.items() for name in (key, *names)}
REGION = re.compile(r"\b(?:" + "|".join(sorted(COUNTRY, key=len, reverse=True)) + r")\b")
EXCLUDED = re.compile(r"\b(?:PLUS|PS\+|PASS|GOLD|ULTIMATE|ONLINE|SUBSCRIPTION|MEMBERSHIP|MONTHS?|"
                      r"GAMES?|KEYS?|GIFTS|TOP\s*UP|RECHARGE|LOGIN|ACCOUNT|DIRECT|DLC|TRIAL|ICLOUD|APPLE MUSIC)\b")


def brand_of(text):
    found = [brand for brand, pattern in BRANDS.items()
             if re.search(r"\b(?:" + pattern + r")\b", str(text), re.I)]
    return found[0] if len(found) == 1 else None


def _amount(value):
    raw = str(value)
    return Decimal(raw) if re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", raw) else None


def identify(game, category, title, row, region, provider):
    """Return None for other product lines, an opaque identity for incomplete vouchers."""
    text = f"{category} {title}".upper().replace("-", " ").replace("_", " ")
    if (EXCLUDED.search(text) or "+" in text or row.get("type", "fixed") != "fixed"
            or any(row.get(k) is not None for k in ("min_value", "max_value", "price_per_unit"))
            or brand_of(category) != game or brand_of(text) != game):
        return None
    for field in ("deliveryType", "delivery_type", "fulfillment_type", "product_type", "productType"):
        if row.get(field) and str(row[field]).lower() not in {
                "gift_card", "gift_card_code", "voucher", "code", "redeem_code", "giftcard"}:
            return None
    if provider == "G2Bulk" and not re.search(r"WALLET|GIFT\s*CARD|VOUCHER|CARD|E\s*SHOP|PSN|PLAYSTATION NETWORK|APP STORE|ITUNES|GOOGLE PLAY", text):
        return None
    if game == "Nintendo eShop" and not re.search(r"E\s*SHOP", text):
        return None

    text = re.sub(r"\b(?:" + BRANDS[game] + r")\b", " ", text, flags=re.I)
    text = re.sub(r"(?<=[0-9])(?=[A-Z])|(?<=[A-Z])(?=[0-9])", " ", text)
    text += " " + " ".join(str(v).upper() for v in (region, row.get("region"), row.get("country"),
                           row.get("country_code"), row.get("category_region")) if v)
    regions = {COUNTRY[m] for m in REGION.findall(text)}
    country = next(iter(regions)) if len(regions) == 1 else None
    text = REGION.sub(" ", text)
    currencies = set(re.findall(r"\b(?:" + CURRENCY + r")\b", text))
    for key in ("face_currency", "value_currency"):
        if row.get(key):
            currencies.add(str(row[key]).upper())
    # G2Bulk's US PSN listing explicitly labels "$1 PSN USA" and "10$ PSN USA" in USD.
    # A bare dollar symbol elsewhere, even alongside a wholesale USD price, is insufficient.
    # The US iTunes catalogue also documents the exact "Itunes 10$ US GiftCard"
    # denomination format; no generic conversion of $ in other regions.
    us_patterns = {"PSN": r"(?:\$[0-9]+|[0-9]+\$) PSN USA",
                   "Apple iTunes": r"itunes [0-9]+\$ US giftcard"}
    if (not currencies and provider == "G2Bulk" and country == "US" and game in us_patterns
            and re.fullmatch(us_patterns[game], str(title), re.I)):
        currencies.add("USD")
    face = next(iter(currencies)) if len(currencies) == 1 else ""
    numbers = re.findall(r"[0-9]+(?:\.[0-9]+)?", text)
    amounts = {_amount(v) for v in numbers}
    if row.get("face_value") is not None:
        amounts.add(_amount(row["face_value"]))
    amount = next(iter(amounts)) if len(amounts) == 1 else None
    rest = re.sub(r"\b(?:" + CURRENCY + r"|GIFT\s*CARDS?|CARDS?|WALLET|VOUCHERS?|CODES?|DIGITAL|STORE|E\s*SHOP)\b"
                  r"|[0-9]+(?:\.[0-9]+)?|[\s()\[\]]", "", text)
    symbols = {"USD": "$", "GBP": "£", "EUR": "€", "JPY": "¥", "CAD": "$", "AUD": "$", "CNY": "¥", "RUB": "₽"}
    if (not country or not re.fullmatch(CURRENCY, face) or not amount or len(numbers) > 1
            or rest not in ("", symbols.get(face)) or row.get("min_quantity") not in (None, 1, "1")
            or row.get("max_quantity") in (0, "0") or row.get("variant")
            or EXCLUDED.search(str(row.get("description", "")).upper().replace("-", " "))):
        return {}, None
    quantity = format(amount.normalize(), "f")
    return {"product_type": "gift_card", "product_key": f"voucher:{country}:{face}:{quantity}",
            "unit": face.lower(), "quantity": quantity, "nominal": f"{quantity} {face}"}, country
