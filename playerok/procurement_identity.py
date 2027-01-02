"""Strict read-only listing evidence. A snapshot is NOT a product mapping."""
from dataclasses import dataclass
from hashlib import sha256
from decimal import Decimal, DecimalException
import json


@dataclass(frozen=True)
class ListingObservation:
    account_id: str
    item_id: str
    game_id: str
    category_id: str
    obtaining_id: str
    options: tuple[tuple[str, str, str, str | int | bool], ...]
    revision: str
    status: str
    listing_price_minor: int | None = None


def _text(value, cap=256):
    return type(value) is str and 0 < len(value) <= cap and value == value.strip() and not any(ord(c)<32 for c in value)


def _id(value):
    if isinstance(value, dict) and _text(value.get("id")):
        return value["id"]
    raise ValueError("listing_identity_unverified")


def _price_minor(value):
    """Optional observed listing price for estimates only, not paid credit."""
    if type(value) not in (str,int,float) or (type(value) is str and len(value)>40):
        return None
    try:
        amount=Decimal(str(value))*100
        if (not amount.is_finite() or not 0<amount<=2**53-1
                or amount!=amount.to_integral_value()):
            return None
        return int(amount)
    except (DecimalException,ValueError,OverflowError):
        return None


def listing_observation(raw, *, expected_account, expected_item):
    """Only explicit fields from one authenticated MyItem response are accepted.

    Never use SDK-normalized defaults, labels, public/fallback structure,
    item names or free text to infer denomination or equivalence. Content
    contributes to a revision hash only, so changes invalidate the proof.
    """
    if (type(raw) is not dict or not _text(expected_item) or not _text(expected_account)
            or raw.get("__typename") != "MyItem" or raw.get("id") != expected_item
            or _id(raw.get("user")) != expected_account or raw.get("status") not in ("APPROVED", "SOLD")
            or "quantity" not in raw or raw["quantity"] is not None
            or "deletedAt" not in raw or raw["deletedAt"] is not None):
        raise ValueError("listing_identity_unverified")
    game, category, obtaining = (_id(raw.get(k)) for k in ("game","category","obtainingType"))
    attrs = raw.get("attributes")
    if type(attrs) is not dict or type(attrs.get("options")) is not list or len(attrs["options"]) > 64:
        raise ValueError("listing_structure_unverified")
    if any(type(raw.get(k)) is not str or len(raw[k]) > 20000 for k in ("name", "description")):
        raise ValueError("listing_content_unverified")
    options = []
    ids, fields = set(), set()
    for option in attrs["options"]:
        if type(option) is not dict:
            raise ValueError("listing_structure_unverified")
        oid, field, typ, value = (option.get(k) for k in ("id","field","type","value"))
        if (not _text(oid) or not _text(field) or typ not in ("SELECTOR","SWITCH")
                or oid in ids or field in fields
                or not (_text(value) or type(value) is bool or type(value) is int and abs(value) <= 10**9)):
            raise ValueError("listing_structure_unverified")
        ids.add(oid); fields.add(field)
        options.append((oid, field, typ, value))
    # Include all raw attributes and editable public content in the hash;
    # omit volatile status/price/counters. Never return content or delivery data.
    try:
        content = json.dumps([expected_account, expected_item, game, category, obtaining, raw["name"],
                              raw["description"], attrs], sort_keys=True, separators=(",",":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("listing_structure_unverified") from None
    if len(content)>100000:
        raise ValueError("listing_structure_unverified")
    return ListingObservation(expected_account, expected_item, game, category, obtaining,
                              tuple(sorted(options)), sha256(content.encode()).hexdigest(), raw["status"], _price_minor(raw.get("price")))
