"""Dormant server-owned rule versions and dual explicit approvals.

Evidence must be produced by trusted, authenticated detail/contract adapters,
never reconstructed from titles, comparison references or browser claims.
No supplier/network calls, HTTP route, enable action, reserve or fulfillment.
"""
from dataclasses import asdict, dataclass
import json
from uuid import uuid4

from core.permissions import Feature
from modules.auto_procurement_plan import ProductIdentity, ApprovedRoute, ApprovedRule, _minor, _ref, _revision
from modules.catalogue_selection import catalogue_binding_digest
from plugins.order_contracts import require, token
from plugins.order_journal import digest


def seller_revision(user_id,connection_id,account_id,ref):
    return digest(["playerok",user_id,connection_id,account_id,ref])


def operator_revision(user_id,provider,account_id,ref):
    return digest(["operator",user_id,provider,account_id,ref])


@dataclass(frozen=True)
class ListingProof:
    user_id: int
    connection_id: int
    account_id: str
    item_id: str
    listing_revision: str
    seller_credential_revision: str
    product: ProductIdentity
    observed_at: int
    source: str
    quantity_item: bool

    def valid(self,now):
        return (type(self) is ListingProof and self.source=="authenticated_listing_detail"
                and self.quantity_item is False and _minor(self.user_id,1) and _minor(self.connection_id,1)
                and _ref(self.account_id) and _ref(self.item_id) and _revision(self.listing_revision)
                and _revision(self.seller_credential_revision) and type(self.product) is ProductIdentity
                and self.product.valid() and type(self.observed_at) is int and 0<=now-self.observed_at<=60)


@dataclass(frozen=True)
class RouteProof:
    route: ApprovedRoute
    product: ProductIdentity
    operator_user_id: int
    observed_at: int
    source: str


@dataclass(frozen=True)
class RuleTerms:
    max_minor: int
    min_profit_minor: int
    daily_minor: int
    daily_count: int
    max_paid_age_seconds: int
    fallback: str

    def valid(self):
        return (all(_minor(x,1) for x in (self.max_minor,self.daily_minor,self.daily_count))
                and _minor(self.min_profit_minor) and type(self.max_paid_age_seconds) is int
                and 0<self.max_paid_age_seconds<=7*86400 and self.fallback in ("STOP","NEXT"))


