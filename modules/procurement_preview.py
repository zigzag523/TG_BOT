"""Manual preview only. No supplier submits, balances, credentials or Playerok calls."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from typing import Iterable

from core.permissions import AccessDenied, UserContext
from modules.procurement_sandbox.contracts import Offer, Product, Result, Rule, eligible, identifier, money

PRODUCTS = {
    "demo-60": Product("Demo", "voucher", 60, "points", "GLOBAL", "Web", "code", "standard", "single"),
    "demo-120": Product("Demo", "voucher", 120, "points", "GLOBAL", "Web", "code", "fast", "single"),
}
SHARED_SKUS = {
    "demo-60": (("Demo-A", "a60"), ("Demo-B", "b60"), ("Demo-C", "c60")),
    "demo-120": (("Demo-A", "a120"), ("Demo-B", "b120"), ("Demo-C", "c120")),
}
TTL = 60


def _ranked(rule: Rule, offers: Iterable[Offer], now: int) -> list[Offer]:
    if type(now) is not int or now <= 0:
        return []
    rule.validate()
    valid = [o for o in offers if type(o) is Offer and eligible(rule, (o.provider, o.sku), o, now)]
    return sorted(valid, key=lambda o: (o.total, o.provider, o.sku, o.version))


def select_offer(rule: Rule, offers: Iterable[Offer], *, now: int, ceiling: int,
                 policy: str = "STOP", attempts: Iterable[tuple[str, Result]] = ()) -> Offer | None:
    """Use only trusted, reconciled attempts for this order. No supplier retries."""
    if not money(ceiling) or policy not in ("STOP", "NEXT"):
        return None
    tried = set()
    for provider, result in attempts:
        if (policy != "NEXT" or not identifier(provider) or provider in tried
                or not isinstance(result, Result) or result.state not in ("DECLINED", "REFUNDED")):
            return None
        tried.add(provider)
    return next((o for o in _ranked(rule, offers, now)
                 if o.provider not in tried and o.total <= min(ceiling, rule.max_minor)), None)


def _fixtures(name, now):
    product = PRODUCTS[name]
    first, second, reference = SHARED_SKUS[name]
    start = now - now % TTL
    primary = Offer(*first, product, 80, 28, 2, "RUB", True, True, True, start, start + TTL, "v1")
    other = replace(primary, provider=second[0], sku=second[1], base=90, fee=8, available=name == "demo-60")
    return [primary, other, replace(primary, provider=reference[0], sku=reference[1], base=1, confirmed=False)]


def preview(ctx: UserContext, body: dict, now: int) -> dict:
    cid = ctx.scope.connection_id
    connection = ctx.scope.get_connection(cid) if cid else None
    if ctx.team_role is not None or not connection or connection.status != "active":
        raise AccessDenied("shop_required", "Нужен владелец активного магазина.")
    name, ceiling, policy = body.get("product"), body.get("ceiling"), body.get("policy", "STOP")
    if (set(body) - {"product", "ceiling", "policy"} or not isinstance(name, str) or name not in PRODUCTS
            or type(ceiling) is not int or not 0 < ceiling <= 10**9 or policy not in ("STOP", "NEXT")):
        raise ValueError("invalid_mock_preview")
    product = PRODUCTS[name]
    # One synthetic unit per preview. V2-C uses the RUB scale internally.
    rule = Rule(product, SHARED_SKUS[name], ceiling, ceiling, 1)
    offers = _fixtures(name, now)
    ranked = _ranked(rule, offers, now)
    best = select_offer(rule, ranked, now=now, ceiling=ceiling, policy=policy)
    snapshot = [ctx.user_id, cid, connection.playerok_account_id, name, ceiling, policy, [asdict(o) for o in ranked]]
    version = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    rows = [dict(provider=o.provider, total=o.total, base=o.base, fee=o.fee, markup=o.markup,
                 expires_at=min(o.observed_at + TTL, o.expires_at), within_limit=o.total <= ceiling)
            for o in ranked]
    if not ranked:
        message = "Полная цена или наличие не подтверждены."
    elif not best:
        message = "Полная цена выше лимита."
    elif len(ranked) == 1:
        message = "Доступный вариант."
    else:
        message = "Минимальная полная цена среди проверенных предложений."
    return dict(demo=True, source="shared_mock", notice="Демо — деньги не списываются", currency="TEST", product=name,
                details=asdict(product), ceiling=ceiling, policy=policy, version=version, message=message,
                checked=len(offers), eligible=len(rows), recommended=rows[0] if best else None,
                alternatives=rows[1:] if best else rows, can_submit=False)
