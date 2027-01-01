"""Seller-wide, confirmed journal only. Read authorization and history in one snapshot."""
from collections import deque

MAX_MINOR = 2**53 - 1
HISTORY_LIMIT = 50


def _empty(status, currency=None):
    return dict(status=status, currency=currency, available_minor=None, reserved_minor=None,
                spent_minor=None, history=None if status == "unknown" else [], has_more=False)


def _snapshot(currency, rows):
    if currency != "RUB":
        return _empty("unknown")
    available = reserved = spent = 0
    holds = {}
    captures = {}
    history = deque(maxlen=HISTORY_LIMIT + 1)
    for row in rows:
        kind, amount, ref = row["kind"], row["amount_minor"], row["reservation"]
        if row["currency"] != currency or type(amount) is not int or not 0 < amount <= MAX_MINOR:
            return _empty("unknown")
        if kind == "credit":
            available += amount
        elif kind == "refund" and captures.pop(ref, None) == amount:
            available += amount
            spent -= amount
        elif kind == "hold" and ref not in holds and amount <= available:
            holds[ref] = amount
            available -= amount
            reserved += amount
        elif kind in ("capture", "release") and holds.pop(ref, None) == amount:
            reserved -= amount
            if kind == "capture":
                captures[ref] = amount
                spent += amount
            else:
                available += amount
        else:
            return _empty("unknown")
        if max(available + reserved, spent) > MAX_MINOR:
            return _empty("unknown")
        history.appendleft(dict(kind=kind, amount_minor=amount, recorded_at=row["recorded_at"]))
    if not history:
        return _empty("unfunded", currency)
    return dict(status="ready", currency=currency, available_minor=available, reserved_minor=reserved,
                spent_minor=spent, history=list(history)[:HISTORY_LIMIT], has_more=len(history) > HISTORY_LIMIT)


def seller_balance(c, user_id):
    account = c.execute(
        "SELECT currency FROM procurement_accounts WHERE user_id=?", (user_id,)
    ).fetchone()
    if account is None:
        return _empty("not_configured")
    return _snapshot(account["currency"], c.execute(
        "SELECT e.currency,CASE WHEN r.outcome='REFUNDED' AND e.kind='credit' THEN 'refund' ELSE e.kind END kind,"
        "e.amount_minor,COALESCE(e.reservation,r.purchase_id) reservation,e.recorded_at "
        "FROM procurement_entries e LEFT JOIN procurement_proofs r ON r.entry_id=e.id "
        "WHERE e.user_id=? ORDER BY e.id", (user_id,)))


class ScopeProcurementMixin:
    def procurement_balance(self, *, actor_telegram_id: int | None = None) -> dict:
        """Read the seller account, independent of Playerok connectivity."""
        with self._db.tx(write=False) as c:
            if actor_telegram_id is not None and not c.execute(
                "WITH seller(user_id,telegram_id,status) AS (SELECT id,telegram_id,status FROM users) "
                "SELECT 1 FROM seller WHERE user_id=? AND telegram_id=? AND status='active'",
                (self.user_id, actor_telegram_id)
            ).fetchone():
                raise PermissionError("Баланс закупок доступен только владельцу.")
            return seller_balance(c, self.user_id)
