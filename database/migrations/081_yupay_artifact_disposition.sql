-- Once a purchased code has been revealed or claimed for delivery, it cannot
-- be assigned to another path. Neither this table nor a claim authorizes send.
CREATE TABLE yupay_artifact_dispositions (
    order_id TEXT PRIMARY KEY NOT NULL REFERENCES yupay_live_manual_orders(order_id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
    artifact_digest TEXT NOT NULL CHECK(length(artifact_digest)=64),
    kind TEXT NOT NULL CHECK(kind IN ('manual_reveal','delivery_claim')),
    target_digest TEXT NOT NULL CHECK(length(target_digest)=64),
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
) WITHOUT ROWID;

CREATE TRIGGER yupay_artifact_disposition_verify BEFORE INSERT ON yupay_artifact_dispositions
WHEN NOT EXISTS (
    SELECT 1 FROM yupay_live_manual_orders o
    JOIN procurement_purchases p ON p.purchase_id=o.order_id AND p.user_id=o.user_id AND p.fingerprint=o.fingerprint
    JOIN procurement_proofs r ON r.purchase_id=p.purchase_id AND r.outcome='SUCCESS'
    JOIN procurement_entries e ON e.id=r.entry_id AND e.user_id=p.user_id AND e.currency='RUB'
    WHERE o.order_id=NEW.order_id AND o.user_id=NEW.user_id AND o.fingerprint=NEW.fingerprint
      AND o.state='delivered' AND o.artifact_ref IS NOT NULL AND o.artifact_digest=NEW.artifact_digest
      AND e.kind='capture' AND e.reservation=p.purchase_id AND e.amount_minor=o.actual_minor
      AND NOT EXISTS (SELECT 1 FROM procurement_proofs bad WHERE bad.purchase_id=p.purchase_id
                      AND bad.outcome IN ('REFUNDED','BUYER_REVERSED','DECLINED'))
)
BEGIN SELECT RAISE(ABORT,'uncaptured or mismatched voucher'); END;

CREATE TRIGGER yupay_artifact_disposition_fixed BEFORE UPDATE ON yupay_artifact_dispositions
BEGIN SELECT RAISE(ABORT,'immutable voucher disposition'); END;
CREATE TRIGGER yupay_artifact_disposition_keep BEFORE DELETE ON yupay_artifact_dispositions
BEGIN SELECT RAISE(ABORT,'immutable voucher disposition'); END;
CREATE TRIGGER yupay_artifact_disposition_no_replace BEFORE INSERT ON yupay_artifact_dispositions
WHEN EXISTS (SELECT 1 FROM yupay_artifact_dispositions WHERE order_id=NEW.order_id)
BEGIN SELECT RAISE(ABORT,'voucher disposition already exists'); END;
