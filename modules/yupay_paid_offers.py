"""Current authenticated YuPay voucher offers for dual-reviewed card rules.

This read adapter connects durable exact SKU mappings to the cost planner.
It never creates a hold, enables a rule, or submits an order. Only the
owner-attested funding basis is used; seller catalogue/cache is not a quote.
"""
from dataclasses import dataclass
import json

from modules.auto_procurement_plan import ApprovedRule, FundedOffer
from modules.auto_procurement_rules import AutoRuleStore, operator_revision
from modules.procurement_quote import PriceEvidence
from modules.yupay_operator_funding import OperatorFunding
from plugins.order_contracts import require
from plugins.order_journal import digest
from plugins.yupay_live_contract import usd
from plugins.yupay_merchant_transport import YuPayMerchantTransport


@dataclass(frozen=True)
class PaidOfferRead:
    rule: ApprovedRule
    offers: tuple[FundedOffer, ...]
    policy_id: str
    observed_at: int


class PaidVoucherOfferReader:
    def __init__(self, perms, secrets, *, transport_factory=YuPayMerchantTransport):
        self.perms, self.repo, self.secrets = perms, perms.repo, secrets
        self.rules = AutoRuleStore(perms)
        self.funding = OperatorFunding(perms, secrets, transport_factory=transport_factory)
        self.transport_factory = transport_factory

    def _now(self):
        return int(self.repo.clock().timestamp())

    def _snapshot(self, actor, rule_id, listing_proof):
        require(self.perms.config.mock_mode is False, "mock_disabled")
        rule = self.rules.reviewed(actor, rule_id, listing_proof)
        owner, ref = self.funding._owner(self.perms.config.owner_telegram_id)
        policy = self.funding.current()
        require(rule.product.fulfillment == "voucher_code" and
                policy["owner_user_id"] == owner.id and policy["operator_key_ref"] == ref,
                "paid_offer_scope")
        with self.repo.db.tx(write=False) as c:
            row, payload = self.rules._read(c, rule_id)
            require(row["payload_digest"] == rule.rule_revision, "rule_changed")
            self.rules._current(c, row)
            self.rules._check_listing(c, row, payload, listing_proof)
            self.rules._routes_current(c, owner, rule.routes)
            self.rules._mapping_routes_current(c, row, payload, rule.routes, strict_requests=True)
            mappings = []
            for route in rule.routes:
                require(route.provider == "yupay_reseller" and route.operator_account == policy["merchant_id"]
                        and route.credential_revision == operator_revision(owner.id, route.provider,
                            route.operator_account, ref), "paid_offer_scope")
                mid = route.identity_reference.removeprefix("mapping:")
                record = c.execute("SELECT payload_json,expires_at FROM auto_procurement_identity_mappings WHERE mapping_id=?",
                                   (mid,)).fetchone()
                data = json.loads(record["payload_json"])
                mappings.append((route, data["operator"], record["expires_at"]))
        return rule, owner.id, ref, policy, tuple(mappings)

    @staticmethod
    def _price(data, mapped, route, observed, expires):
        require(type(data.get("brand")) is dict and data["brand"].get("slug") == mapped["brand"]
                and data["brand"].get("region") == mapped["region"], "voucher_brand_changed")
        rows = [row for row in data["skus"] if type(row) is dict and row.get("sku_id") == route.sku]
        require(len(rows) == 1, "voucher_sku_changed")
        row = rows[0]
        require(row.get("name") == mapped["name"] and "fields" in row and row["fields"] in (None, [])
                and row.get("currency", "USD") == "USD" and type(row.get("in_stock")) is bool,
                "voucher_identity_changed")
        stock = row.get("stock")
        require(stock is None or type(stock) is int and stock >= 0, "voucher_stock_unknown")
        if row["in_stock"] is not True or stock == 0:
            return None
        amount = format(usd(row.get("price_usd")), "f")
        return PriceEvidence(route.provider, route.sku, amount, "USD", "provider_quote",
                             observed, expires, True, True,
                             digest([route.identity_reference, mapped["brand"], route.sku, amount, observed]))

    def read(self, actor, rule_id, listing_proof):
        before = self._snapshot(actor, rule_id, listing_proof)
        rule, owner_id, ref, policy, mappings = before
        def current():
            require(self._snapshot(actor, rule_id, listing_proof) == before, "paid_offer_scope_changed")

        key = self.secrets.get(ref, owner_id)
        current()
        start = self._now()
        items = []
        with self.transport_factory(key) as transport:
            current()
            profile = transport.read_profile()
            current()
            require(profile["merchant_id"] == policy["merchant_id"], "paid_operator_changed")
            profile_at = self._now()
            brands = {}
            for route, mapped, mapping_expires in mappings:
                if mapped["brand"] not in brands:
                    current()
                    data = transport.brand("vouchers", mapped["brand"])
                    current()
                    brands[mapped["brand"]] = (data, self._now())
                data, observed = brands[mapped["brand"]]
                expires = min(observed+60, policy["expires_at"], mapping_expires)
                price = self._price(data, mapped, route, observed, expires)
                if price is not None:
                    items.append((route, price))
        current()
        now = self._now()
        require(0 <= now-start <= 60 and 0 <= now-profile_at <= 60, "paid_offer_stale")
        with self.repo.db.tx(write=False) as c:
            # Verify actual shared merchant balance against both order journals.
            owner = self.perms.require_owner(self.perms.config.owner_telegram_id)
            require(owner.id == owner_id and self.rules._seller(actor).user_id == rule.user_id,
                    "paid_offer_scope_changed")
            self.funding._current(c, owner, ref)
            row, payload = self.rules._read(c, rule_id)
            require(row["payload_digest"] == rule.rule_revision, "rule_changed")
            self.rules._current(c, row)
            self.rules._check_listing(c, row, payload, listing_proof)
            self.rules._routes_current(c, owner, rule.routes)
            self.rules._mapping_routes_current(c, row, payload, rule.routes, strict_requests=True)
            latest = c.execute("SELECT policy_id FROM yupay_operator_funding_policies WHERE owner_user_id=? "
                               "ORDER BY observed_at DESC,rowid DESC LIMIT 1", (owner_id,)).fetchone()
            require(latest and latest["policy_id"] == policy["policy_id"], "funding_changed")
            OperatorFunding.verify_deposit(c, policy, profile["balance_usd"])
        fx, charges = self.funding.quote_inputs(policy)
        available = usd(profile["balance_usd"], allow_zero=True, cents=False)
        offers = tuple(FundedOffer(route, rule.product, price, fx, charges,
                       digest([policy["policy_id"], profile["merchant_id"], profile_at, price.reference]),
                       profile_at, available >= usd(price.amount), True)
                       for route, price in items if price.expires_at > now)
        return PaidOfferRead(rule, offers, policy["policy_id"], now)
