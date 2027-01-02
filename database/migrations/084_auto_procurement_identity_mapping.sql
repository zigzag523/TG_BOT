-- Owner-attested exact identity mapping; not activation or a purchase.
-- Immutable proof versions and separate revocation, no credentials or codes.
CREATE TABLE auto_procurement_identity_mappings (
    mapping_id TEXT PRIMARY KEY NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    telegram_id INTEGER NOT NULL,
    connection_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    owner_user_id INTEGER NOT NULL REFERENCES users(id),
    owner_telegram_id INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    payload_digest TEXT NOT NULL UNIQUE CHECK(length(payload_digest)=64),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL CHECK(expires_at>created_at)
);
CREATE INDEX auto_identity_mapping_scope ON auto_procurement_identity_mappings(user_id,account_id,item_id);
CREATE TABLE auto_procurement_identity_revocations (
    mapping_id TEXT PRIMARY KEY REFERENCES auto_procurement_identity_mappings(mapping_id),
    actor_telegram_id INTEGER NOT NULL,
    revoked_at INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TRIGGER auto_identity_mapping_fixed BEFORE UPDATE ON auto_procurement_identity_mappings
BEGIN SELECT RAISE(ABORT,'immutable identity mapping'); END;
CREATE TRIGGER auto_identity_mapping_keep BEFORE DELETE ON auto_procurement_identity_mappings
BEGIN SELECT RAISE(ABORT,'immutable identity mapping'); END;
CREATE TRIGGER auto_identity_mapping_no_replace BEFORE INSERT ON auto_procurement_identity_mappings
WHEN EXISTS(SELECT 1 FROM auto_procurement_identity_mappings WHERE mapping_id=NEW.mapping_id OR payload_digest=NEW.payload_digest)
BEGIN SELECT RAISE(ABORT,'duplicate identity mapping'); END;
CREATE TRIGGER auto_identity_revoke_fixed BEFORE UPDATE ON auto_procurement_identity_revocations
BEGIN SELECT RAISE(ABORT,'immutable identity revocation'); END;
CREATE TRIGGER auto_identity_revoke_keep BEFORE DELETE ON auto_procurement_identity_revocations
BEGIN SELECT RAISE(ABORT,'immutable identity revocation'); END;
CREATE TRIGGER auto_identity_revoke_no_replace BEFORE INSERT ON auto_procurement_identity_revocations
WHEN EXISTS(SELECT 1 FROM auto_procurement_identity_revocations WHERE mapping_id=NEW.mapping_id)
BEGIN SELECT RAISE(ABORT,'identity already revoked'); END;
