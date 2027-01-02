"""Internal owner-attested actual funding cost, distinct from seller balance.

No initiation of payments, no provider POST. The owner explicitly attests
that the recorded external receipt covers the entire current USD deposit;
we do not infer acquisition cost from a spot FX rate or a browser estimate.
"""
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_CEILING, localcontext
import re
import json
import uuid

from database.repositories.scope_procurement import MAX_MINOR
from modules.procurement_quote import FXEvidence, Charges
from plugins.order_contracts import require, token
from plugins.order_journal import digest
from plugins.yupay_live_contract import usd
from plugins.yupay_merchant_transport import YuPayMerchantTransport


@dataclass(frozen=True)
class FundingAttestation:
    receipt_id: str
    funded_usd: str
    paid_rub_minor: int
    supplier_minor: int
    supplier_bps: int
    markup_minor: int
    markup_bps: int
    expires_at: int
    attestation: str

    def rate(self):
        require(token(self.receipt_id) and self.attestation=="external_funding_received_and_checked_full_deposit",
                "funding_attestation")
        require(type(self.paid_rub_minor) is int and 0<self.paid_rub_minor<=MAX_MINOR
                and all(type(x) is int and 0<=x<=MAX_MINOR for x in (self.supplier_minor,self.markup_minor))
                and all(type(x) is int and 0<=x<=10000 for x in (self.supplier_bps,self.markup_bps))
                and type(self.expires_at) is int,"funding_terms")
        amount=usd(self.funded_usd,cents=False)
        with localcontext() as ctx:
            ctx.prec=70
            rate=(Decimal(self.paid_rub_minor)/100/amount).quantize(Decimal("0.0000000001"),rounding=ROUND_CEILING)
        text=format(rate,"f")
        require(bool(re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,10})?",text)) and rate>0,"funding_rate")
        return text


