-- One internal operation and one hold per exact marketplace sale.
CREATE TABLE procurement_purchases (
    purchase_id TEXT PRIMARY KEY NOT NULL,
    user_id INTEGER NOT NULL REFERENCES procurement_accounts(user_id),
    account_id TEXT NOT NULL,
    deal_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    amount_minor INTEGER NOT NULL CHECK(typeof(amount_minor)='integer' AND amount_minor BETWEEN 1 AND 9007199254740991),
    currency TEXT NOT NULL CHECK(currency='RUB'),
    hold_id INTEGER NOT NULL UNIQUE REFERENCES procurement_entries(id),
    UNIQUE(user_id,account_id,deal_id)
) WITHOUT ROWID;

CREATE TABLE procurement_proofs (
    proof_ref TEXT PRIMARY KEY NOT NULL,
    purchase_id TEXT NOT NULL REFERENCES procurement_purchases(purchase_id),
    outcome TEXT NOT NULL CHECK(outcome IN ('SUCCESS','DECLINED','REFUNDED','BUYER_REVERSED')),
    entry_id INTEGER UNIQUE REFERENCES procurement_entries(id),
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE(purchase_id,outcome),
    CHECK((outcome='BUYER_REVERSED')=(entry_id IS NULL))
) WITHOUT ROWID;
CREATE UNIQUE INDEX procurement_single_decision ON procurement_proofs(purchase_id)
    WHERE outcome IN ('SUCCESS','DECLINED');

CREATE TRIGGER procurement_purchase_fixed BEFORE UPDATE ON procurement_purchases
BEGIN SELECT RAISE(ABORT,'immutable purchase'); END;
CREATE TRIGGER procurement_purchase_keep BEFORE DELETE ON procurement_purchases
BEGIN SELECT RAISE(ABORT,'immutable purchase'); END;
CREATE TRIGGER procurement_purchase_no_replace BEFORE INSERT ON procurement_purchases
WHEN EXISTS (SELECT 1 FROM procurement_purchases WHERE purchase_id=NEW.purchase_id OR hold_id=NEW.hold_id
    OR (user_id=NEW.user_id AND account_id=NEW.account_id AND deal_id=NEW.deal_id))
BEGIN SELECT RAISE(ABORT,'duplicate purchase'); END;

CREATE TRIGGER procurement_proof_fixed BEFORE UPDATE ON procurement_proofs
BEGIN SELECT RAISE(ABORT,'immutable settlement'); END;
CREATE TRIGGER procurement_proof_keep BEFORE DELETE ON procurement_proofs
BEGIN SELECT RAISE(ABORT,'immutable settlement'); END;
CREATE TRIGGER procurement_proof_no_replace BEFORE INSERT ON procurement_proofs
WHEN EXISTS (SELECT 1 FROM procurement_proofs WHERE proof_ref=NEW.proof_ref OR entry_id=NEW.entry_id
    OR (purchase_id=NEW.purchase_id AND (outcome=NEW.outcome
        OR (outcome IN ('SUCCESS','DECLINED') AND NEW.outcome IN ('SUCCESS','DECLINED')))))
BEGIN SELECT RAISE(ABORT,'duplicate settlement'); END;
