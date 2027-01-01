-- Immutable attribution of an internal paid-sale hold to the exact approved
-- card rule. This does not enable rules, approve payment or submit anything.
-- A monotonic generation distinguishes explicit STOP or rule replacement
-- even if they happen in the same second as a claimed purchase.
ALTER TABLE auto_procurement_rule_slots ADD COLUMN stop_generation INTEGER NOT NULL DEFAULT 0
    CHECK(typeof(stop_generation)='integer' AND stop_generation>=0);
CREATE TRIGGER auto_rule_slot_generation BEFORE UPDATE ON auto_procurement_rule_slots
WHEN NEW.stop_generation<>OLD.stop_generation+1
BEGIN SELECT RAISE(ABORT,'auto rule stop generation must advance'); END;
CREATE TABLE procurement_paid_claims (
    purchase_id TEXT PRIMARY KEY NOT NULL REFERENCES procurement_purchases(purchase_id),
    rule_id TEXT NOT NULL REFERENCES auto_procurement_rule_versions(rule_id),
    rule_revision TEXT NOT NULL CHECK(length(rule_revision)=64),
    target_digest TEXT NOT NULL CHECK(length(target_digest)=64),
    claimed_at INTEGER NOT NULL CHECK(typeof(claimed_at)='integer' AND claimed_at>0),
    rule_stop_generation INTEGER NOT NULL CHECK(typeof(rule_stop_generation)='integer' AND rule_stop_generation>=0)
) WITHOUT ROWID;
CREATE INDEX procurement_paid_claims_rule ON procurement_paid_claims(rule_id,claimed_at);
CREATE TRIGGER procurement_paid_claims_match BEFORE INSERT ON procurement_paid_claims
WHEN EXISTS (SELECT 1 FROM procurement_paid_claims WHERE purchase_id=NEW.purchase_id)
 OR NOT EXISTS (
    SELECT 1 FROM procurement_purchases p
    JOIN procurement_entries h ON h.id=p.hold_id AND h.user_id=p.user_id AND h.kind='hold'
    JOIN auto_procurement_rule_versions r ON r.rule_id=NEW.rule_id
    JOIN auto_procurement_rule_slots s ON s.current_rule_id=r.rule_id
      AND s.user_id=r.user_id AND s.account_id=r.account_id AND s.item_id=r.item_id
    JOIN auto_procurement_rule_approvals a ON a.rule_id=r.rule_id AND a.role='seller' AND a.payload_digest=r.payload_digest
    JOIN auto_procurement_rule_approvals b ON b.rule_id=r.rule_id AND b.role='owner' AND b.payload_digest=r.payload_digest
    WHERE p.purchase_id=NEW.purchase_id AND p.user_id=r.user_id AND p.account_id=r.account_id
      AND r.payload_digest=NEW.rule_revision AND s.stop_generation=NEW.rule_stop_generation
      AND NEW.claimed_at=CAST(strftime('%s',h.recorded_at) AS INTEGER) AND p.deal_id NOT LIKE 'manual:%' AND p.deal_id NOT LIKE 'intent:%'
 )
BEGIN SELECT RAISE(ABORT,'invalid paid claim'); END;
CREATE TRIGGER procurement_paid_claims_fixed BEFORE UPDATE ON procurement_paid_claims
BEGIN SELECT RAISE(ABORT,'immutable paid claim'); END;
CREATE TRIGGER procurement_paid_claims_keep BEFORE DELETE ON procurement_paid_claims
BEGIN SELECT RAISE(ABORT,'immutable paid claim'); END;
