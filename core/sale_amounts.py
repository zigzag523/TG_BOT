"""Stored sale amount evidence; never estimate unknown fees."""
from __future__ import annotations

from decimal import Decimal, DecimalException
from typing import NamedTuple

class SaleAmounts(NamedTuple):
    gross: Decimal | None
    fee: Decimal | None
    credit: Decimal | None


def sale_amounts(row: dict) -> SaleAmounts:
    """Decode stored amounts without guessing the basis or applying today's rates."""
    if row.get("price") is None:
        return SaleAmounts(None, None, None)
    price = Decimal(str(row["price"]))
    if row.get("transaction_fee") is not None:  # Also covers verified pre-055 pairs.
        fee = Decimal(str(row["transaction_fee"]))
        return SaleAmounts(price, fee, price - fee)
    if row.get("amount_basis") == "net":
        return SaleAmounts(None, None, price)
    if row.get("amount_basis") == "gross":
        return SaleAmounts(price, None, None)
    return SaleAmounts(None, None, None)



def verified_credit(row: dict) -> Decimal | None:
    """Only finite nonnegative net receipts from a valid stored basis or fee pair."""
    try:
        amount = sale_amounts(row)
        parts = [value for value in amount if value is not None]
        if not parts or any(not value.is_finite() or value < 0 or value.adjusted() > 308 for value in parts):
            return None
        return amount.credit
    except (DecimalException, TypeError, ValueError):
        return None
