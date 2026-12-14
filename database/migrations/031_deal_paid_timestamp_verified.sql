-- Distinguish Playerok-sourced payment timestamps from local ingestion fallbacks.
ALTER TABLE deals ADD COLUMN paid_at_verified INTEGER NOT NULL DEFAULT 0
    CHECK (paid_at_verified IN (0, 1));
CREATE INDEX idx_deals_sla_scope
    ON deals(user_id, connection_id, category, status, paid_at_verified, paid_at);
