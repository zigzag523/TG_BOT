-- Exact server-owned checkout intent. Payload/recipient reside only in SecretStore.
CREATE TABLE yupay_live_manual_intents (
    order_id TEXT PRIMARY KEY NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL CHECK(length(request_digest)=64),
    connection_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    seller_key_ref TEXT NOT NULL,
    owner_telegram_id INTEGER NOT NULL,
    merchant_id TEXT NOT NULL,
    operator_key_ref TEXT NOT NULL,
    payload_ref TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
    expires_at INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id,request_key)
);
CREATE TRIGGER yupay_live_intent_fixed BEFORE UPDATE ON yupay_live_manual_intents
BEGIN SELECT RAISE(ABORT,'immutable checkout intent'); END;
CREATE TRIGGER yupay_live_intent_keep BEFORE DELETE ON yupay_live_manual_intents
BEGIN SELECT RAISE(ABORT,'immutable checkout intent'); END;
CREATE TRIGGER yupay_live_intent_no_replace BEFORE INSERT ON yupay_live_manual_intents
WHEN EXISTS (SELECT 1 FROM yupay_live_manual_intents WHERE order_id=NEW.order_id OR payload_ref=NEW.payload_ref
             OR (user_id=NEW.user_id AND request_key=NEW.request_key))
BEGIN SELECT RAISE(ABORT,'duplicate checkout intent'); END;

-- Normal manual checkout. Only the server may record an owner-reviewed intent.
-- No provider keys, recipient fields, or voucher plaintext in SQLite.
CREATE TABLE yupay_live_manual_reviews (
    order_id TEXT PRIMARY KEY REFERENCES yupay_live_manual_intents(order_id),
    user_id INTEGER NOT NULL,
    owner_telegram_id INTEGER NOT NULL,
    merchant_id TEXT NOT NULL,
    operator_key_ref TEXT NOT NULL,
    fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
    provider_authority_ref TEXT NOT NULL CHECK(length(provider_authority_ref)>0),
    distribution_authority_ref TEXT NOT NULL CHECK(length(distribution_authority_ref)>0),
    reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE yupay_live_manual_orders (
    order_id TEXT PRIMARY KEY REFERENCES yupay_live_manual_reviews(order_id),
    user_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
    merchant_id TEXT NOT NULL,
    claimed_at INTEGER NOT NULL,
    remote_ref TEXT,
    pin_json TEXT,
    state TEXT NOT NULL DEFAULT 'unknown' CHECK(state IN ('unknown','pending','delivered','refunded','declined')),
    artifact_ref TEXT,
    artifact_digest TEXT,
    actual_minor INTEGER CHECK(actual_minor IS NULL OR (typeof(actual_minor)='integer' AND actual_minor>0 AND actual_minor<=9007199254740991)),
    UNIQUE(merchant_id,remote_ref),
    CHECK((artifact_ref IS NULL) = (artifact_digest IS NULL)),
    CHECK(artifact_ref IS NULL OR state='delivered'),
    CHECK((actual_minor IS NOT NULL)=(state='delivered'))
);
CREATE TRIGGER yupay_live_manual_identity BEFORE UPDATE OF order_id,user_id,fingerprint,merchant_id,claimed_at ON yupay_live_manual_orders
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


-- Owner attested landed funding cost. Not a balance credit, not a provider mutation.
CREATE TABLE yupay_operator_funding_policies (
    policy_id TEXT PRIMARY KEY NOT NULL,
    owner_user_id INTEGER NOT NULL REFERENCES users(id),
    owner_telegram_id INTEGER NOT NULL,
    merchant_id TEXT NOT NULL,
    operator_key_ref TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    funded_usd TEXT NOT NULL,
    opening_balance_usd TEXT NOT NULL,
    order_checkpoint INTEGER NOT NULL CHECK(order_checkpoint>=0),
    paid_rub_minor INTEGER NOT NULL CHECK(typeof(paid_rub_minor)='integer' AND paid_rub_minor>0 AND paid_rub_minor<=9007199254740991),
    fx_rub_per_usd TEXT NOT NULL,
    supplier_minor INTEGER NOT NULL CHECK(supplier_minor>=0),
    supplier_bps INTEGER NOT NULL CHECK(supplier_bps BETWEEN 0 AND 10000),
    markup_minor INTEGER NOT NULL CHECK(markup_minor>=0),
    markup_bps INTEGER NOT NULL CHECK(markup_bps BETWEEN 0 AND 10000),
    observed_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL CHECK(expires_at>observed_at),
    fingerprint TEXT NOT NULL UNIQUE CHECK(length(fingerprint)=64)
);
CREATE INDEX yupay_funding_owner_time ON yupay_operator_funding_policies(owner_user_id,observed_at);
CREATE TRIGGER yupay_funding_fixed BEFORE UPDATE ON yupay_operator_funding_policies
BEGIN SELECT RAISE(ABORT,'immutable funding policy'); END;
CREATE TRIGGER yupay_funding_keep BEFORE DELETE ON yupay_operator_funding_policies
BEGIN SELECT RAISE(ABORT,'immutable funding policy'); END;
CREATE TRIGGER yupay_funding_no_replace BEFORE INSERT ON yupay_operator_funding_policies
WHEN EXISTS (SELECT 1 FROM yupay_operator_funding_policies WHERE policy_id=NEW.policy_id OR fingerprint=NEW.fingerprint)
BEGIN SELECT RAISE(ABORT,'duplicate funding policy'); END;
