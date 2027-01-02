"""User-configurable, approved-mapping rule drafts. Always disabled."""
from dataclasses import asdict
import asyncio
import json

from core.permissions import AccessDenied
from modules.auto_procurement_requests import MappingRequests
from modules.auto_procurement_rules import ListingProof, RuleTerms
from modules.auto_procurement_plan import ProductIdentity, ApprovedRoute, _ref, _revision
from plugins.order_contracts import require,token
from plugins.order_journal import digest


MAX_RULE_ROUTES=6
_MAPPING_KEYS={"mapping_request_id","mapping_revision","mapping_id"}


def _mapping_refs(body):
    base=_MAPPING_KEYS|{"terms","request_key","confirm"}
    require(type(body) is dict and set(body) in (base,base|{"alternatives"})
            and body["confirm"] is True and token(body["request_key"]) and 16<=len(body["request_key"])<=128,
            "rule_confirmation_required")
    others=body.get("alternatives",[])
    require(type(others) is list and len(others)<MAX_RULE_ROUTES,"rule_route_limit")
    refs=[{k:body[k] for k in _MAPPING_KEYS}]+others
    require(all(type(r) is dict and set(r)==_MAPPING_KEYS and token(r["mapping_request_id"])
                and len(r["mapping_request_id"])==32 and _revision(r["mapping_revision"])
                and token(r["mapping_id"]) and len(r["mapping_id"])==32 for r in refs)
            and len({r["mapping_request_id"] for r in refs})==len(refs)
            and len({r["mapping_id"] for r in refs})==len(refs),"rule_confirmation_required")
    # Order of selected equivalent routes must not create another revision.
    return tuple(sorted(refs,key=lambda r:r["mapping_id"]))


def _terms(data):
    require(type(data) is dict and set(data)==set(RuleTerms.__dataclass_fields__),"rule_terms_required")
    terms=RuleTerms(**data)
    require(terms.valid(),"invalid_rule_terms")
    return terms


