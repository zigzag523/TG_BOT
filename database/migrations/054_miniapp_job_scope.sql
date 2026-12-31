-- Existing rows have no proven request fingerprint or authorization scope.
-- Retain them for reconciliation and block ambiguous retries; never infer scope.
ALTER TABLE miniapp_jobs ADD COLUMN request_hash TEXT;
ALTER TABLE miniapp_jobs ADD COLUMN required_features TEXT;
DROP INDEX IF EXISTS idx_miniapp_jobs_idempotency;
CREATE UNIQUE INDEX idx_miniapp_jobs_idempotency
    ON miniapp_jobs(telegram_id, action, COALESCE(connection_id, 0), idempotency_key)
    WHERE idempotency_key <> '';
