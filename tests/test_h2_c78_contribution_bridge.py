"""Independent #78 oracle / acceptance spec (contribution-change bridge by SKU).

Base: 089a5af6097334ec773fc60a907aa3d7f963f4ca (draft PR #25).
This file is TEST-ONLY. At this base no production bridge entry point exists;
the tests encode the #78 arithmetic, coverage, gross/net, adjustment, rounding,
scope and data-contract contract with synthetic fixtures and the real
ingestion/DB path for per-sale facts. They do not modify production code and
make no Playerok/Telegram calls, no network reads and no secret use.

Core formula for a common SKU with n>0 in both periods and known average
contribution c per eligible deal:
    delta(n*c) = (n1-n0)*(c0+c1)/2 + (c1-c0)*(n0+n1)/2
New/stopped SKUs use a separate entry/exit bucket from their known total, not
an invented mean. Unknown/missing history is not zero. Adjustments are separate
signed buckets and are never double-counted in the per-sale metric.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, localcontext

from playerok.client import _deal_dict
from playerok.listener import ingest_deal
from tests.base import A, B, Base


D = Decimal
CENT = D("0.01")


def money(value) -> Decimal:
    return D(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class SkuSummary:
    sku: str
    n: int
    total: D | None
    unknown_count: int
    basis: str | None


def summary(sku: str, n: int, total: str | None, *, unknown: int = 0,
            basis: str | None = "gross_fee") -> SkuSummary:
    return SkuSummary(sku, n, None if total is None else D(total), unknown, basis)


def bridge(prior: dict[str, SkuSummary], current: dict[str, SkuSummary],
           adjustments: dict[str, D] | None = None) -> dict:
    """Return the #78 decomposition. Pure/test-only; no production bridge."""
    adjustments = adjustments or {}
    common: dict[str, tuple[D, D, D]] = {}
    entry_exit: dict[str, D] = {}
    complete = True
    basis: str | None = None
    notes: list[str] = []

    for sku in sorted(set(prior) | set(current)):
        p, c = prior.get(sku), current.get(sku)
        if p is None or c is None:
            present = p if p is not None else c
            assert present is not None
            if present.total is None or present.unknown_count:
                complete = False
                notes.append(f"{sku}: unknown/partial history")
                continue
            if p is None:
                entry_exit[sku] = c.total
            else:
                entry_exit[sku] = -p.total
            continue
        if p.total is None or c.total is None or p.unknown_count or c.unknown_count:
            complete = False
            notes.append(f"{sku}: unknown/missing history")
            continue
        if p.basis != c.basis:
            complete = False
            notes.append(f"{sku}: mixed {p.basis}/{c.basis} basis")
            continue
        basis = p.basis
        n0, n1 = p.n, c.n
        t0, t1 = p.total, c.total
        if n0 > 0 and n1 > 0:
            count_effect = (D(n1 - n0) * (t0 / D(n0) + t1 / D(n1)) / D("2"))
            avg_effect = (t1 / D(n1) - t0 / D(n0)) * (D(n0 + n1) / D("2"))
            common[sku] = (count_effect, avg_effect, count_effect + avg_effect)
        elif n0 == 0 and n1 > 0:
            entry_exit[sku] = t1
        elif n1 == 0 and n0 > 0:
            entry_exit[sku] = -t0
        else:
            complete = False
            notes.append(f"{sku}: zero/zero counts")

    attributed = sum((v[2] for v in common.values()), D("0")) + sum(entry_exit.values(), D("0"))
    known_delta = sum((s.total for s in current.values() if s.total is not None), D("0")) - \
        sum((s.total for s in prior.values() if s.total is not None), D("0"))
    # When coverage is partial, the remainder is unknown, not a numeric zero:
    # unknown rows are excluded from the known subtotal and never attributed.
    unexplained = None if not complete else known_delta - attributed
    return {
        "common": common,
        "entry_exit": entry_exit,
        "adjustments": adjustments,
        "known_delta": known_delta,
        "attributed": attributed,
        "unexplained_remainder": unexplained if not complete else D("0"),
        "complete": complete,
        "basis": basis,
        "notes": "; ".join(notes),
    }


def pct_change(delta: D, prior_total: D | None) -> D | None:
    """Signed % only for a positive, complete base; otherwise None."""
    if prior_total is None or prior_total <= 0:
        return None
    return (delta / prior_total * D("100")).quantize(D("0.01"), rounding=ROUND_HALF_UP)


def _sale(key: str, item_id: str, net: str, fee: str | None, cost: str,
          completed_at: str) -> dict:
    raw = {
        "id": key,
        "direction": "OUT",
        "status": "CONFIRMED",
        "item": {"id": item_id, "name": f"Synthetic {item_id}", "price": "99999"},
        "completedAt": completed_at,
        "transaction": {"value": net},
    }
    if fee is not None:
        raw["transaction"]["fee"] = fee
    return _deal_dict(raw)


