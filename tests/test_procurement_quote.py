from dataclasses import replace
from datetime import datetime, timezone
from decimal import localcontext
import unittest

from modules.procurement_quote import (
    Charges, FXEvidence, PriceEvidence, SaleScope, assess_quote,
)


NOW = 1800000000
PRICE = PriceEvidence("YuPay", "exact-sku", "1.005", "RUB", "provider_quote",
                      NOW-10, NOW+30, True, True, "provider-quote-7")
CHARGES = Charges(0, 0, 0, False, 0, 0, "verified_policy", NOW-10, NOW+60, "tariff-1")
SALE_SCOPE = SaleScope(1, 2, "item", "deal", "RUB")
SALE = dict(id="deal", user_id=1, connection_id=2, item_id="item", status="PAID",
            price="100", transaction_fee="20", amount_basis="gross", paid_at_verified=1,
            paid_at_source="explicit_paid_at",
            paid_at=datetime.fromtimestamp(NOW-20, timezone.utc).isoformat())


def assess(price=PRICE, fx=None, charges=CHARGES, **overrides):
    kwargs = dict(expected_provider="YuPay", expected_sku="exact-sku", now=NOW,
                  sale=SALE, sale_scope=SALE_SCOPE, other_sale_cost_minor=0,
                  max_purchase_minor=6000, min_profit_minor=1000)
    kwargs.update(overrides)
    return assess_quote(price, fx, charges, **kwargs)


class QuoteTests(unittest.TestCase):
    def test_positive_fraction_rounds_up_and_no_negative_fee(self):
        result = assess()
        self.assertEqual((result.base_minor, result.fee_minor, result.total_minor), (101, 0, 101))
        self.assertEqual((result.credit_minor, result.profit_minor), (8000, 7899))
        self.assertTrue(result.eligible)
        self.assertFalse(result.can_submit)
        self.assertFalse(assess(max_purchase_minor=100).eligible)

    def test_known_all_in_comparison_and_limits(self):
        fx = FXEvidence("USD", "100", "verified_funding", NOW-10, NOW+60, "funding-1")
        usd = replace(PRICE, currency="USD", amount="0.50")
        a = assess(usd, fx, replace(CHARGES, supplier_minor=800))
        b = assess(replace(PRICE, amount="55"), charges=replace(CHARGES, supplier_minor=100))
        self.assertEqual((a.total_minor, b.total_minor), (5800, 5600))
        self.assertEqual((a.profit_minor, b.profit_minor), (2200, 2400))
        self.assertFalse(assess(usd, fx, replace(CHARGES, supplier_minor=800), min_profit_minor=2300).eligible)
        self.assertTrue(assess(replace(PRICE, amount="55"), charges=replace(CHARGES, supplier_minor=100),
                               min_profit_minor=2300).eligible)

    def test_explicit_fees_and_rate_basis_never_double_count(self):
        fx = FXEvidence("USD", "100.0001", "verified_funding", NOW-10, NOW+60, "funding-1")
        usd = replace(PRICE, currency="USD", amount="1.001")
        result = assess(usd, fx, replace(CHARGES, funding_in_fx=True, supplier_bps=1,
                                        markup_bps=1, markup_minor=2), max_purchase_minor=20000,
                        min_profit_minor=0)
        self.assertGreaterEqual(result.total_minor, 10010)
        self.assertEqual(result.fee_minor, 2)
        self.assertEqual(result.markup_minor, 4)
        invalid = assess(usd, fx, replace(CHARGES, funding_in_fx=True, funding_minor=1))
        self.assertIsNone(invalid.total_minor)

    def test_manual_stale_and_unknown_evidence_cannot_be_eligible(self):
        usd = replace(PRICE, currency="USD", amount="0.50")
        fx = FXEvidence("USD", "100", "manual_estimate", NOW-1, NOW+60, "manual-1")
        result = assess(usd, fx)
        self.assertEqual((result.total_minor, result.cost_basis), (5000, "estimate"))
        self.assertFalse(result.eligible)
        self.assertIn("fx_manual_estimate", result.reasons)
        for row, rate, charges in [
            (usd, None, CHARGES),
            (usd, replace(fx, source="verified_funding", expires_at=NOW), CHARGES),
            (replace(PRICE, expires_at=NOW), None, CHARGES),
            (replace(PRICE, source="reference"), None, CHARGES),
            (replace(PRICE, available=False), None, CHARGES),
            (replace(PRICE, identity_verified=False), None, CHARGES),
            (PRICE, None, replace(CHARGES, source="manual_estimate")),
            (PRICE, None, replace(CHARGES, supplier_minor=None)),
        ]:
            with self.subTest(row=row, rate=rate, charges=charges):
                self.assertFalse(assess(row, rate, charges).eligible)

    def test_credit_requires_exact_paid_evidence_and_known_expenses(self):
        for row in [
            {**SALE, "status": "SENT"}, {**SALE, "paid_at_verified": 0},
            {**SALE, "paid_at_source": "inferred"}, {**SALE, "id": "another"},
            {**SALE, "connection_id": 99}, {**SALE, "currency": "USD"}, {**SALE, "item_id": "another"},
            {**SALE, "transaction_fee": None}, {**SALE, "transaction_fee": "101"},
            {**SALE, "quantity": {}},
        ]:
            with self.subTest(row=row):
                result = assess(sale=row)
                self.assertFalse(result.eligible)
                self.assertIsNone(result.credit_minor)
                self.assertIsNone(result.profit_minor)
        self.assertEqual(assess(sale={**SALE, "price": "80.009", "transaction_fee": None,
                                      "amount_basis": "net"}).credit_minor, 8000)
        self.assertFalse(assess(other_sale_cost_minor=None).eligible)
        self.assertIsNone(assess(other_sale_cost_minor=2**53-1).profit_minor)
        self.assertFalse(assess(min_profit_minor=None).eligible)
        self.assertFalse(assess(expected_sku="wrong").eligible)

    def test_malformed_or_unsafe_decimal_and_overflow(self):
        for amount in (1.005, True, "NaN", "-1", "0", "Infinity", "9e999", "123456789012345"):
            with self.subTest(amount=amount):
                self.assertIsNone(assess(replace(PRICE, amount=amount)).total_minor)
        usd = replace(PRICE, currency="USD", amount="99999999999999")
        fx = FXEvidence("USD", "99999999999999", "verified_funding", NOW-1, NOW+1, "funding")
        self.assertIsNone(assess(usd, fx).total_minor)
        with localcontext() as context:
            context.prec = 2
            self.assertEqual(assess().total_minor, 101)


if __name__ == "__main__":
    unittest.main()
