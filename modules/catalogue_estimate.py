"""Read-only estimate from the seller's current cached YuPay V2 product catalogue."""
from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import asdict
import re

from modules.procurement_quote import (
    Charges, FXEvidence, PriceEvidence, assess_quote, estimate_hypothetical_sale,
)
from modules.catalogue_selection import (
    catalogue_now_seconds, valid_catalogue_selection, select_catalogue_sku, revalidate_catalogue_selection,
)

_FIELDS = {
    "shop", "sku_id", "section", "observed_at", "usd_rub",
    "supplier_fee_rub", "supplier_fee_percent", "funding_fee_rub", "funding_in_fx",
    "markup_rub", "markup_percent", "planned_sale_rub", "commission_percent", "withdrawal_percent",
}
_MONEY = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,2})?\Z")
_PERCENT = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,2})?\Z")
_RATE = re.compile(r"[0-9]{1,8}(?:\.[0-9]{1,10})?\Z")
_AMOUNTS = ("base_minor", "fee_minor", "markup_minor", "total_minor",
            "planned_sale_minor", "commission_minor", "withdrawal_minor", "net_minor", "profit_minor")
_REASONS = {
    "no_scope": "Выберите активный проверенный магазин Playerok.",
    "connection_missing": "Подключите YuPay.",
    "connection_changed": "Подключение изменилось. Откройте каталог заново.",
    "snapshot_unavailable": "Обновите каталог YuPay.",
    "sku_unknown": "Товар не найден или его идентификатор неоднозначен. Обновите каталог.",
    "snapshot_changed": "Снимок товара изменился. Выберите его заново.",
    "price_stale": "Цена устарела. Обновите каталог.",
    "availability_unknown": "Наличие не подтверждено.",
    "invalid_assumptions": "Введите курс, цену продажи и все расходы; нулевые расходы укажите явно.",
}


def _minor(value, pattern=_MONEY):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        return None
    whole, _, fraction = value.partition(".")
    return int(whole) * 100 + int(fraction.ljust(2, "0"))


def _empty(body, reason):
    return dict(status="unknown", estimate_only=True, can_submit=False, currency="RUB",
                shop=body["shop"], sku_id=body["sku_id"], section=body["section"],
                observed_at=body["observed_at"], reason=reason, reason_message=_REASONS[reason],
                **dict.fromkeys(_AMOUNTS))


def estimate_catalogue_product(ctx, body, *, now=None, reauthorize=None):
    """Calculate only a hypothetical outcome; no supplier or Playerok call, no writes."""
    if (type(body) is not dict or set(body) != _FIELDS
            or not valid_catalogue_selection(shop=body["shop"], sku_id=body["sku_id"],
                                             section=body["section"], observed_at=body["observed_at"])):
        raise ValueError("Некорректный запрос оценки товара.")
    now = datetime.now(timezone.utc) if now is None else now
    seconds = catalogue_now_seconds(now)
    rate = body["usd_rub"]
    fees, funding, markup, planned = (_minor(body[k]) for k in (
        "supplier_fee_rub", "funding_fee_rub", "markup_rub", "planned_sale_rub"))
    fee_bps, markup_bps, commission, withdrawal = (_minor(body[k], _PERCENT) for k in (
        "supplier_fee_percent", "markup_percent", "commission_percent", "withdrawal_percent"))
    if (not isinstance(rate, str) or not _RATE.fullmatch(rate) or not rate.strip("0.")
            or None in (fees, funding, markup, planned, fee_bps, markup_bps, commission, withdrawal)
            or not planned or fee_bps > 10000 or markup_bps > 10000 or commission >= 10000 or withdrawal >= 10000
            or type(body["funding_in_fx"]) is not bool or (body["funding_in_fx"] and funding != 0)):
        return _empty(body, "invalid_assumptions")

    selection, reason = select_catalogue_sku(ctx, shop=body["shop"], sku_id=body["sku_id"],
                                            section=body["section"], observed_at=body["observed_at"], now=now)
    if reason is not None:
        return _empty(body, reason)

    price = PriceEvidence("YuPay", selection.sku_id, selection.price_usd, selection.currency, "reference",
                          selection.observed_seconds, selection.expires_at, True, True, "cached-v2-fixed")
    fx = FXEvidence("USD", rate, "manual_estimate", seconds, seconds+1, "manual-estimate")
    charges = Charges(fees, fee_bps, funding, body["funding_in_fx"], markup, markup_bps,
                      "manual_estimate", seconds, seconds+1, "manual-estimate")
    cost = assess_quote(price, fx, charges, expected_provider="YuPay", expected_sku=selection.sku_id, now=seconds)
    forecast = estimate_hypothetical_sale(cost, planned_sale_minor=planned,
                                          commission_bps=commission, withdrawal_bps=withdrawal)
    current = reauthorize() if reauthorize is not None else ctx
    reason = revalidate_catalogue_selection(current, selection, now=now)
    if reason is not None:
        return _empty(body, reason)
    if forecast is None:
        return _empty(body, "invalid_assumptions")
    return dict(status="estimate", estimate_only=True, can_submit=False, currency="RUB",
                shop=body["shop"], sku_id=body["sku_id"], section=body["section"],
                observed_at=selection.observed_at, reason=None, reason_message=None,
                base_minor=cost.base_minor, fee_minor=cost.fee_minor, markup_minor=cost.markup_minor,
                total_minor=cost.total_minor, **{k: v for k, v in asdict(forecast).items() if k in _AMOUNTS})
