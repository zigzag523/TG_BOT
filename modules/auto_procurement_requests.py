"""Seller-consented exact voucher mapping requests; no order or enable action."""
from dataclasses import asdict
import asyncio
import json
from uuid import UUID,uuid4

from modules.auto_procurement_identity import IdentityMappings, MappingAttestation
from modules.auto_procurement_plan import ProductIdentity, _minor, _ref, _revision
from modules.auto_procurement_rules import operator_revision
from modules.catalogue_selection import (select_catalogue_sku,revalidate_catalogue_selection,
                                         catalogue_binding_digest)
from plugins.order_contracts import require,token
from plugins.order_journal import digest

REQUEST_TTL=86400
MAX_REQUESTS_PER_DAY=20


def _uuid(value):
    try:
        return type(value) is str and str(UUID(value))==value
    except (ValueError,TypeError,AttributeError):
        return False


def _product(data):
    require(type(data) is dict and set(data)==set(ProductIdentity.__dataclass_fields__),"product_specification_required")
    product=ProductIdentity(**data)
    require(product.valid() and product.kind=="gift_card" and product.fulfillment=="voucher_code","product_specification_required")
    return product


class MappingRequests:
    def __init__(self,perms,connections,secrets,**kwargs):
        self.perms,self.repo=perms,perms.repo
        self.mappings=IdentityMappings(perms,connections,secrets,**kwargs)

    def _now(self):
        return self.mappings._now()

    def _row(self,c,request_id,uid=None):
        row=c.execute("SELECT * FROM auto_procurement_mapping_requests WHERE request_id=? AND (? IS NULL OR user_id=?)",
                      (request_id,uid,uid)).fetchone()
        require(row,"mapping_request_unknown")
        payload=json.loads(row["payload_json"])
        left=payload["listing"]
        require(digest(payload)==row["payload_digest"]
                and (left["user_id"],left["telegram_id"],left["connection_id"],left["account_id"],left["item_id"])==
                (row["user_id"],row["telegram_id"],row["connection_id"],row["account_id"],row["item_id"]),"mapping_request_changed")
        decision=c.execute("SELECT * FROM auto_procurement_mapping_decisions WHERE request_id=?",(request_id,)).fetchone()
        return row,payload,decision

    def _state(self,c,row,payload,decision):
        if decision:
            if decision["decision"]=="approved":
                mapping=c.execute("SELECT * FROM auto_procurement_identity_mappings WHERE mapping_id=? AND user_id=?",
                                  (decision["mapping_id"],row["user_id"])).fetchone()
                if not mapping or mapping["expires_at"]<=self._now() or c.execute(
                    "SELECT 1 FROM auto_procurement_identity_revocations WHERE mapping_id=?",(decision["mapping_id"],)).fetchone():
                    return "mapping_unavailable"
                proof=json.loads(mapping["payload_json"])
                if digest(proof)!=mapping["payload_digest"] or mapping["owner_telegram_id"]!=self.perms.config.owner_telegram_id:
                    return "mapping_unavailable"
                current=c.execute("SELECT pc.encrypted_credentials_reference AS ref FROM playerok_connections pc JOIN users u ON u.id=pc.user_id "
                                  "WHERE pc.user_id=? AND pc.id=? AND pc.playerok_account_id=? AND pc.connection_status='active' AND u.status='active'",
                                  (row["user_id"],row["connection_id"],row["account_id"])).fetchone()
                seller=c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key='yupay_reseller' AND status='active'",(row["user_id"],)).fetchone()
                operator=c.execute("SELECT p.secret_ref FROM plugin_connections p JOIN users u ON u.id=p.user_id "
                                   "WHERE p.user_id=? AND p.plugin_key='yupay_reseller' AND p.status='active' AND u.status='active'",
                                   (mapping["owner_user_id"],)).fetchone()
                right=proof["operator"]
                if (not current or not seller or not operator
                        or catalogue_binding_digest(row["user_id"],row["connection_id"],row["account_id"],current["ref"],seller["secret_ref"])!=payload["sku"]["seller_binding"]
                        or operator_revision(mapping["owner_user_id"],"yupay_reseller",right["merchant"],operator["secret_ref"])!=right["credential_revision"]):
                    return "mapping_unavailable"
            return decision["decision"]
        return "expired" if row["expires_at"]<=self._now() else "pending"

    def _public(self,c,row,payload,decision,*,admin=False):
        status=self._state(c,row,payload,decision)
        can_revoke=bool(decision and decision["decision"]=="approved" and not c.execute(
            "SELECT 1 FROM auto_procurement_identity_revocations WHERE mapping_id=?",(decision["mapping_id"],)).fetchone())
        return dict(request_id=row["request_id"],revision=row["payload_digest"],shop=row["connection_id"],item_id=row["item_id"],
                    sku_id=payload["sku"]["id"],sku_name=payload["sku"]["name"],brand=payload["sku"]["brand"],
                    region=payload["sku"]["region"],product=payload["product"],listing_spec_ref=payload["listing_spec_ref"],
                    status=status,expires_at=row["expires_at"],mapping_id=decision["mapping_id"] if status=="approved" else None,
                    can_withdraw=not admin and status=="pending",can_review=admin and status=="pending",can_revoke=can_revoke,can_submit=False,
                    **({"seller_telegram_id":row["telegram_id"]} if admin else {}))

    def _current_seller(self,c,left,sku):
        actor=left["telegram_id"]
        ctx=self.mappings.rules._seller(actor)
        require(ctx.user_id==left["user_id"],"seller_grants_changed")
        self.mappings.rules._bound(c,left["user_id"],actor,left["connection_id"],left["account_id"],left["credential_revision"])
        pc=c.execute("SELECT encrypted_credentials_reference AS ref FROM playerok_connections WHERE user_id=? AND id=?",
                     (left["user_id"],left["connection_id"])).fetchone()
        supplier=c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key='yupay_reseller' AND status='active'",
                           (left["user_id"],)).fetchone()
        require(pc and supplier and supplier["secret_ref"] and catalogue_binding_digest(left["user_id"],left["connection_id"],
                left["account_id"],pc["ref"],supplier["secret_ref"])==sku["seller_binding"],"seller_supplier_changed")
        return ctx

    async def create(self,actor,body):
        require(type(body) is dict and set(body)=={"shop","item_id","sku_id","observed_at","product","listing_spec_ref","request_key","confirm"}
                and body["confirm"] is True and _minor(body["shop"],1)
                and _uuid(body["item_id"]) and _uuid(body["sku_id"]) and _ref(body["listing_spec_ref"])
                and token(body["request_key"]) and 16<=len(body["request_key"])<=128,"invalid_mapping_request")
        product=_product(body["product"])
        request_digest=digest(body)
        ctx=await asyncio.to_thread(self.mappings.rules._seller,actor)
        require(ctx.scope.connection_id==body["shop"],"listing_shop_changed")
        def replay():
            with self.repo.db.tx(write=False) as c:
                prior=c.execute("SELECT request_id,request_digest FROM auto_procurement_mapping_requests WHERE user_id=? AND request_key=?",
                                (ctx.user_id,body["request_key"])).fetchone()
                if prior:
                    require(prior["request_digest"]==request_digest,"mapping_request_conflict")
                    return self._public(c,*self._row(c,prior["request_id"],ctx.user_id))
        existing=await asyncio.to_thread(replay)
        if existing:
            return existing
        def selected():
            current=self.mappings.rules._seller(actor)
            require(current.user_id==ctx.user_id and current.scope.connection_id==body["shop"],"listing_shop_changed")
            selection,reason=select_catalogue_sku(current,shop=str(body["shop"]),sku_id=body["sku_id"],section="vouchers",
                     observed_at=body["observed_at"],now=self.repo.clock())
            require(selection and not reason and selection.brand_slug and selection.sku_name and selection.required_fields==()
                    and selection.region==product.region,"voucher_selection_unverified")
            return selection
        selection=await asyncio.to_thread(selected)
        listing=await self.mappings.read_listing(actor,body["shop"],body["item_id"])
        require(listing.observation.status=="APPROVED","listing_not_active")
        left=self.mappings._listing_payload(listing)
        sku=dict(id=selection.sku_id,name=selection.sku_name,brand=selection.brand_slug,region=selection.region,
                 seller_binding=selection._identity_fingerprint)
        payload=dict(listing=left,sku=sku,product=asdict(product),listing_spec_ref=body["listing_spec_ref"])
        def persist():
            with self.repo.db.tx(durable=True) as c:
                current=self._current_seller(c,left,sku)
                require(current.scope.connection_id==body["shop"] and revalidate_catalogue_selection(current,selection,now=self.repo.clock()) is None
                        and 0<=self._now()-listing.observed_at<=60,"mapping_evidence_changed")
                prior=c.execute("SELECT request_id,request_digest FROM auto_procurement_mapping_requests WHERE user_id=? AND request_key=?",
                                (ctx.user_id,body["request_key"])).fetchone()
                if prior:
                    require(prior["request_digest"]==request_digest,"mapping_request_conflict")
                    return self._public(c,*self._row(c,prior["request_id"],ctx.user_id))
                now=self._now()
                recent=c.execute("SELECT count(*) FROM auto_procurement_mapping_requests WHERE user_id=? AND created_at>?",
                                 (ctx.user_id,now-86400)).fetchone()[0]
                require(recent<MAX_REQUESTS_PER_DAY,"mapping_request_capacity")
                rid=uuid4().hex
                c.execute("INSERT INTO auto_procurement_mapping_requests(request_id,user_id,telegram_id,connection_id,account_id,item_id,"
                          "request_key,request_digest,payload_json,payload_digest,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                          (rid,ctx.user_id,actor,body["shop"],left["account_id"],body["item_id"],body["request_key"],request_digest,
                           json.dumps(payload,sort_keys=True,separators=(",",":")),digest(payload),now,now+REQUEST_TTL))
                return self._public(c,*self._row(c,rid,ctx.user_id))
        return await asyncio.to_thread(persist)

    def list(self,actor,*,admin=False,cursor=None):
        uid=None
        if admin:
            self.perms.require_owner(actor)
        else:
            ctx=self.perms.authorize_basic(actor)
            require(ctx.team_role is None,"seller_scope");uid=ctx.user_id
        require(cursor is None or token(cursor) and len(cursor)==32,"mapping_request_cursor")
        with self.repo.db.tx(write=False) as c:
            if cursor:
                row,_,_=self._row(c,cursor,uid)
                rows=c.execute("SELECT request_id FROM auto_procurement_mapping_requests WHERE (? IS NULL OR user_id=?) "
                               "AND (created_at<? OR (created_at=? AND request_id<?)) ORDER BY created_at DESC,request_id DESC LIMIT 21",
                               (uid,uid,row["created_at"],row["created_at"],cursor)).fetchall()
            else:
                rows=c.execute("SELECT request_id FROM auto_procurement_mapping_requests WHERE (? IS NULL OR user_id=?) "
                               "ORDER BY created_at DESC,request_id DESC LIMIT 21",(uid,uid)).fetchall()
            return dict(requests=[self._public(c,*self._row(c,r["request_id"],uid),admin=admin) for r in rows[:20]],
                        has_more=len(rows)>20,next_cursor=rows[19]["request_id"] if len(rows)>20 else None)

    async def decide(self,actor,body,kind):
        admin=kind in ("approve","decline")
        require(admin or kind=="withdraw","invalid_mapping_decision")
        keys={"request_id","revision","confirm"}
        if kind=="approve":
            keys|={"supplier_spec_ref","provider_authority_ref","distribution_authority_ref","ttl_days"}
        require(type(body) is dict and set(body)==keys and body["confirm"] is True
                and token(body["request_id"]) and len(body["request_id"])==32 and _revision(body["revision"]),"invalid_mapping_decision")
        if kind=="approve":
            require(all(_ref(body[k]) for k in ("supplier_spec_ref","provider_authority_ref","distribution_authority_ref"))
                    and type(body["ttl_days"]) is int and 1<=body["ttl_days"]<=30,"identity_attestation_required")
        uid=None
        if admin:
            await asyncio.to_thread(self.perms.require_owner,actor)
        else:
            # Withdrawal remains available even after the seller's plan expires.
            ctx=await asyncio.to_thread(self.perms.authorize_basic,actor)
            require(ctx.team_role is None,"seller_scope");uid=ctx.user_id
        decision_digest=digest([kind,actor,body])
        def check(c):
            if admin:
                self.perms.require_owner(actor)
            else:
                current=self.perms.authorize_basic(actor)
                require(current.team_role is None and current.user_id==uid,"seller_scope")
            row,payload,decision=self._row(c,body["request_id"],uid)
            require(row["payload_digest"]==body["revision"],"mapping_request_changed")
            if decision:
                require(decision["decision_digest"]==decision_digest,"mapping_decision_conflict")
                return row,payload,decision
            require(row["expires_at"]>self._now(),"mapping_request_expired")
            return row,payload,None
        def initial():
            with self.repo.db.tx(write=False) as c:
                row,payload,decision=check(c)
                if kind=="approve" and not decision:
                    self._current_seller(c,payload["listing"],payload["sku"])
                return dict(row),payload,self._public(c,row,payload,decision,admin=admin) if decision else None
        row,payload,replay=await asyncio.to_thread(initial)
        if replay:
            return replay
        listing=operator=None
        if kind=="approve":
            left,sku=payload["listing"],payload["sku"]
            listing=await self.mappings.read_listing(row["telegram_id"],row["connection_id"],row["item_id"],selected=False)
            require(self.mappings._listing_payload(listing)==left and listing.observation.status=="APPROVED","listing_changed")
            def before_operator():
                with self.repo.db.tx(write=False) as c:
                    r,p,d=check(c)
                    require(not d,"mapping_decision_conflict")
                    self._current_seller(c,p["listing"],p["sku"])
            await asyncio.to_thread(before_operator)
            operator=await asyncio.to_thread(self.mappings.read_operator_voucher,actor,sku["brand"],sku["id"])
            require((operator.brand,operator.sku,operator.name,operator.region)==(sku["brand"],sku["id"],sku["name"],sku["region"]),
                    "voucher_specification_changed")
        def persist():
            with self.repo.db.tx(durable=True) as c:
                row,payload,decision=check(c)
                if decision:
                    return self._public(c,row,payload,decision,admin=admin)
                mid=None
                if kind=="approve":
                    self._current_seller(c,payload["listing"],payload["sku"])
                    terms=MappingAttestation(_product(payload["product"]),payload["listing_spec_ref"],body["supplier_spec_ref"],
                        body["provider_authority_ref"],body["distribution_authority_ref"],self._now()+body["ttl_days"]*86400,
                        "verified_exact_specifications_and_distribution")
                    mid=self.mappings._attest_in_transaction(c,actor,listing,operator,terms)
                decision_name={"approve":"approved","decline":"declined","withdraw":"withdrawn"}[kind]
                c.execute("INSERT INTO auto_procurement_mapping_decisions(request_id,actor_telegram_id,decision,mapping_id,decision_digest,decided_at)"
                          " VALUES(?,?,?,?,?,?)",(row["request_id"],actor,decision_name,mid,decision_digest,self._now()))
                return self._public(c,*self._row(c,row["request_id"],uid),admin=admin)
        return await asyncio.to_thread(persist)

    def revoke(self,actor,body,*,admin=False):
        require(type(body) is dict and set(body)=={"request_id","revision","confirm"}
                and body["confirm"] is True and token(body["request_id"]) and len(body["request_id"])==32
                and _revision(body["revision"]),"invalid_mapping_decision")
        uid=None
        if admin:
            self.perms.require_owner(actor)
        else:
            ctx=self.perms.authorize_basic(actor)
            require(ctx.team_role is None,"seller_scope");uid=ctx.user_id
        with self.repo.db.tx(durable=True) as c:
            if admin:
                self.perms.require_owner(actor)
            else:
                ctx=self.perms.authorize_basic(actor)
                require(ctx.team_role is None and ctx.user_id==uid,"seller_scope")
            row,payload,decision=self._row(c,body["request_id"],uid)
            require(row["payload_digest"]==body["revision"] and decision and decision["decision"]=="approved",
                    "mapping_request_changed")
            mid=decision["mapping_id"]
            require(c.execute("SELECT 1 FROM auto_procurement_identity_mappings WHERE mapping_id=? AND user_id=?",
                              (mid,row["user_id"])).fetchone(),"identity_mapping_unavailable")
            if not c.execute("SELECT 1 FROM auto_procurement_identity_revocations WHERE mapping_id=?",(mid,)).fetchone():
                c.execute("INSERT INTO auto_procurement_identity_revocations(mapping_id,actor_telegram_id,revoked_at) VALUES(?,?,?)",
                          (mid,actor,self._now()))
            return self._public(c,row,payload,decision,admin=admin)
