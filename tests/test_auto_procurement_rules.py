"""Real temporary DB permissions and durable disabled rule approvals, no network."""
from dataclasses import replace
import sqlite3
from core.permissions import AccessDenied
from database.models import Plan
from modules.auto_procurement_plan import ProductIdentity,ApprovedRoute
from modules.auto_procurement_rules import AutoRuleStore,ListingProof,RouteProof,RuleTerms,seller_revision,operator_revision
from tests.base import Base,A,B,OWNER


class TestAutoRules(Base):
    def setUp(self):
        super().setUp()
        self.give(A,Plan.ULTRA);self.give(B,Plan.ULTRA)
        self.cid=self.connect_test_account(A,"account-a")
        self.connect_test_account(B,"account-b")
        seller=self.scope(A).get_connection(self.cid)
        self.owner_ref="0123456789abcdef"*2
        self.scope(OWNER).save_plugin_connection("yupay_reseller",self.owner_ref)
        self.product=ProductIdentity("Steam","gift_card","10","USD","US","Steam","voucher_code","standard","us-credit")
        self.proof=ListingProof(self.scope(A).user_id,self.cid,"account-a","item-a","a"*64,
            seller_revision(self.scope(A).user_id,self.cid,"account-a",seller.credentials_ref),
            self.product,int(self.now.timestamp()),"authenticated_listing_detail",False)
        self.route=ApprovedRoute("yupay_reseller","merchant-a","sku-a",
            operator_revision(self.scope(OWNER).user_id,"yupay_reseller","merchant-a",self.owner_ref),
            "identity-evidence","provider-evidence","distribution-evidence")
        self.route_proof=RouteProof(self.route,self.product,self.scope(OWNER).user_id,int(self.now.timestamp()),
                                   "verified_supplier_contract_and_distribution")
        self.terms=RuleTerms(10000,1000,20000,3,3600,"NEXT")
        self.rules=AutoRuleStore(self.perms)

    def draft(self,**kw):
        return self.rules.save_draft(A,self.proof,kw.get("terms",self.terms),(self.route,),
                                     request_key=kw.get("key","rule-request-0001"))
    def seller_ack(self,d,**kw):
        return self.rules.acknowledge(A,d["rule_id"],d["revision"],kw.get("proof",self.proof),confirm=kw.get("confirm",True))
    def owner_review(self,d,**kw):
        return self.rules.review(OWNER,d["rule_id"],d["revision"],self.proof,kw.get("routes",(self.route_proof,)),
                                 confirm=True,review_reference="owner-exact-evidence")

    def test_durable_dual_approval_disabled_by_schema(self):
        d=self.draft()
        self.assertEqual(self.draft(),d)
        self.assertFalse(d["can_submit"])
        with self.assertRaisesRegex(ValueError,"rule_review_missing"):
            self.rules.reviewed(A,d["rule_id"],self.proof)
        self.seller_ack(d);self.seller_ack(d)
        with self.assertRaisesRegex(ValueError,"rule_review_missing"):
            self.rules.reviewed(A,d["rule_id"],self.proof)
        self.owner_review(d);self.owner_review(d)
        rule=AutoRuleStore(self.perms).reviewed(A,d["rule_id"],self.proof)
        self.assertFalse(rule.enabled)
        self.assertEqual((rule.product,rule.routes,rule.max_minor),(self.product,(self.route,),10000))
        self.assertEqual(self.rules.stop(A,d["rule_id"]),d)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_procurement_rule_versions").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_procurement_rule_approvals").fetchone()[0],2)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM procurement_entries").fetchone()[0],0)
            self.assertNotIn(self.owner_ref,c.execute("SELECT payload_json FROM auto_procurement_rule_versions").fetchone()[0])
        for sql in ("UPDATE auto_procurement_rule_slots SET stopped=0",
                    "DELETE FROM auto_procurement_rule_approvals",
                    "UPDATE auto_procurement_rule_versions SET payload_json='{}'",
                    "INSERT OR REPLACE INTO auto_procurement_rule_versions SELECT * FROM auto_procurement_rule_versions"):
            with self.assertRaises(sqlite3.IntegrityError),self.db.tx() as c:
                c.execute(sql)

    def test_scope_versions_and_explicit_confirmation(self):
        d=self.draft()
        for change in ({"confirm":False},{"proof":replace(self.proof,item_id="other")},
                       {"proof":replace(self.proof,product=replace(self.product,region="EU"))}):
            with self.assertRaises(ValueError):
                self.seller_ack(d,**change)
        with self.assertRaises(ValueError):
            self.rules.acknowledge(B,d["rule_id"],d["revision"],self.proof,confirm=True)
        with self.assertRaises(AccessDenied):
            self.rules.review(B,d["rule_id"],d["revision"],self.proof,(self.route_proof,),
                              confirm=True,review_reference="fake")
        with self.assertRaisesRegex(ValueError,"rule_request_conflict"):
            self.draft(terms=replace(self.terms,max_minor=9999))
        self.seller_ack(d);self.owner_review(d)
        new=self.draft(terms=replace(self.terms,max_minor=9999),key="rule-request-0002")
        self.assertEqual(new["version"],2)
        with self.assertRaisesRegex(ValueError,"rule_superseded"):
            self.rules.reviewed(A,d["rule_id"],self.proof)
        with self.assertRaisesRegex(ValueError,"rule_superseded"):
            self.rules.stop(A,d["rule_id"])
        with self.assertRaises(ValueError):
            self.rules.stop(B,new["rule_id"])

    def test_real_bound_shop_and_route_revision(self):
        d=self.draft();self.seller_ack(d)
        for change in ({"source":"reference"},{"product":replace(self.product,amount="20")},
                       {"operator_user_id":self.scope(B).user_id},{"observed_at":int(self.now.timestamp())-301}):
            with self.assertRaisesRegex(ValueError,"route_proof_unverified"):
                self.owner_review(d,routes=(replace(self.route_proof,**change),))
        self.owner_review(d)
        second=self.connect_test_account(A,"account-a2")
        self.assertTrue(self.scope(A).set_active_connection(second))
        # Background read uses exact bound account, not current UI selection.
        self.assertEqual(self.rules.reviewed(A,d["rule_id"],self.proof).connection_id,self.cid)
        with self.assertRaises(ValueError):
            self.seller_ack(d)
        self.scope(OWNER).save_plugin_connection("yupay_reseller","fedcba9876543210"*2)
        with self.assertRaisesRegex(ValueError,"operator_connection_changed"):
            self.rules.reviewed(A,d["rule_id"],self.proof)

    def test_missing_structured_identity_and_team_are_not_approvals(self):
        with self.assertRaises(ValueError):
            self.rules.save_draft(A,replace(self.proof,quantity_item=True),self.terms,(self.route,),request_key="rule-bad-000001")
        self.scope(A).team_member_add(771500,"operator");self.accept_team_invite(771500)
        with self.assertRaises((AccessDenied,ValueError)):
            self.rules.save_draft(771500,self.proof,self.terms,(self.route,),request_key="rule-bad-000002")

    def _budget_fixture(self):
        from database.procurement_budget import PaidRuleClaim
        from database.procurement_settlement import Purchase, PurchaseLedger
        d=self.draft(terms=replace(self.terms,daily_minor=15000,daily_count=2))
        self.seller_ack(d);self.owner_review(d)
        uid=self.scope(A).user_id
        with self.db.tx() as c:
            c.execute("INSERT INTO procurement_accounts VALUES (?,'RUB','fixture')",(uid,))
            c.execute("INSERT INTO procurement_entries(user_id,currency,kind,amount_minor,evidence_ref) "
                      "VALUES(?,'RUB','credit',100000,'budget-fixture')",(uid,))
        claim=PaidRuleClaim(d["rule_id"],d["revision"],"b"*64)
        purchase=Purchase("budget-1",uid,"account-a","deal-one","c"*64,9000,"RUB")
        return claim,purchase,PurchaseLedger(self.db,lambda c,ref:None)

    def test_budget_atomic_and_across_rule_revisions(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from database.procurement_budget import PaidRuleClaim,BudgetUnavailable,budget_snapshot
        from database.procurement_settlement import Conflict
        claim,p,ledger=self._budget_fixture()
        second=replace(p,purchase_id="budget-2",deal_id="deal-two")
        barrier=Barrier(2)
        def run(purchase):
            barrier.wait(timeout=5)
            try:
                return ledger.reserve(purchase,paid_rule=claim)[1]
            except BudgetUnavailable:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(run,(p,second))),[False,True])
        with self.db.tx(write=False) as c:
            accepted=c.execute("SELECT purchase_id FROM procurement_paid_claims").fetchone()[0]
            view=budget_snapshot(c,claim,p.user_id,p.account_id)
            self.assertEqual((view["used_minor"],view["used_count"],view["available_minor"]),(9000,1,91000))
        winner=p if accepted==p.purchase_id else second
        self.assertFalse(ledger.reserve(winner,paid_rule=claim)[1])
        with self.assertRaises(Conflict):
            ledger.reserve(winner,paid_rule=replace(claim,target_digest="d"*64))
        # Same product card, newly approved version, cannot reset today's cap.
        d=self.draft(terms=replace(self.terms,daily_minor=15000,daily_count=2),key="budget-next-rule")
        self.seller_ack(d);self.owner_review(d)
        new=PaidRuleClaim(d["rule_id"],d["revision"],"e"*64)
        with self.db.tx(write=False) as c:
            with self.assertRaises(BudgetUnavailable):
                budget_snapshot(c,claim,p.user_id,p.account_id)
            self.assertEqual(budget_snapshot(c,new,p.user_id,p.account_id)["used_minor"],9000)
        with self.assertRaises(BudgetUnavailable):
            ledger.reserve(replace(p,purchase_id="budget-3",deal_id="deal-three"),paid_rule=new)
        small=replace(p,purchase_id="budget-small",deal_id="deal-small",amount_minor=5000)
        self.assertTrue(ledger.reserve(small,paid_rule=new)[1])
        with self.assertRaises(BudgetUnavailable):
            ledger.reserve(replace(p,purchase_id="budget-over",deal_id="deal-over",amount_minor=1),paid_rule=new)
        with self.db.tx(write=False) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM procurement_paid_claims").fetchone()[0],2)
            self.assertEqual(c.execute("SELECT count(*) FROM procurement_purchases").fetchone()[0],2)
            self.assertEqual(c.execute("SELECT count(*) FROM processed_events WHERE event_type='fulfillment_procurement'").fetchone()[0],2)
            self.assertEqual(c.execute("SELECT stopped FROM auto_procurement_rule_slots").fetchone()[0],1)
        for sql in ("UPDATE procurement_paid_claims SET target_digest='x'","DELETE FROM procurement_paid_claims"):
            with self.assertRaises(sqlite3.IntegrityError),self.db.tx() as c:
                c.execute(sql)

    def test_budget_manual_and_unattributed_unknown_not_same(self):
        from database.procurement_budget import BudgetUnavailable,budget_snapshot
        from database.procurement_settlement import Outcome,VerifiedProof
        claim,p,ledger=self._budget_fixture()
        manual=replace(p,purchase_id="manual-budget",deal_id="manual:budget",amount_minor=1000)
        with self.assertRaises(ValueError):
            ledger.reserve(manual,paid_rule=claim)
        ledger.reserve(manual)
        ledger.reserve(p,paid_rule=claim)
        ledger.lookup=lambda c,ref:VerifiedProof(p,ref,Outcome.DECLINED)
        ledger.reconcile(p,"declined-budget")
        with self.db.tx(write=False) as c:
            view=budget_snapshot(c,claim,p.user_id,p.account_id)
            self.assertEqual((view["used_minor"],view["used_count"],view["available_minor"]),(9000,1,99000))
        # Legacy un-attributed hold cannot be inferred from current rule/card.
        ledger.reserve(replace(p,purchase_id="unattributed",deal_id="unattributed",amount_minor=1))
        with self.db.tx(write=False) as c:
            with self.assertRaisesRegex(BudgetUnavailable,"unattributed_paid_hold"):
                budget_snapshot(c,claim,p.user_id,p.account_id)
        with self.assertRaises(BudgetUnavailable):
            ledger.reserve(replace(p,purchase_id="denied",deal_id="denied",amount_minor=1),paid_rule=claim)

    def test_budget_utc_day_and_isolation(self):
        from database.procurement_budget import BudgetUnavailable,attribute,budget_snapshot
        claim,p,ledger=self._budget_fixture()
        # Historical synthetic hold from yesterday: still reserved in wallet,
        # but not charged anew against today's gross daily attempted volume.
        with self.db.tx(durable=True) as c:
            yesterday=c.execute("SELECT CAST(strftime('%s','now') AS INTEGER)-86400").fetchone()[0]
            hold=c.execute("INSERT INTO procurement_entries(user_id,currency,kind,amount_minor,evidence_ref,reservation,recorded_at) "
                           "VALUES(?,'RUB','hold',?,?,?,strftime('%Y-%m-%dT%H:%M:%SZ',?,'unixepoch'))",
                           (p.user_id,p.amount_minor,"yesterday-fixture",p.purchase_id,yesterday)).lastrowid
            c.execute("INSERT INTO procurement_purchases(purchase_id,user_id,account_id,deal_id,fingerprint,amount_minor,currency,hold_id) "
                      "VALUES(?,?,?,?,?,?,?,?)",(p.purchase_id,p.user_id,p.account_id,p.deal_id,p.fingerprint,p.amount_minor,p.currency,hold))
            attribute(c,claim,p.purchase_id,yesterday)
        with self.db.tx(write=False) as c:
            view=budget_snapshot(c,claim,p.user_id,p.account_id)
            self.assertEqual((view["used_minor"],view["used_count"],view["available_minor"]),(0,0,91000))
            self.assertEqual(view["period_start"]%86400,0)
            self.assertEqual(view["period_end"]-view["period_start"],86400)
            for uid,account in ((self.scope(B).user_id,"account-b"),(p.user_id,"account-b")):
                with self.assertRaises(BudgetUnavailable):
                    budget_snapshot(c,claim,uid,account)
        self.assertTrue(ledger.reserve(replace(p,purchase_id="today",deal_id="today"),paid_rule=claim)[1])
        self.scope(A).disable_connection_and_take_credentials_ref(self.cid)
        with self.db.tx(write=False) as c:
            with self.assertRaises(BudgetUnavailable):
                budget_snapshot(c,claim,p.user_id,p.account_id)