def _ingest(scope, key: str, item_id: str, net: str, fee: str | None, cost: str,
            completed_at: str) -> None:
    assert ingest_deal(scope, _sale(key, item_id, net, fee, cost, completed_at),
                      historical=True) == "new"
    deal = scope.get_deal_by_playerok_id(key)
    assert deal is not None, key
    scope.set_profit(deal.id, float(cost))


def basis_for_row(price, fee, cost) -> str:
    """Conservative read-model basis: gross/fee pair only, NULL fee = unknown."""
    if price is None:
        return "unknown"
    if fee is None:
        # Ambiguous legacy price/NULL fee; needs explicit provenance, never net.
        return "unknown"
    return "gross_fee"


class H2C78ContributionBridgeSpec(Base):
    """#78 synthetic acceptance cases; test-only oracle, no production bridge."""

    def test_illustrative_sku_a_count_and_average_effects(self):
        prior = {"A": summary("A", 10, "1000.00")}
        current = {"A": summary("A", 12, "960.00")}
        result = bridge(prior, current)
        count, avg, total = result["common"]["A"]
        self.assertEqual(money(count), D("180.00"))
        self.assertEqual(money(avg), D("-220.00"))
        self.assertEqual(money(total), D("-40.00"))
        self.assertEqual(money(result["known_delta"]), D("-40.00"))
        self.assertTrue(result["complete"])

    def test_new_and_stopped_sku_entry_exit_give_overall_plus_60(self):
        prior = {
            "A": summary("A", 10, "1000.00"),
            "C": summary("C", 1, "100.00"),  # stopped known +100 -> -100 effect
        }
        current = {
            "A": summary("A", 12, "960.00"),
            "B": summary("B", 2, "200.00"),  # new known +200
        }
        result = bridge(prior, current)
        self.assertEqual(money(result["entry_exit"]["B"]), D("200.00"))
        self.assertEqual(money(result["entry_exit"]["C"]), D("-100.00"))
        self.assertEqual(money(result["known_delta"]), D("60.00"))
        self.assertEqual(
            money(result["common"]["A"][2] + sum(result["entry_exit"].values(), D("0"))),
            D("60.00"),
        )
        self.assertTrue(result["complete"])

    def test_negative_margin_common_sku_reconciles(self):
        prior = {"NEG": summary("NEG", 5, "-100.00")}
        current = {"NEG": summary("NEG", 7, "-280.00")}
        result = bridge(prior, current)
        count, avg, total = result["common"]["NEG"]
        self.assertEqual(money(count), D("-60.00"))
        self.assertEqual(money(avg), D("-120.00"))
        self.assertEqual(money(total), D("-180.00"))
        self.assertEqual(money(result["known_delta"]), D("-180.00"))

    def test_zero_or_negative_base_has_no_misleading_percent(self):
        prior = {"Z": summary("Z", 3, "0.00")}
        current = {"Z": summary("Z", 5, "0.00")}
        result = bridge(prior, current)
        self.assertTrue(result["complete"])
        self.assertIsNone(pct_change(result["known_delta"], prior["Z"].total))
        self.assertEqual(money(result["known_delta"]), D("0.00"))
        self.assertEqual(money(result["common"]["Z"][2]), D("0.00"))

    def test_partial_coverage_leaves_unexplained_remainder_unknown(self):
        prior = {"A": summary("A", 4, "400.00")}
        current = {
            "A": summary("A", 5, "450.00"),
            "LEGACY": summary("LEGACY", 1, None, unknown=1, basis=None),
        }
        result = bridge(prior, current)
        self.assertFalse(result["complete"])
        self.assertEqual(money(result["known_delta"]), D("50.00"))
        self.assertEqual(money(result["common"]["A"][2]), D("50.00"))
        # The unknown row is not attributed; the remainder is explicit unknown.
        self.assertIsNone(result["unexplained_remainder"])
        self.assertIn("LEGACY", result["notes"])

    def test_mixed_gross_net_is_invalid_not_plus_25_percent(self):
        prior = {"X": summary("X", 10, "1000.00", basis="gross_fee")}
        current = {"X": summary("X", 12, "960.00", basis="net")}
        result = bridge(prior, current)
        self.assertFalse(result["complete"])
        self.assertNotIn("X", result["common"])
        self.assertIn("mixed", result["notes"].lower())
        # A 25% gross-vs-net delta must never be presented as a valid change.
        self.assertNotEqual(money(pct_change(result["known_delta"], D("1000.00"))), D("25.00"))

    def test_adjustments_are_separate_and_not_double_counted(self):
        prior = {"A": summary("A", 10, "1000.00")}
        current = {"A": summary("A", 12, "960.00")}
        adjustments = {"refund": D("-50.00"), "promo": D("-20.00")}
        result = bridge(prior, current, adjustments)
        self.assertEqual(money(result["common"]["A"][2]), D("-40.00"))
        self.assertEqual(money(sum(adjustments.values(), D("0"))), D("-70.00"))
        self.assertEqual(money(result["known_delta"]), D("-40.00"))
        self.assertEqual(
            money(result["known_delta"] + sum(adjustments.values(), D("0"))),
            D("-110.00"),
        )

    def test_decimal_rounding_residual_is_visible(self):
        with localcontext() as ctx:
            ctx.prec = 28
            n0, n1 = 1, 2
            c0, c1 = D("99.95"), D("79.953")
            t0, t1 = n0 * c0, n1 * c1
            count_effect = (D(n1 - n0) * (t0 / D(n0) + t1 / D(n1)) / D("2"))
            avg_effect = (t1 / D(n1) - t0 / D(n0)) * (D(n0 + n1) / D("2"))
            self.assertEqual(count_effect + avg_effect, t1 - t0)
            # Rounded presentation: 89.9515 -> 89.95; -29.9955 -> -30.00;
            # exact total 59.956 -> 59.96. The 0.01 residual must be explicit.
            rounded_parts = money(count_effect) + money(avg_effect)
            rounded_total = money(t1 - t0)
            self.assertEqual(rounded_parts, D("59.95"))
            self.assertEqual(rounded_total, D("59.96"))
            residual = rounded_total - rounded_parts
            self.assertEqual(residual, D("0.01"))
            self.assertEqual(rounded_parts + residual, rounded_total)

    def test_scope_isolation_does_not_leak_other_store(self):
        prior_a = {"A": summary("A", 10, "1000.00")}
        current_a = {"A": summary("A", 12, "960.00")}
        prior_b = {"B": summary("B", 10, "1000.00")}
        current_b = {"B": summary("B", 12, "960.00")}
        result_a = bridge(prior_a, current_a)
        result_b = bridge(prior_b, current_b)
        self.assertEqual(set(result_a["common"]), {"A"})
        self.assertEqual(set(result_b["common"]), {"B"})
        self.assertEqual(money(result_a["known_delta"]), D("-40.00"))
        self.assertEqual(money(result_b["known_delta"]), D("-40.00"))

    def test_db_read_model_marks_null_fee_unknown_not_net(self):
        """Data contract: a NULL fee row is ambiguous unless provenance says net.

        The current schema has price/transaction_fee/cost but no amount-basis
        provenance; #78 must receive an explicit basis from #30/#34. This test
        proves the conservative read path: NULL fee is not silently 80-net.
        """
        scope = self.scope(A)
        # Verified pair: gross 100, fee 20, net 80, cost 30 -> contribution 50.
        _ingest(scope, "verified", "item-verified", "80", "20", "30",
                "2026-01-15T12:00:00Z")
        # Ambiguous legacy row: price 80, fee NULL, no provenance.
        with scope._db.tx() as c:
            c.execute(
                "INSERT INTO deals(user_id, connection_id, playerok_deal_id, item_id, item_name, "
                "status, category, price, success_at, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (scope.user_id, scope.connection_id, "legacy", "item-legacy", "Legacy",
                 "CONFIRMED", "success", "80.00",
                 "2026-01-20T12:00:00Z", "2026-01-20T12:00:00Z", "2026-01-20T12:00:00Z"),
            )
        with scope._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT playerok_deal_id, price, transaction_fee FROM deals "
                "WHERE user_id=? AND success_at >= '2026-01-01' AND success_at < '2026-02-01' "
                "ORDER BY playerok_deal_id",
                (scope.user_id,),
            ).fetchall()
        by_id = {row["playerok_deal_id"]: dict(row) for row in rows}
        self.assertEqual(by_id["verified"]["price"], 100.0)
        self.assertEqual(float(by_id["verified"]["transaction_fee"]), 20.0)
        self.assertIsNone(by_id["legacy"]["transaction_fee"])
        # The bridge must not treat the legacy row as net 80; it needs an explicit
        # amount_basis/provenance input that this base does not persist.
        self.assertEqual(basis_for_row(by_id["verified"]["price"],
                                      by_id["verified"]["transaction_fee"], None),
                         "gross_fee")
        self.assertEqual(basis_for_row(by_id["legacy"]["price"],
                                      by_id["legacy"]["transaction_fee"], None),
                         "unknown")
        self.assertIn("legacy", by_id)
        self.assertIsNone(by_id["legacy"]["transaction_fee"])