class OperatorFunding:
    def __init__(self,perms,secrets,*,transport_factory=YuPayMerchantTransport):
        self.perms,self.repo,self.secrets=perms,perms.repo,secrets
        self.transport_factory=transport_factory

    def _owner(self,actor):
        owner=self.perms.require_owner(actor)
        require(self.perms.config.mock_mode is False,"mock_disabled")
        row=self.repo.scope(owner.id).get_plugin_connection("yupay_reseller")
        require(row and row["status"]=="active" and row["user_id"]==owner.id and row["secret_ref"],"operator_missing")
        return owner,row["secret_ref"]

    def _current(self,c,owner,ref):
        require(self.perms.config.mock_mode is False and self.perms.config.owner_telegram_id==owner.telegram_id,
                "operator_changed")
        require(c.execute("SELECT 1 FROM users u JOIN plugin_connections pc ON pc.user_id=u.id "
                          "WHERE u.id=? AND u.telegram_id=? AND u.status='active' AND pc.plugin_key='yupay_reseller' "
                          "AND pc.secret_ref=? AND pc.status='active'",(owner.id,owner.telegram_id,ref)).fetchone(),
                "operator_changed")

    def _profile(self,owner,ref):
        key=self.secrets.get(ref,owner.id)
        with self.transport_factory(key) as transport:
            # The credential lookup and transport construction may race with
            # owner replacement, disconnection or credential rotation.
            with self.repo.db.tx(write=False) as c:
                self._current(c,owner,ref)
            profile=transport.read_profile()
            with self.repo.db.tx(write=False) as c:
                self._current(c,owner,ref)
            return profile

    @staticmethod
    def _profile_revision(owner, ref, profile, observed_at):
        return digest([owner.id, ref, profile["merchant_id"], profile["balance_usd"], observed_at])

    def inspect(self,actor):
        """Explicit owner-only read of saved V2 merchant and USD deposit."""
        owner,ref=self._owner(actor)
        profile=self._profile(owner,ref)
        observed_at=int(self.repo.clock().timestamp())
        status,details="not_configured",None
        with self.repo.db.tx(write=False) as c:
            self._current(c,owner,ref)
            row=c.execute("SELECT * FROM yupay_operator_funding_policies WHERE owner_user_id=? "
                          "ORDER BY observed_at DESC,rowid DESC LIMIT 1",(owner.id,)).fetchone()
            if row:
                if row["operator_key_ref"]!=ref or row["merchant_id"]!=profile["merchant_id"]:
                    status="operator_changed"
                elif observed_at>=row["expires_at"]:
                    status="expired"
                else:
                    try:
                        self.verify_deposit(c,row,profile["balance_usd"])
                        status="owner_attested"
                        details={k:row[k] for k in ("fx_rub_per_usd","supplier_minor","supplier_bps",
                                                   "markup_minor","markup_bps","expires_at")}
                    except ValueError as error:
                        status=("order_unresolved" if str(error)=="merchant_order_unresolved"
                                else "balance_unreconciled")
        return dict(profile, currency="USD", observed_at=observed_at,
                    profile_revision=self._profile_revision(owner,ref,profile,observed_at),
                    scope="owner_saved_connection",can_submit=False,
                    funding_status=status,funding_policy=details)

    @staticmethod
    def _checkpoint(c):
        # Before the authenticated profile read, record the durable operation
        # boundary; never attest a new baseline while an order is ambiguous.
        require(not c.execute("SELECT 1 FROM yupay_live_manual_orders WHERE state IN ('unknown','pending') LIMIT 1").fetchone(),
                "merchant_order_unresolved")
        return c.execute("SELECT coalesce(max(rowid),0) FROM yupay_live_manual_orders").fetchone()[0]

    @staticmethod
    def _paid_checkpoint(c):
        require(not c.execute("SELECT 1 FROM yupay_paid_voucher_orders WHERE state IN ('unknown','pending') LIMIT 1").fetchone(),
                "merchant_order_unresolved")
        return c.execute("SELECT coalesce(max(rowid),0) FROM yupay_paid_voucher_orders").fetchone()[0]

    @staticmethod
    def verify_deposit(c, policy, actual_balance):
        """Block unknown external activity and simultaneous claims on the same merchant.

        This is an accounting consistency check, not proof of bank funding;
        net-zero external activity still needs provider ledger or owner audit.
        """
        require(not c.execute("SELECT 1 FROM yupay_live_manual_orders WHERE merchant_id=? "
                              "AND state IN ('unknown','pending') LIMIT 1",(policy["merchant_id"],)).fetchone(),
                "merchant_order_unresolved")
        require(not c.execute("SELECT 1 FROM yupay_paid_voucher_orders WHERE merchant_id=? "
                              "AND state IN ('unknown','pending') LIMIT 1",(policy["merchant_id"],)).fetchone(),
                "merchant_order_unresolved")
        expected=usd(policy["opening_balance_usd"],allow_zero=True,cents=False)
        rows=c.execute("SELECT pin_json FROM yupay_live_manual_orders WHERE merchant_id=? AND rowid>? "
                       "AND state='delivered'",(policy["merchant_id"],policy["order_checkpoint"])).fetchall()
        rows+=c.execute("SELECT pin_json FROM yupay_paid_voucher_orders WHERE merchant_id=? AND rowid>? "
                        "AND state='delivered'",(policy["merchant_id"],policy["paid_order_checkpoint"])).fetchall()
        for row in rows:
            try:
                charged=usd(json.loads(row["pin_json"])["charged_usd"])
            except (TypeError,ValueError,KeyError):
                raise ValueError("deposit_evidence_missing") from None
            expected-=charged
        require(expected>=0 and usd(str(actual_balance),allow_zero=True,cents=False)==expected,"deposit_provenance")

    def attest(self,actor,terms: FundingAttestation, *, profile_confirmation=None):
        """Record explicit checked funding evidence; never credit seller money."""
        owner,ref=self._owner(actor)
        require(type(terms) is FundingAttestation,"funding_terms")
        rate=terms.rate()
        now=int(self.repo.clock().timestamp())
        require(now<terms.expires_at<=now+7*86400,"funding_expiry")
        with self.repo.db.tx(write=False) as c:
            self._current(c,owner,ref)
            checkpoint=self._checkpoint(c)
            paid_checkpoint=self._paid_checkpoint(c)
        profile=self._profile(owner,ref)
        now=int(self.repo.clock().timestamp())
        def check_confirmation():
            if profile_confirmation is not None:
                observed,revision=profile_confirmation
                current=int(self.repo.clock().timestamp())
                require(type(observed) is int and 0<=current-observed<=300
                        and type(revision) is str and len(revision)==64
                        and revision==self._profile_revision(owner,ref,profile,observed),
                        "profile_changed_or_expired")
        check_confirmation()
        merchant=profile["merchant_id"]
        deposit=usd(profile["balance_usd"],allow_zero=True,cents=False)
        funded=usd(terms.funded_usd,cents=False)
        require(0<deposit<=funded,"deposit_provenance")
        canonical=format(funded.normalize(),"f")
        opening=format(deposit.normalize(),"f")
        identity=[owner.id,ref,merchant,opening,checkpoint,asdict(terms)|{"funded_usd":canonical}]
        if paid_checkpoint:
            identity.append(["paid_order_checkpoint",paid_checkpoint])
        fingerprint=digest(identity)
        policy_id=uuid.uuid4().hex
        with self.repo.db.tx(durable=True) as c:
            self._current(c,owner,ref)
            check_confirmation()
            require(self._checkpoint(c)==checkpoint and self._paid_checkpoint(c)==paid_checkpoint,"merchant_orders_changed")
            require(self.repo.clock().timestamp()<terms.expires_at,"funding_expiry")
            prior=c.execute("SELECT * FROM yupay_operator_funding_policies "
                            "WHERE owner_user_id=? AND receipt_id=? ORDER BY observed_at DESC,rowid DESC LIMIT 1",
                            (owner.id,terms.receipt_id)).fetchone()
            if prior:
                require((prior["merchant_id"],prior["funded_usd"],prior["paid_rub_minor"]) ==
                        (merchant,canonical,terms.paid_rub_minor),"funding_receipt_conflict")
                latest=c.execute("SELECT policy_id FROM yupay_operator_funding_policies WHERE owner_user_id=? "
                                 "ORDER BY observed_at DESC,rowid DESC LIMIT 1",(owner.id,)).fetchone()
                require(latest and latest["policy_id"]==prior["policy_id"],"funding_receipt_superseded")
                # Renewal of an already consumed receipt must retain its
                # proven remaining USD, not turn unexplained replenishment
                # into a new baseline. Works even with rotated credentials.
                self.verify_deposit(c,prior,opening)
            replay=c.execute("SELECT policy_id FROM yupay_operator_funding_policies WHERE fingerprint=?",(fingerprint,)).fetchone()
            if replay:
                policy_id=replay["policy_id"]
            else:
                c.execute("INSERT INTO yupay_operator_funding_policies(policy_id,owner_user_id,owner_telegram_id,merchant_id,"
                          "operator_key_ref,receipt_id,funded_usd,opening_balance_usd,order_checkpoint,paid_rub_minor,fx_rub_per_usd,supplier_minor,supplier_bps,"
                          "markup_minor,markup_bps,observed_at,expires_at,fingerprint,paid_order_checkpoint) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (policy_id,owner.id,owner.telegram_id,merchant,ref,terms.receipt_id,canonical,opening,checkpoint,terms.paid_rub_minor,
                           rate,terms.supplier_minor,terms.supplier_bps,terms.markup_minor,terms.markup_bps,now,terms.expires_at,fingerprint,paid_checkpoint))
        return {"policy_id":policy_id,"merchant_id":merchant,"fx_rub_per_usd":rate,"expires_at":terms.expires_at,
                "source":"owner_attested_external_funding","can_submit":False}

    def current(self):
        """Internal quote adapter only; never choose an older policy after expiry/rotation."""
        owner,ref=self._owner(self.perms.config.owner_telegram_id)
        with self.repo.db.tx(write=False) as c:
            self._current(c,owner,ref)
            row=c.execute("SELECT * FROM yupay_operator_funding_policies WHERE owner_user_id=? "
                          "ORDER BY observed_at DESC,rowid DESC LIMIT 1",(owner.id,)).fetchone()
            require(row and row["operator_key_ref"]==ref and self.repo.clock().timestamp()<row["expires_at"],"funding_not_current")
            return dict(row)

    @staticmethod
    def quote_inputs(row):
        """Already attested server record. Do not pass client-provided dictionaries here."""
        fx=FXEvidence("USD",row["fx_rub_per_usd"],"verified_funding",row["observed_at"],row["expires_at"],row["policy_id"])
        charges=Charges(row["supplier_minor"],row["supplier_bps"],0,True,row["markup_minor"],row["markup_bps"],
                        "verified_policy",row["observed_at"],row["expires_at"],row["policy_id"])
        return fx,charges
