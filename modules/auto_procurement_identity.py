"""Owner-attested exact listing/SKU identities, no inferred equivalence.

Reads must originate from trusted adapters. A reference is an accountable
owner attestation to an actual specification/licence, NOT automatic proof that
the platforms permit distribution. No HTTP route or spending is registered.
"""
from dataclasses import asdict, dataclass
import asyncio
import json
import re
from uuid import UUID, uuid4

from core.permissions import Feature
from core.connections import ClientForbidden

from modules.auto_procurement_plan import ProductIdentity, ApprovedRoute, _ref, _revision, _minor
from modules.auto_procurement_rules import AutoRuleStore, ListingProof, RouteProof, seller_revision, operator_revision
from playerok.ports import ListingObservation, PaidEvidenceAvailability
from plugins.order_contracts import require
from plugins.order_journal import digest
from plugins.yupay_merchant_transport import YuPayMerchantTransport
from plugins.yupay_live_contract import usd


@dataclass(frozen=True)
class SellerListingRead:
    user_id: int
    telegram_id: int
    connection_id: int
    credential_revision: str
    observation: ListingObservation
    observed_at: int


@dataclass(frozen=True)
class OperatorVoucherRead:
    owner_user_id: int
    owner_telegram_id: int
    merchant: str
    credential_revision: str
    brand: str
    sku: str
    name: str
    region: str
    observed_at: int
    available: bool
    price_usd: str


@dataclass(frozen=True)
class MappingAttestation:
    product: ProductIdentity
    listing_spec_ref: str
    supplier_spec_ref: str
    provider_authority_ref: str
    distribution_authority_ref: str
    expires_at: int
    attest: str


