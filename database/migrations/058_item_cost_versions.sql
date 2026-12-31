-- No seed from current preferences. NULL cost closes the previous interval.
CREATE TABLE item_cost_versions (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    connection_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    cost_price_rub REAL CHECK (cost_price_rub >= 0 AND cost_price_rub < 1e12),
    FOREIGN KEY (user_id, connection_id)
        REFERENCES playerok_connections(user_id, id) ON DELETE CASCADE
);
CREATE INDEX idx_cost_version_at ON item_cost_versions
    (user_id, connection_id, account_id, item_id, effective_at DESC, id DESC);

ALTER TABLE profit_records ADD COLUMN cost_version_id INTEGER
    REFERENCES item_cost_versions(id) ON DELETE SET NULL;
ALTER TABLE profit_records ADD COLUMN cost_event_at TEXT;
