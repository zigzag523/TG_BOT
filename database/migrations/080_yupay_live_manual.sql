-- Normal manual checkout. Only the server may record an owner-reviewed intent.
-- No provider keys, recipient fields, or voucher plaintext in SQLite.
CREATE TABLE yupay_live_manual_reviews (
    order_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    owner_telegram_id INTEGER NOT NULL,
    merchant_id TEXT NOT NULL,
    operator_key_ref TEXT NOT NULL,
    fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
    reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE yupay_live_manual_orders (
    order_id TEXT PRIMARY KEY REFERENCES yupay_live_manual_reviews(order_id),
    user_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
    merchant_id TEXT NOT NULL,
    remote_ref TEXT,
    pin_json TEXT,
    state TEXT NOT NULL DEFAULT 'unknown' CHECK(state IN ('unknown','pending','delivered','refunded','declined')),
    artifact_ref TEXT,
    artifact_digest TEXT,
    UNIQUE(merchant_id,remote_ref),
    CHECK((artifact_ref IS NULL) = (artifact_digest IS NULL)),
    CHECK(artifact_ref IS NULL OR state='delivered')
);
CREATE TRIGGER yupay_live_manual_identity BEFORE UPDATE OF order_id,user_id,fingerprint,merchant_id ON yupay_live_manual_orders
BEGIN SELECT RAISE(ABORT,'immutable checkout'); END;
CREATE TRIGGER yupay_live_manual_final BEFORE UPDATE ON yupay_live_manual_orders
WHEN OLD.state IN ('delivered','refunded','declined')
BEGIN SELECT RAISE(ABORT,'immutable final'); END;

CREATE TRIGGER yupay_live_review_fixed BEFORE UPDATE ON yupay_live_manual_reviews
BEGIN SELECT RAISE(ABORT,'immutable review'); END;
CREATE TRIGGER yupay_live_review_keep BEFORE DELETE ON yupay_live_manual_reviews
BEGIN SELECT RAISE(ABORT,'immutable review'); END;
CREATE TRIGGER yupay_live_order_keep BEFORE DELETE ON yupay_live_manual_orders
BEGIN SELECT RAISE(ABORT,'immutable checkout'); END;
