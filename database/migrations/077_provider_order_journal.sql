-- Retain claims across restarts and connection removal. Never store payloads.
CREATE TABLE provider_order_journal (
    tenant_id TEXT NOT NULL,
    seller_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    order_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
    price_cap TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'unknown'
        CHECK(state IN ('unknown','accepted','pending','delivered','refunded','declined')),
    remote_ref TEXT,
    evidence TEXT CHECK(length(evidence)=64),
    artifact_digest TEXT CHECK(length(artifact_digest)=64),
    claimed_at TEXT,
    revision INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(tenant_id,seller_id,connection_id,provider,order_id),
    UNIQUE(tenant_id,seller_id,connection_id,provider,remote_ref),
    CHECK(artifact_digest IS NULL OR state='delivered'),
    CHECK(claimed_at IS NULL OR artifact_digest IS NOT NULL)
);

CREATE TRIGGER provider_order_identity
BEFORE UPDATE OF tenant_id,seller_id,connection_id,provider,order_id,fingerprint,price_cap
ON provider_order_journal
BEGIN
    SELECT RAISE(ABORT, 'immutable_order');
END;
