-- Separate automatic paid-sale provider journal. Manual-intent endpoints
-- cannot load or reveal this artifact. No activation or order submission.
CREATE TABLE yupay_paid_voucher_orders (
    order_id TEXT PRIMARY KEY NOT NULL REFERENCES procurement_paid_claims(purchase_id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
    merchant_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    price_cap TEXT NOT NULL,
    policy_id TEXT NOT NULL REFERENCES yupay_operator_funding_policies(policy_id),
    price_json TEXT NOT NULL,
    claimed_at INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'unknown' CHECK(state IN ('unknown','pending','delivered','refunded','declined')),
    remote_ref TEXT,
    pin_json TEXT,
    artifact_ref TEXT,
    artifact_digest TEXT CHECK(artifact_digest IS NULL OR length(artifact_digest)=64),
    actual_minor INTEGER CHECK(actual_minor IS NULL OR (typeof(actual_minor)='integer' AND actual_minor>0 AND actual_minor<=9007199254740991)),
    UNIQUE(merchant_id,remote_ref),
    CHECK((remote_ref IS NULL)=(pin_json IS NULL)),
    CHECK((state IN ('pending','delivered','refunded'))=(remote_ref IS NOT NULL)),
    CHECK((state='delivered')=(artifact_ref IS NOT NULL)),
    CHECK((artifact_ref IS NULL)=(artifact_digest IS NULL)),
    CHECK((state='delivered')=(actual_minor IS NOT NULL))
);
CREATE TRIGGER yupay_paid_order_match BEFORE INSERT ON yupay_paid_voucher_orders
WHEN EXISTS (SELECT 1 FROM yupay_live_manual_intents WHERE order_id=NEW.order_id)
 OR EXISTS (SELECT 1 FROM yupay_paid_voucher_orders WHERE order_id=NEW.order_id)
 OR NEW.state<>'unknown'
 OR NOT EXISTS (SELECT 1 FROM procurement_purchases p JOIN procurement_paid_claims a ON a.purchase_id=p.purchase_id
     JOIN yupay_operator_funding_policies f ON f.policy_id=NEW.policy_id AND f.merchant_id=NEW.merchant_id
     WHERE p.purchase_id=NEW.order_id AND p.user_id=NEW.user_id AND p.fingerprint=NEW.fingerprint
       AND a.claimed_at=NEW.claimed_at)
BEGIN SELECT RAISE(ABORT,'invalid paid voucher journal'); END;
CREATE TRIGGER yupay_paid_order_identity BEFORE UPDATE OF order_id,user_id,fingerprint,merchant_id,sku,price_cap,policy_id,price_json,claimed_at ON yupay_paid_voucher_orders
BEGIN SELECT RAISE(ABORT,'immutable paid voucher'); END;
CREATE TRIGGER yupay_paid_order_final BEFORE UPDATE ON yupay_paid_voucher_orders
WHEN OLD.state IN ('delivered','refunded','declined')
 OR (OLD.remote_ref IS NOT NULL AND (NEW.remote_ref IS NOT OLD.remote_ref OR NEW.pin_json IS NOT OLD.pin_json))
 OR (OLD.state='pending' AND NEW.state NOT IN ('pending','delivered','refunded'))
BEGIN SELECT RAISE(ABORT,'immutable paid voucher state'); END;
CREATE TRIGGER yupay_paid_order_keep BEFORE DELETE ON yupay_paid_voucher_orders
BEGIN SELECT RAISE(ABORT,'immutable paid voucher'); END;
CREATE TRIGGER yupay_paid_remote_unique BEFORE UPDATE OF remote_ref ON yupay_paid_voucher_orders
WHEN NEW.remote_ref IS NOT NULL AND EXISTS (SELECT 1 FROM yupay_live_manual_orders
   WHERE merchant_id=NEW.merchant_id AND remote_ref=NEW.remote_ref)
BEGIN SELECT RAISE(ABORT,'provider order already attributed'); END;
CREATE TRIGGER yupay_manual_remote_unique BEFORE UPDATE OF remote_ref ON yupay_live_manual_orders
WHEN NEW.remote_ref IS NOT NULL AND EXISTS (SELECT 1 FROM yupay_paid_voucher_orders
   WHERE merchant_id=NEW.merchant_id AND remote_ref=NEW.remote_ref)
BEGIN SELECT RAISE(ABORT,'provider order already attributed'); END;
CREATE TRIGGER yupay_manual_paid_id_unique BEFORE INSERT ON yupay_live_manual_intents
WHEN EXISTS (SELECT 1 FROM yupay_paid_voucher_orders WHERE order_id=NEW.order_id)
BEGIN SELECT RAISE(ABORT,'provider order already attributed'); END;
ALTER TABLE yupay_operator_funding_policies ADD COLUMN paid_order_checkpoint INTEGER NOT NULL DEFAULT 0 CHECK(paid_order_checkpoint>=0);

-- Exactly one private voucher send attempt for the original paid target.
-- A crash after claim leaves sending/unknown; there is no automatic retry.
CREATE TABLE yupay_paid_voucher_deliveries (
    order_id TEXT PRIMARY KEY NOT NULL REFERENCES yupay_paid_voucher_orders(order_id),
    target_digest TEXT NOT NULL CHECK(length(target_digest)=64),
    artifact_digest TEXT NOT NULL CHECK(length(artifact_digest)=64),
    state TEXT NOT NULL DEFAULT 'sending' CHECK(state IN ('sending','sent','unknown')),
    claimed_at INTEGER NOT NULL,
    completed_at INTEGER,
    CHECK((state='sending')=(completed_at IS NULL))
) WITHOUT ROWID;
CREATE TRIGGER yupay_paid_delivery_exact BEFORE INSERT ON yupay_paid_voucher_deliveries
WHEN NEW.state<>'sending' OR EXISTS (SELECT 1 FROM yupay_paid_voucher_deliveries WHERE order_id=NEW.order_id)
 OR NOT EXISTS (SELECT 1 FROM yupay_paid_voucher_orders o
     JOIN procurement_paid_claims a ON a.purchase_id=o.order_id AND a.target_digest=NEW.target_digest
     JOIN auto_procurement_rule_slots s ON s.current_rule_id=a.rule_id AND s.stop_generation=a.rule_stop_generation
     JOIN procurement_purchases p ON p.purchase_id=o.order_id AND p.user_id=o.user_id AND p.fingerprint=o.fingerprint
     JOIN procurement_proofs r ON r.purchase_id=p.purchase_id AND r.outcome='SUCCESS'
     JOIN procurement_entries e ON e.id=r.entry_id AND e.user_id=p.user_id AND e.currency='RUB'
     WHERE o.order_id=NEW.order_id AND o.state='delivered' AND o.artifact_digest=NEW.artifact_digest
       AND e.kind='capture' AND e.reservation=p.purchase_id AND e.amount_minor=o.actual_minor
       AND NOT EXISTS (SELECT 1 FROM procurement_proofs bad WHERE bad.purchase_id=p.purchase_id
                       AND bad.outcome IN ('REFUNDED','BUYER_REVERSED','DECLINED')))
BEGIN SELECT RAISE(ABORT,'paid voucher not eligible for delivery'); END;
CREATE TRIGGER yupay_paid_delivery_identity BEFORE UPDATE OF order_id,target_digest,artifact_digest,claimed_at ON yupay_paid_voucher_deliveries
BEGIN SELECT RAISE(ABORT,'immutable paid delivery'); END;
CREATE TRIGGER yupay_paid_delivery_final BEFORE UPDATE ON yupay_paid_voucher_deliveries
WHEN OLD.state<>'sending' OR NEW.state NOT IN ('sent','unknown')
BEGIN SELECT RAISE(ABORT,'immutable paid delivery outcome'); END;
CREATE TRIGGER yupay_paid_delivery_keep BEFORE DELETE ON yupay_paid_voucher_deliveries
BEGIN SELECT RAISE(ABORT,'immutable paid delivery'); END;
CREATE TRIGGER yupay_manual_remote_insert_unique BEFORE INSERT ON yupay_live_manual_orders
WHEN NEW.remote_ref IS NOT NULL AND EXISTS (SELECT 1 FROM yupay_paid_voucher_orders
   WHERE merchant_id=NEW.merchant_id AND remote_ref=NEW.remote_ref)
BEGIN SELECT RAISE(ABORT,'provider order already attributed'); END;
