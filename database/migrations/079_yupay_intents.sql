-- Internal, offline only. No recipient data, credentials or raw provider responses.
CREATE TABLE yupay_intent_reviews (
    order_id TEXT PRIMARY KEY NOT NULL,
    owner_telegram_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
    reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) WITHOUT ROWID;

-- Written in the same transaction as a validated transition in journal 077.
CREATE TABLE yupay_order_receipts (
    order_id TEXT NOT NULL REFERENCES yupay_intent_reviews(order_id),
    stage TEXT NOT NULL CHECK(stage IN ('pin','delivered','declined','refunded')),
    binding TEXT NOT NULL CHECK(length(binding)=64),
    remote_ref TEXT,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(order_id,stage)
) WITHOUT ROWID;
-- One operator account may serve multiple sellers. Never reuse a provider debit.
CREATE UNIQUE INDEX yupay_unique_pin ON yupay_order_receipts(remote_ref) WHERE stage='pin';

CREATE TRIGGER yupay_receipt_fixed BEFORE UPDATE ON yupay_order_receipts
BEGIN SELECT RAISE(ABORT,'immutable receipt'); END;
CREATE TRIGGER yupay_receipt_keep BEFORE DELETE ON yupay_order_receipts
BEGIN SELECT RAISE(ABORT,'immutable receipt'); END;
CREATE TRIGGER yupay_receipt_no_replace BEFORE INSERT ON yupay_order_receipts
WHEN EXISTS (SELECT 1 FROM yupay_order_receipts WHERE (order_id=NEW.order_id AND stage=NEW.stage)
    OR (NEW.stage='pin' AND stage='pin' AND remote_ref=NEW.remote_ref))
BEGIN SELECT RAISE(ABORT,'duplicate receipt'); END;
CREATE TRIGGER yupay_review_fixed BEFORE UPDATE ON yupay_intent_reviews
BEGIN SELECT RAISE(ABORT,'immutable review'); END;
CREATE TRIGGER yupay_review_keep BEFORE DELETE ON yupay_intent_reviews
BEGIN SELECT RAISE(ABORT,'immutable review'); END;
CREATE TRIGGER yupay_review_no_replace BEFORE INSERT ON yupay_intent_reviews
WHEN EXISTS (SELECT 1 FROM yupay_intent_reviews WHERE order_id=NEW.order_id)
BEGIN SELECT RAISE(ABORT,'duplicate review'); END;