class RuleSetup:
    def __init__(self,perms,connections,secrets,**kwargs):
        self.perms,self.repo=perms,perms.repo
        self.requests=MappingRequests(perms,connections,secrets,**kwargs)
        self.mappings=self.requests.mappings
        self.rules=self.mappings.rules

    def _mapping(self,c,mapping_id,uid):
        m=c.execute("SELECT * FROM auto_procurement_identity_mappings WHERE mapping_id=? AND user_id=?",(mapping_id,uid)).fetchone()
        require(m and m["expires_at"]>self.mappings._now() and not c.execute(
                    "SELECT 1 FROM auto_procurement_identity_revocations WHERE mapping_id=?",(mapping_id,)).fetchone(),
                "identity_mapping_unavailable")
        value=json.loads(m["payload_json"])
        require(digest(value)==m["payload_digest"],"identity_mapping_changed")
        return value

    def _draft_proofs(self,listing,mid,value):
        left,right,att=value["listing"],value["operator"],value["attestation"]
        require(self.mappings._listing_payload(listing)==left and listing.observation.status=="APPROVED","listing_changed")
        product=ProductIdentity(**att["product"])
        proof=ListingProof(listing.user_id,listing.connection_id,left["account_id"],left["item_id"],
                 digest([left["revision"],asdict(product)]),listing.credential_revision,product,listing.observed_at,
                 "authenticated_listing_detail",False)
        route=ApprovedRoute("yupay_reseller",right["merchant"],right["sku"],right["credential_revision"],
                            "mapping:"+mid,att["provider_authority_ref"],att["distribution_authority_ref"])
        require(proof.valid(self.mappings._now()) and route.valid(),"identity_proof_invalid")
        return proof,route

    @staticmethod
    def _stored_proof(value,now):
        left,att=value["listing"],value["attestation"]
        return ListingProof(left["user_id"],left["connection_id"],left["account_id"],left["item_id"],
                            digest([left["revision"],att["product"]]),left["credential_revision"],
                            ProductIdentity(**att["product"]),now,"authenticated_listing_detail",False)

    @staticmethod
    def _route(mid,value):
        right,att=value["operator"],value["attestation"]
        return ApprovedRoute("yupay_reseller",right["merchant"],right["sku"],right["credential_revision"],
                             "mapping:"+mid,att["provider_authority_ref"],att["distribution_authority_ref"])

    async def create(self,actor,body):
        refs=_mapping_refs(body)
        terms=_terms(body["terms"])
        ctx=await asyncio.to_thread(self.rules._seller,actor)

        def current():
            with self.repo.db.tx(write=False) as c:
                current_ctx=self.rules._seller(actor)
                require(current_ctx.user_id==ctx.user_id and current_ctx.scope.connection_id==ctx.scope.connection_id,
                        "seller_scope")
                mappings=[]
                for ref in refs:
                    row,payload,decision=self.requests._row(c,ref["mapping_request_id"],ctx.user_id)
                    require(row["telegram_id"]==actor and row["connection_id"]==ctx.scope.connection_id
                            and row["payload_digest"]==ref["mapping_revision"] and decision
                            and decision["mapping_id"]==ref["mapping_id"] and self.requests._state(c,row,payload,decision)=="approved",
                            "identity_mapping_unavailable")
                    mappings.append((dict(row),ref["mapping_id"],self._mapping(c,ref["mapping_id"],ctx.user_id)))
                first,_,value=mappings[0]
                # Equivalence comes only from an identical explicit approved
                # product and the exact same own listing revision, never title.
                require(all(v["listing"]==value["listing"] and
                            v["attestation"]["product"]==value["attestation"]["product"]
                            for _,_,v in mappings),"mapping_products_differ")
                routes=tuple(self._route(mid,v) for _,mid,v in mappings)
                require(all(route.valid() for route in routes) and len({route.key() for route in routes})==len(routes),
                        "duplicate_or_invalid_route")
                prior=c.execute("SELECT rule_id FROM auto_procurement_rule_versions WHERE user_id=? AND request_key=?",
                                (ctx.user_id,body["request_key"])).fetchone()
                if prior:
                    old,payload=self.rules._read(c,prior["rule_id"])
                    proof=self._stored_proof(value,self.mappings._now())
                    expected=dict(listing=self.rules._identity(proof),terms=asdict(terms),routes=[asdict(r) for r in routes])
                    require(payload==expected and old["telegram_id"]==actor,"rule_request_conflict")
                    self.rules._current(c,old)
                    self.rules._mapping_routes_current(c,old,payload,routes,strict_requests=True)
                    seller=c.execute("SELECT actor_telegram_id,payload_digest FROM auto_procurement_rule_approvals WHERE rule_id=? AND role='seller'",(old["rule_id"],)).fetchone()
                    require(seller and seller["actor_telegram_id"]==actor and seller["payload_digest"]==old["payload_digest"],"seller_confirmation_required")
                    return first,mappings,self.rules._public(old)
                return first,mappings,None
        first,mappings,replay=await asyncio.to_thread(current)
        if replay:
            return replay
        listing=await self.mappings.read_listing(actor,first["connection_id"],first["item_id"])
        proofs=tuple(self._draft_proofs(listing,mid,value) for _,mid,value in mappings)
        proof=proofs[0][0]
        routes=tuple(r for _,r in proofs)
        require(all(p==proof for p,_ in proofs),"mapping_products_differ")
        return await asyncio.to_thread(self.rules.save_draft,actor,proof,terms,routes,request_key=body["request_key"],
                                       confirm=True,strict_mapping_requests=True)

    async def review(self,actor,body):
        require(type(body) is dict and set(body)=={"rule_id","revision","confirm","review_reference"}
                and body["confirm"] is True and token(body["rule_id"]) and len(body["rule_id"])==32
                and _revision(body["revision"]) and _ref(body["review_reference"]),"owner_review_required")
        owner=await asyncio.to_thread(self.perms.require_owner,actor)
        def before():
            with self.repo.db.tx(write=False) as c:
                row,payload=self.rules._read(c,body["rule_id"])
                require(row["payload_digest"]==body["revision"],"rule_changed")
                self.rules._current(c,row)
                approvals={r["role"]:r for r in c.execute("SELECT * FROM auto_procurement_rule_approvals WHERE rule_id=?",(row["rule_id"],))}
                seller=approvals.get("seller")
                require(seller and seller["actor_telegram_id"]==row["telegram_id"] and seller["payload_digest"]==body["revision"],
                        "seller_confirmation_required")
                routes=tuple(ApprovedRoute(**r) for r in payload["routes"])
                self.rules._routes_current(c,owner,routes)
                self.rules._mapping_routes_current(c,row,payload,routes,strict_requests=True)
                require(1<=len(routes)<=MAX_RULE_ROUTES and all(r.identity_reference.startswith("mapping:") for r in routes),
                        "identity_mapping_unavailable")
                mids=tuple(r.identity_reference.removeprefix("mapping:") for r in routes)
                require(len(set(mids))==len(mids),"identity_mapping_unavailable")
                prior=approvals.get("owner")
                if prior:
                    require(prior["actor_telegram_id"]==actor and prior["payload_digest"]==body["revision"]
                            and prior["evidence_reference"]==body["review_reference"],"approval_conflict")
                    return dict(row),(),self.rules._public(row)
                values=tuple((mid,self._mapping(c,mid,row["user_id"])) for mid in mids)
                return dict(row),values,None
        row,values,replay=await asyncio.to_thread(before)
        if replay:
            return replay
        listing=await self.mappings.read_listing(row["telegram_id"],row["connection_id"],row["item_id"],selected=False)
        drafts=tuple(self._draft_proofs(listing,mid,value) for mid,value in values)
        require(all(proof==drafts[0][0] for proof,_ in drafts),"mapping_products_differ")
        # Recheck seller and all mappings before the shared operator credential.
        fresh_row,fresh_values,replay=await asyncio.to_thread(before)
        if replay:
            return replay
        require(fresh_row==row and fresh_values==values,"rule_changed")
        specs=tuple((v["operator"]["brand"],v["operator"]["sku"]) for _,v in values)
        operators=await asyncio.to_thread(self.mappings.read_operator_vouchers,actor,specs)
        proofs=[]
        for (mid,_),operator in zip(values,operators,strict=True):
            proof,route=await asyncio.to_thread(self.mappings.proofs,row["telegram_id"],mid,listing,operator)
            require(proof==drafts[0][0],"mapping_products_differ")
            proofs.append(route)
        return await asyncio.to_thread(self.rules.review,actor,row["rule_id"],body["revision"],drafts[0][0],tuple(proofs),
                 confirm=True,review_reference=body["review_reference"],strict_mapping_requests=True)

    def list(self,actor,*,admin=False,cursor=None):
        uid=None
        if admin:
            owner=self.perms.require_owner(actor)
        else:
            ctx=self.perms.authorize_basic(actor)
            require(ctx.team_role is None,"seller_scope")
            uid=ctx.user_id
            try:
                owner=self.perms.require_owner(self.perms.config.owner_telegram_id)
            except AccessDenied:
                owner=None
        require(cursor is None or token(cursor) and len(cursor)==32,"rule_cursor")
        with self.repo.db.tx(write=False) as c:
            query=("SELECT r.rule_id FROM auto_procurement_rule_versions r JOIN auto_procurement_rule_slots s "
                   "ON s.current_rule_id=r.rule_id WHERE (? IS NULL OR r.user_id=?)")
            if cursor:
                prior,_=self.rules._read(c,cursor)
                require(uid is None or prior["user_id"]==uid,"seller_scope")
                # Static SQL parameters; ordering unique by version ID + created_at.
                rows=c.execute(query+" AND (r.created_at<? OR (r.created_at=? AND r.rule_id<?)) "
                               "ORDER BY r.created_at DESC,r.rule_id DESC LIMIT 21",
                               (uid,uid,prior["created_at"],prior["created_at"],cursor)).fetchall()
            else:
                rows=c.execute(query+" ORDER BY r.created_at DESC,r.rule_id DESC LIMIT 21",(uid,uid)).fetchall()
            result=[]
            grant_cache={}
            for entry in rows[:20]:
                row,payload=self.rules._read(c,entry["rule_id"])
                routes=tuple(ApprovedRoute(**r) for r in payload["routes"])
                approvals={r["role"]:r for r in c.execute("SELECT * FROM auto_procurement_rule_approvals WHERE rule_id=?",(row["rule_id"],))}
                valid=True
                try:
                    require(owner is not None,"operator_unavailable")
                    seller_actor=row["telegram_id"]
                    if seller_actor not in grant_cache:
                        try:
                            grant_cache[seller_actor]=self.rules._seller(seller_actor).user_id
                        except (AccessDenied,ValueError):
                            grant_cache[seller_actor]=None
                    require(grant_cache[seller_actor]==row["user_id"],"seller_grants_changed")
                    self.rules._bound(c,row["user_id"],row["telegram_id"],row["connection_id"],row["account_id"],
                                      payload["listing"]["seller_credential_revision"])
                    self.rules._routes_current(c,owner,routes)
                    self.rules._mapping_routes_current(c,row,payload,routes,strict_requests=True)
                except ValueError:
                    valid=False
                seller=approvals.get("seller")
                review=approvals.get("owner")
                seller_ok=bool(seller and seller["actor_telegram_id"]==row["telegram_id"] and seller["payload_digest"]==row["payload_digest"])
                owner_ok=bool(owner and review and review["actor_telegram_id"]==owner.telegram_id and review["payload_digest"]==row["payload_digest"])
                status="unavailable" if not valid else "reviewed_disabled" if seller_ok and owner_ok else "awaiting_owner" if seller_ok else "draft_disabled"
                result.append(dict(rule_id=row["rule_id"],revision=row["payload_digest"],version=row["version"],shop=row["connection_id"],
                   item_id=row["item_id"],product=payload["listing"]["product"],sku_ids=[r.sku for r in routes],terms=payload["terms"],
                   status=status,can_review=admin and status=="awaiting_owner",can_submit=False,
                   **({"seller_telegram_id":row["telegram_id"]} if admin else {})))
            return dict(rules=result,has_more=len(rows)>20,next_cursor=rows[19]["rule_id"] if len(rows)>20 else None)