class AutoRuleStore:
    def __init__(self,perms):
        self.perms,self.repo=perms,perms.repo

    def _now(self):
        return int(self.repo.clock().timestamp())

    def _seller(self,actor):
        ctx=self.perms.authorize(actor,Feature.PLUGINS,audit=False)
        require(ctx.team_role is None,"seller_owner_required")
        for feature in (Feature.ITEMS_LIST,Feature.PROFIT,Feature.AUTO_DELIVERY):
            other=self.perms.authorize(actor,feature,audit=False)
            require(other.team_role is None and other.user_id==ctx.user_id,"seller_grants_changed")
        return ctx

    def _bound(self,c,user_id,actor,connection_id,account_id,revision):
        row=c.execute("SELECT p.encrypted_credentials_reference AS ref FROM playerok_connections p "
                      "JOIN users u ON u.id=p.user_id WHERE p.user_id=? AND u.telegram_id=? AND u.status='active' "
                      "AND p.id=? AND p.playerok_account_id=? AND p.connection_status='active'",
                      (user_id,actor,connection_id,account_id)).fetchone()
        require(row and row["ref"] and seller_revision(user_id,connection_id,account_id,row["ref"])==revision,
                "listing_connection_changed")

    @staticmethod
    def _identity(proof):
        return dict(user_id=proof.user_id,connection_id=proof.connection_id,account_id=proof.account_id,
                    item_id=proof.item_id,listing_revision=proof.listing_revision,
                    seller_credential_revision=proof.seller_credential_revision,product=asdict(proof.product))

    @staticmethod
    def _public(row):
        return dict(rule_id=row["rule_id"],version=row["version"],revision=row["payload_digest"],
                    state="disabled",can_submit=False)

    def _read(self,c,rule_id):
        row=c.execute("SELECT * FROM auto_procurement_rule_versions WHERE rule_id=?",(rule_id,)).fetchone()
        require(row,"rule_unknown")
        payload=json.loads(row["payload_json"])
        require(digest(payload)==row["payload_digest"] and payload["listing"]["user_id"]==row["user_id"]
                and payload["listing"]["connection_id"]==row["connection_id"]
                and payload["listing"]["account_id"]==row["account_id"]
                and payload["listing"]["item_id"]==row["item_id"],"rule_corrupt")
        return row,payload

    def _current(self,c,row):
        slot=c.execute("SELECT current_rule_id,stopped FROM auto_procurement_rule_slots "
                       "WHERE user_id=? AND account_id=? AND item_id=?",(row["user_id"],row["account_id"],row["item_id"])).fetchone()
        require(slot and slot["current_rule_id"]==row["rule_id"] and slot["stopped"]==1,"rule_superseded")

    def _check_listing(self,c,row,payload,proof):
        require(type(proof) is ListingProof and proof.valid(self._now())
                and self._identity(proof)==payload["listing"],"listing_proof_changed")
        self._bound(c,row["user_id"],row["telegram_id"],row["connection_id"],row["account_id"],proof.seller_credential_revision)

    def save_draft(self,actor,proof:ListingProof,terms:RuleTerms,routes:tuple[ApprovedRoute,...],*,request_key,confirm=False,strict_mapping_requests=False):
        ctx=self._seller(actor)
        now=self._now()
        require(type(proof) is ListingProof and proof.valid(now) and ctx.user_id==proof.user_id
                and ctx.scope.connection_id==proof.connection_id and type(terms) is RuleTerms and terms.valid()
                and type(routes) is tuple and 1<=len(routes)<=32
                and all(type(x) is ApprovedRoute and x.valid() for x in routes)
                and len({x.key() for x in routes})==len(routes)
                and token(request_key) and 16<=len(request_key)<=128 and type(confirm) is bool
                and type(strict_mapping_requests) is bool,"invalid_rule_draft")
        payload=dict(listing=self._identity(proof),terms=asdict(terms),routes=[asdict(x) for x in routes])
        revision=digest(payload)
        with self.repo.db.tx(durable=True) as c:
            current=self._seller(actor)
            require(current.user_id==ctx.user_id and current.scope.connection_id==proof.connection_id
                    and proof.valid(self._now()),"seller_grants_changed")
            self._bound(c,ctx.user_id,actor,proof.connection_id,proof.account_id,proof.seller_credential_revision)
            if strict_mapping_requests:
                owner=self.perms.require_owner(self.perms.config.owner_telegram_id)
                self._routes_current(c,owner,routes)
                self._mapping_routes_current(c,dict(user_id=ctx.user_id,connection_id=proof.connection_id,
                      account_id=proof.account_id,item_id=proof.item_id),payload,routes,strict_requests=True)
            old=c.execute("SELECT * FROM auto_procurement_rule_versions WHERE user_id=? AND request_key=?",
                          (ctx.user_id,request_key)).fetchone()
            if old:
                require(old["payload_digest"]==revision,"rule_request_conflict")
                if confirm:
                    self._current(c,old)
                    return self._approval(c,old,"seller",actor,"seller-exact-confirmation")
                return self._public(old)
            if strict_mapping_requests:
                count=c.execute("SELECT COUNT(*) FROM auto_procurement_rule_versions WHERE user_id=? AND created_at>?",
                                (ctx.user_id,self._now()-86400)).fetchone()[0]
                require(count<50,"rule_draft_capacity")
            version=c.execute("SELECT coalesce(max(version),0)+1 FROM auto_procurement_rule_versions "
                              "WHERE user_id=? AND account_id=? AND item_id=?",
                              (ctx.user_id,proof.account_id,proof.item_id)).fetchone()[0]
            rid=uuid4().hex
            c.execute("INSERT INTO auto_procurement_rule_versions(rule_id,user_id,telegram_id,connection_id,account_id,"
                      "item_id,version,request_key,payload_json,payload_digest,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (rid,ctx.user_id,actor,proof.connection_id,proof.account_id,proof.item_id,version,request_key,
                       json.dumps(payload,sort_keys=True,separators=(",",":")),revision,now))
            slot=c.execute("SELECT current_rule_id FROM auto_procurement_rule_slots WHERE user_id=? AND account_id=? AND item_id=?",
                           (ctx.user_id,proof.account_id,proof.item_id)).fetchone()
            if slot:
                c.execute("UPDATE auto_procurement_rule_slots SET current_rule_id=?,stopped=1,stopped_at=?,stopped_by=?,stop_generation=stop_generation+1 "
                          "WHERE user_id=? AND account_id=? AND item_id=?",
                          (rid,now,actor,ctx.user_id,proof.account_id,proof.item_id))
            else:
                c.execute("INSERT INTO auto_procurement_rule_slots(user_id,account_id,item_id,current_rule_id,stopped,stopped_at,stopped_by)"
                          " VALUES(?,?,?,?,1,?,?)",(ctx.user_id,proof.account_id,proof.item_id,rid,now,actor))
            if confirm:
                row,_=self._read(c,rid)
                return self._approval(c,row,"seller",actor,"seller-exact-confirmation")
            return dict(rule_id=rid,version=version,revision=revision,state="disabled",can_submit=False)

    def _approval(self,c,row,role,actor,ref):
        prior=c.execute("SELECT actor_telegram_id,payload_digest,evidence_reference FROM auto_procurement_rule_approvals "
                        "WHERE rule_id=? AND role=?",(row["rule_id"],role)).fetchone()
        value=(actor,row["payload_digest"],ref)
        if prior:
            require(tuple(prior)==value,"approval_conflict")
        else:
            c.execute("INSERT INTO auto_procurement_rule_approvals(rule_id,role,actor_telegram_id,payload_digest,evidence_reference,approved_at)"
                      " VALUES(?,?,?,?,?,?)",(row["rule_id"],role,*value,self._now()))
        return self._public(row)

    def acknowledge(self,actor,rule_id,revision,proof:ListingProof,*,confirm):
        ctx=self._seller(actor)
        require(confirm is True,"seller_confirmation_required")
        with self.repo.db.tx(durable=True) as c:
            row,payload=self._read(c,rule_id)
            require(ctx.user_id==row["user_id"] and actor==row["telegram_id"] and ctx.scope.connection_id==row["connection_id"]
                    and row["payload_digest"]==revision,"seller_scope")
            current=self._seller(actor)
            require(current.user_id==ctx.user_id and current.scope.connection_id==row["connection_id"],"seller_grants_changed")
            self._current(c,row);self._check_listing(c,row,payload,proof)
            return self._approval(c,row,"seller",actor,"seller-exact-confirmation")

    def _routes_current(self,c,owner,routes):
        for route in routes:
            # Only documented shared operator merchant is supported at present.
            require(route.provider=="yupay_reseller","provider_not_verified")
            pc=c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key=? AND status='active'",
                         (owner.id,route.provider)).fetchone()
            require(pc and pc["secret_ref"] and operator_revision(owner.id,route.provider,route.operator_account,pc["secret_ref"])==
                    route.credential_revision,"operator_connection_changed")

    def _mapping_routes_current(self,c,row,payload,routes,*,strict_requests=False):
        # Mapped routes must keep their durable source proof intact. Older
        # dormant internal fixture references are not activation authority.
        for route in routes:
            if not route.identity_reference.startswith("mapping:"):
                require(not strict_requests,"identity_request_required")
                continue
            mid=route.identity_reference.removeprefix("mapping:")
            m=c.execute("SELECT * FROM auto_procurement_identity_mappings WHERE mapping_id=? AND user_id=? "
                        "AND connection_id=? AND account_id=? AND item_id=?",
                        (mid,row["user_id"],row["connection_id"],row["account_id"],row["item_id"])).fetchone()
            require(m and m["expires_at"]>self._now() and not c.execute(
                "SELECT 1 FROM auto_procurement_identity_revocations WHERE mapping_id=?",(mid,)).fetchone(),
                "identity_mapping_unavailable")
            data=json.loads(m["payload_json"])
            left,right,terms=data["listing"],data["operator"],data["attestation"]
            listing=payload["listing"]
            require(digest(data)==m["payload_digest"] and left["credential_revision"]==listing["seller_credential_revision"]
                    and digest([left["revision"],terms["product"]])==listing["listing_revision"]
                    and terms["product"]==listing["product"] and terms["expires_at"]==m["expires_at"]
                    and right["merchant"]==route.operator_account and right["sku"]==route.sku
                    and right["credential_revision"]==route.credential_revision
                    and terms["provider_authority_ref"]==route.provider_authority_reference
                    and terms["distribution_authority_ref"]==route.distribution_authority_reference,
                    "identity_mapping_changed")
            # Public rules use seller-consented mapping requests. Legacy
            # fixture-only mappings remain dormant and cannot enter this path.
            requests=c.execute("SELECT r.* FROM auto_procurement_mapping_requests r JOIN auto_procurement_mapping_decisions d ON d.request_id=r.request_id "
                               "WHERE d.mapping_id=? AND d.decision='approved' AND r.user_id=? AND r.connection_id=? AND r.item_id=?",
                               (mid,row["user_id"],row["connection_id"],row["item_id"])).fetchall()
            if requests or strict_requests:
                shop=c.execute("SELECT encrypted_credentials_reference AS ref FROM playerok_connections WHERE user_id=? AND id=?",
                               (row["user_id"],row["connection_id"])).fetchone()
                supplier=c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key='yupay_reseller' AND status='active'",
                                   (row["user_id"],)).fetchone()
                require(shop and supplier and supplier["secret_ref"],"seller_supplier_changed")
                binding=catalogue_binding_digest(row["user_id"],row["connection_id"],row["account_id"],shop["ref"],supplier["secret_ref"])
                verified=False
                for request in requests:
                    value=json.loads(request["payload_json"])
                    if (digest(value)==request["payload_digest"] and value["listing"]==left
                            and value["product"]==terms["product"] and value["sku"]["id"]==route.sku
                            and value["sku"]["seller_binding"]==binding):
                        verified=True
                        break
                require(verified,"seller_supplier_changed")

    def review(self,actor,rule_id,revision,proof:ListingProof,route_proofs:tuple[RouteProof,...],*,confirm,review_reference,strict_mapping_requests=False):
        owner=self.perms.require_owner(actor)
        require(confirm is True and _ref(review_reference),"owner_review_required")
        with self.repo.db.tx(durable=True) as c:
            row,payload=self._read(c,rule_id)
            require(row["payload_digest"]==revision,"rule_changed")
            self._current(c,row);self._check_listing(c,row,payload,proof)
            require(self._seller(row["telegram_id"]).user_id==row["user_id"],"seller_grants_changed")
            routes=tuple(ApprovedRoute(**x) for x in payload["routes"])
            require(type(route_proofs) is tuple and len(route_proofs)==len(routes)
                    and all(type(p) is RouteProof and p.source==("owner_attested_exact_specification_and_distribution"
                                      if p.route.identity_reference.startswith("mapping:") else "verified_supplier_contract_and_distribution")
                            and type(p.operator_user_id) is int and p.operator_user_id==owner.id and p.product==proof.product
                            and type(p.observed_at) is int and 0<=self._now()-p.observed_at<=300 for p in route_proofs)
                    and tuple(p.route for p in route_proofs)==routes,"route_proof_unverified")
            self._routes_current(c,owner,routes)
            self._mapping_routes_current(c,row,payload,routes,strict_requests=strict_mapping_requests)
            if strict_mapping_requests:
                seller=c.execute("SELECT actor_telegram_id,payload_digest FROM auto_procurement_rule_approvals WHERE rule_id=? AND role='seller'",(rule_id,)).fetchone()
                require(seller and seller["actor_telegram_id"]==row["telegram_id"] and seller["payload_digest"]==revision,
                        "seller_confirmation_required")
            self.perms.require_owner(actor)
            return self._approval(c,row,"owner",actor,review_reference)

    def reviewed(self,actor,rule_id,proof:ListingProof):
        ctx=self._seller(actor)
        owner=self.perms.require_owner(self.perms.config.owner_telegram_id)
        with self.repo.db.tx(write=False) as c:
            row,payload=self._read(c,rule_id)
            require(row["user_id"]==ctx.user_id and row["telegram_id"]==actor,"seller_scope")
            self._current(c,row);self._check_listing(c,row,payload,proof)
            approvals={a["role"]:a for a in c.execute("SELECT * FROM auto_procurement_rule_approvals WHERE rule_id=?",
                                                       (rule_id,))}
            require(set(approvals)=={"seller","owner"} and approvals["owner"]["actor_telegram_id"]==owner.telegram_id
                    and all(a["payload_digest"]==row["payload_digest"] for a in approvals.values()),"rule_review_missing")
            routes=tuple(ApprovedRoute(**x) for x in payload["routes"])
            self._routes_current(c,owner,routes)
            self._mapping_routes_current(c,row,payload,routes)
            terms=RuleTerms(**payload["terms"])
            # Deliberately no activation. A future explicit authorized migration
            # must introduce real enable/stop; this rule remains disabled.
            result=ApprovedRule(rule_id,row["payload_digest"],row["user_id"],actor,row["connection_id"],row["account_id"],
                                row["item_id"],proof.listing_revision,proof.seller_credential_revision,proof.product,routes,
                                approvals["seller"]["evidence_reference"],approvals["owner"]["evidence_reference"],
                                max(a["approved_at"] for a in approvals.values()),terms.max_minor,terms.min_profit_minor,
                                terms.daily_minor,terms.daily_count,terms.max_paid_age_seconds,terms.fallback,False)
            require(result.valid(),"rule_invalid")
            return result

    def stop(self,actor,rule_id):
        ctx=self.perms.authorize_basic(actor)
        require(ctx.team_role is None,"seller_owner_required")
        with self.repo.db.tx(durable=True) as c:
            row,_=self._read(c,rule_id)
            require(row["user_id"]==ctx.user_id and row["telegram_id"]==actor,"seller_scope")
            self._current(c,row)
            require(c.execute("SELECT 1 FROM users WHERE id=? AND telegram_id=? AND status='active'",
                              (ctx.user_id,actor)).fetchone(),"seller_changed")
            c.execute("UPDATE auto_procurement_rule_slots SET stopped=1,stopped_at=?,stopped_by=?,stop_generation=stop_generation+1 WHERE current_rule_id=?",
                      (self._now(),actor,rule_id))
            return self._public(row)
