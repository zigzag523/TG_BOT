-- Consent and identity only. Attempts and accounting stay in the 070 tables.
CREATE TABLE mock_manual_consent (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    connection_id INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    product TEXT NOT NULL,
    ceiling INTEGER NOT NULL CHECK(ceiling > 0),
    policy TEXT NOT NULL CHECK(policy IN ('STOP','NEXT')),
    version TEXT NOT NULL,
    consent_at INTEGER NOT NULL,
    PRIMARY KEY(user_id, account_id, request_id),
    UNIQUE(user_id, account_id, version)
);
CREATE TRIGGER mock_manual_immutable BEFORE UPDATE ON mock_manual_consent
BEGIN SELECT RAISE(ABORT,'immutable_consent'); END;
CREATE TRIGGER mock_manual_no_delete BEFORE DELETE ON mock_manual_consent
WHEN EXISTS (SELECT 1 FROM users WHERE id=OLD.user_id)
BEGIN SELECT RAISE(ABORT,'immutable_consent'); END;
