-- Before durable dispositions, delivered voucher codes could have been read.
-- A missing disposition is not proof that an old code is unused. Quarantine
-- every delivered voucher already present, including those never revealed.
CREATE TABLE yupay_legacy_artifact_barrier (
    order_id TEXT PRIMARY KEY NOT NULL REFERENCES yupay_live_manual_orders(order_id)
) WITHOUT ROWID;

INSERT INTO yupay_legacy_artifact_barrier(order_id)
SELECT order_id FROM yupay_live_manual_orders
WHERE state='delivered' AND artifact_ref IS NOT NULL;

CREATE TRIGGER yupay_legacy_barrier_no_insert BEFORE INSERT ON yupay_legacy_artifact_barrier
BEGIN SELECT RAISE(ABORT,'legacy voucher barrier is immutable'); END;
CREATE TRIGGER yupay_legacy_barrier_no_update BEFORE UPDATE ON yupay_legacy_artifact_barrier
BEGIN SELECT RAISE(ABORT,'legacy voucher barrier is immutable'); END;
CREATE TRIGGER yupay_legacy_barrier_no_delete BEFORE DELETE ON yupay_legacy_artifact_barrier
BEGIN SELECT RAISE(ABORT,'legacy voucher barrier is immutable'); END;

CREATE TRIGGER yupay_legacy_artifact_no_delivery BEFORE INSERT ON yupay_artifact_dispositions
WHEN NEW.kind='delivery_claim' AND EXISTS (
    SELECT 1 FROM yupay_legacy_artifact_barrier WHERE order_id=NEW.order_id
)
BEGIN SELECT RAISE(ABORT,'legacy voucher cannot be assigned to automatic delivery'); END;