class IdentityMappings:
    def __init__(self,perms,connections,secrets,*,transport_factory=YuPayMerchantTransport):
        self.perms,self.repo=perms,perms.repo
        self.connections,self.secrets=connections,secrets
        self.transport_factory=transport_factory
        self.rules=AutoRuleStore(perms)

    def _now(self):
        return int(self.repo.clock().timestamp())

    def _seller_connection(self,actor,cid,*,selected,payment=False):
        ctx=self.perms.authorize(actor,Feature.SALES_STATS,audit=False) if payment else self.rules._seller(actor)
        require(ctx.team_role is None,"seller_owner_required")
        require(_minor(cid,1) and (not selected or ctx.scope.connection_id==cid),"listing_shop_changed")
        ctx=ctx.for_connection(cid)
        connection=ctx.scope.get_connection(cid)
        require(connection and connection.user_id==ctx.user_id and connection.status=="active"
                and _ref(connection.playerok_account_id) and connection.credentials_ref,"listing_connection_unverified")
        revision=seller_revision(ctx.user_id,cid,connection.playerok_account_id,connection.credentials_ref)
        return ctx,connection,revision

    async def read_listing(self,actor,cid,item_id,*,selected=True):
        """Only the seller's own authorized current cached client; no reconnect."""
        ctx,connection,revision=await asyncio.to_thread(self._seller_connection,actor,cid,selected=selected)
        client=self.connections.verified_cached_client(ctx,connection)
        start=self._now()
        obs=await asyncio.wait_for(client.get_procurement_listing_observation(item_id,
                                  expected_account=connection.playerok_account_id),timeout=15)
        current,conn,newrev=await asyncio.to_thread(self._seller_connection,actor,cid,selected=selected)
        require(current.user_id==ctx.user_id and revision==newrev and
                self.connections.verified_cached_client(current,conn) is client and
                type(obs) is ListingObservation and obs.account_id==conn.playerok_account_id
                and obs.item_id==item_id and _revision(obs.revision) and 0<=self._now()-start<=60,
                "listing_connection_changed")
        return SellerListingRead(ctx.user_id,actor,cid,revision,obs,self._now())

    async def read_paid_evidence(self,actor,cid,deal_id,item_id=None,*,selected=True):
        """Read-only missing-field diagnosis, no proof creation or state mutation."""
        ctx,connection,revision=await asyncio.to_thread(self._seller_connection,actor,cid,selected=selected,payment=True)
        client=self.connections.verified_cached_client(ctx,connection)
        def current_scope():
            # Executed by the actual adapter after awaited rate/read admission.
            try:
                current,conn,newrev=self._seller_connection(actor,cid,selected=selected,payment=True)
                valid=(current.user_id==ctx.user_id and revision==newrev and
                       self.connections.verified_cached_client(current,conn) is client)
            except Exception:
                raise ClientForbidden("paid_evidence_scope_changed") from None
            if not valid:
                raise ClientForbidden("paid_evidence_scope_changed")
        report=await asyncio.wait_for(client.get_procurement_paid_evidence_availability(deal_id,
                        expected_item=item_id,expected_account=connection.playerok_account_id,before_read=current_scope),timeout=15)
        current,conn,newrev=await asyncio.to_thread(self._seller_connection,actor,cid,selected=selected,payment=True)
        require(current.user_id==ctx.user_id and revision==newrev and
                self.connections.verified_cached_client(current,conn) is client
                and type(report) is PaidEvidenceAvailability and report.can_submit is False,
                "paid_evidence_scope_changed")
        return report

    def _operator(self,actor):
        owner=self.perms.require_owner(actor)
        require(self.perms.config.mock_mode is False,"mock_disabled")
        row=self.repo.scope(owner.id).get_plugin_connection("yupay_reseller")
        require(row and row["status"]=="active" and row["user_id"]==owner.id and row["secret_ref"],
                "operator_connection_unverified")
        return owner,row["secret_ref"]

    def read_operator_voucher(self,actor,brand,sku):
        """Authenticated exact SKU metadata; not denomination/equivalence proof."""
        return self.read_operator_vouchers(actor,((brand,sku),))[0]

    def read_operator_vouchers(self,actor,specs):
        """One authenticated profile and one brand GET per distinct brand.

        Bounded seller-selected exact SKUs only. Recheck operator scope before
        each request and after reads; no order, stock promise or guessed identity.
        """
        require(type(specs) is tuple and 1<=len(specs)<=6 and
                all(type(x) is tuple and len(x)==2 and type(x[0]) is str
                    and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,119}",x[0]) and x[0] not in ("orders","check")
                    and type(x[1]) is str and str(UUID(x[1]))==x[1] for x in specs)
                and len(set(specs))==len(specs),"sku")
        owner,ref=self._operator(actor)
        key=self.secrets.get(ref,owner.id)
        start=self._now()
        def current():
            who,new_ref=self._operator(actor)
            require(who.id==owner.id and ref==new_ref and 0<=self._now()-start<=60,"operator_connection_changed")
        brands={}
        with self.transport_factory(key) as t:
            current()
            profile=t.read_profile()
            current()
            for brand,_ in specs:
                if brand not in brands:
                    current()
                    brands[brand]=(t.brand("vouchers",brand),self._now())
                    current()
        merchant=profile["merchant_id"]
        require(_ref(merchant),"operator_identity")
        out=[]
        for brand,sku in specs:
            data,observed=brands[brand]
            require(type(data.get("brand")) is dict and data["brand"].get("slug")==brand
                    and _ref(data["brand"].get("region")),"voucher_region")
            rows=[r for r in data["skus"] if type(r) is dict and r.get("sku_id")==sku]
            require(len(rows)==1,"sku")
            row=rows[0]
            name=row.get("name")
            require(type(name) is str and 0<len(name)<=256 and name==name.strip() and name.isprintable()
                    and "fields" in row and row["fields"] in (None,[]) and row.get("currency","USD")=="USD"
                    and type(row.get("in_stock")) is bool,"voucher_identity_unverified")
            stock=row.get("stock")
            require(stock is None or type(stock) is int and stock>=0,"stock_unverified")
            out.append(OperatorVoucherRead(owner.id,actor,merchant,operator_revision(owner.id,"yupay_reseller",merchant,ref),
                  brand,sku,name,data["brand"]["region"],observed,row["in_stock"] and (stock is None or stock>0),
                  format(usd(row.get("price_usd")),"f")))
        current()
        return tuple(out)

    @staticmethod
    def _listing_payload(read):
        obs=read.observation
        return dict(user_id=read.user_id,telegram_id=read.telegram_id,connection_id=read.connection_id,
                    credential_revision=read.credential_revision,account_id=obs.account_id,item_id=obs.item_id,
                    game_id=obs.game_id,category_id=obs.category_id,obtaining_id=obs.obtaining_id,
                    option_digest=digest(obs.options),revision=obs.revision)

    @staticmethod
    def _operator_payload(read):
        return dict(owner_user_id=read.owner_user_id,owner_telegram_id=read.owner_telegram_id,merchant=read.merchant,
                    credential_revision=read.credential_revision,brand=read.brand,sku=read.sku,name=read.name,
                    region=read.region,section="vouchers")

    def _current(self,c,listing,operator):
        # Current DB revisions, not whichever store happens to be active in UI.
        row=c.execute("SELECT p.encrypted_credentials_reference AS ref FROM playerok_connections p JOIN users u ON u.id=p.user_id "
                      "WHERE p.user_id=? AND u.telegram_id=? AND u.status='active' AND p.id=? "
                      "AND p.playerok_account_id=? AND p.connection_status='active'",
                      (listing["user_id"],listing["telegram_id"],listing["connection_id"],listing["account_id"])).fetchone()
        require(row and seller_revision(listing["user_id"],listing["connection_id"],listing["account_id"],row["ref"])
                ==listing["credential_revision"],"listing_connection_changed")
        current=self.rules._seller(listing["telegram_id"])
        require(current.user_id==listing["user_id"],"seller_grants_changed")
        owner=self.perms.require_owner(operator["owner_telegram_id"])
        r=c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key='yupay_reseller' AND status='active'",
                    (owner.id,)).fetchone()
        require(owner.id==operator["owner_user_id"] and r and operator_revision(owner.id,"yupay_reseller",operator["merchant"],r["secret_ref"])
                ==operator["credential_revision"],"operator_connection_changed")

    def _evidence(self,listing,operator):
        now=self._now()
        require(type(listing) is SellerListingRead and type(listing.observation) is ListingObservation
                and type(operator) is OperatorVoucherRead and type(listing.observed_at) is int and type(operator.observed_at) is int
                and 0<=now-listing.observed_at<=60 and 0<=now-operator.observed_at<=60,"identity_evidence_stale")
        return self._listing_payload(listing),self._operator_payload(operator)

    def attest(self,actor,listing,operator,terms: MappingAttestation):
        with self.repo.db.tx(durable=True) as c:
            return self._attest_in_transaction(c,actor,listing,operator,terms)

    def _attest_in_transaction(self,c,actor,listing,operator,terms: MappingAttestation):
        owner=self.perms.require_owner(actor)
        left,right=self._evidence(listing,operator)
        now=self._now()
        require(type(terms) is MappingAttestation and type(terms.product) is ProductIdentity and terms.product.valid()
                and listing.observation.status=="APPROVED" and terms.product.fulfillment=="voucher_code" and terms.product.region==operator.region
                and all(_ref(ref) for ref in (terms.listing_spec_ref,terms.supplier_spec_ref,terms.provider_authority_ref,
                                               terms.distribution_authority_ref))
                and terms.attest=="verified_exact_specifications_and_distribution"
                and type(terms.expires_at) is int and now<terms.expires_at<=now+30*86400
                and right["owner_user_id"]==owner.id and right["owner_telegram_id"]==actor,"identity_attestation_required")
        payload=dict(listing=left,operator=right,attestation=asdict(terms))
        revision=digest(payload)
        self._evidence(listing,operator)
        self._current(c,left,right)
        prior=c.execute("SELECT mapping_id FROM auto_procurement_identity_mappings WHERE payload_digest=?",(revision,)).fetchone()
        if prior:
            require(not c.execute("SELECT 1 FROM auto_procurement_identity_revocations WHERE mapping_id=?",(prior["mapping_id"],)).fetchone(),
                    "identity_revoked")
            return prior["mapping_id"]
        mid=uuid4().hex
        c.execute("INSERT INTO auto_procurement_identity_mappings(mapping_id,user_id,telegram_id,connection_id,account_id,item_id,"
                  "owner_user_id,owner_telegram_id,payload_json,payload_digest,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  (mid,listing.user_id,listing.telegram_id,listing.connection_id,left["account_id"],left["item_id"],
                   owner.id,actor,json.dumps(payload,sort_keys=True,separators=(",",":")),revision,now,terms.expires_at))
        return mid

    def proofs(self,actor,mapping_id,listing,operator):
        left,right=self._evidence(listing,operator)
        seller=self.rules._seller(actor)
        require(seller.user_id==listing.user_id and actor==listing.telegram_id,"seller_scope")
        with self.repo.db.tx(write=False) as c:
            row=c.execute("SELECT * FROM auto_procurement_identity_mappings WHERE mapping_id=? AND user_id=? AND telegram_id=?",
                          (mapping_id,seller.user_id,actor)).fetchone()
            require(row and row["expires_at"]>self._now() and not c.execute(
                "SELECT 1 FROM auto_procurement_identity_revocations WHERE mapping_id=?",(mapping_id,)).fetchone(),"identity_mapping_unavailable")
            payload=json.loads(row["payload_json"])
            require(digest(payload)==row["payload_digest"] and payload["listing"]==left and payload["operator"]==right
                    and row["expires_at"]==payload["attestation"]["expires_at"],"identity_mapping_changed")
            self._current(c,left,right)
            terms=payload["attestation"]
            product=ProductIdentity(**terms["product"])
            # Pin the observed listing content and exact structured identity. The
            # route separately includes this durable mapping version/ref.
            proof=ListingProof(listing.user_id,listing.connection_id,left["account_id"],left["item_id"],
                digest([left["revision"],asdict(product)]),listing.credential_revision,product,listing.observed_at,
                "authenticated_listing_detail",False)
            route=ApprovedRoute("yupay_reseller",operator.merchant,operator.sku,operator.credential_revision,
                "mapping:"+mapping_id,terms["provider_authority_ref"],terms["distribution_authority_ref"])
            require(proof.valid(self._now()) and route.valid(),"identity_proof_invalid")
            return proof,RouteProof(route,product,operator.owner_user_id,operator.observed_at,
                                   "owner_attested_exact_specification_and_distribution")

    def revoke(self,actor,mapping_id):
        owner=self.perms.require_owner(actor)
        with self.repo.db.tx(durable=True) as c:
            row=c.execute("SELECT 1 FROM auto_procurement_identity_mappings WHERE mapping_id=? AND owner_user_id=?",
                          (mapping_id,owner.id)).fetchone()
            require(row,"identity_mapping_unavailable")
            prior=c.execute("SELECT 1 FROM auto_procurement_identity_revocations WHERE mapping_id=?",(mapping_id,)).fetchone()
            if not prior:
                c.execute("INSERT INTO auto_procurement_identity_revocations(mapping_id,actor_telegram_id,revoked_at) VALUES(?,?,?)",
                          (mapping_id,actor,self._now()))
