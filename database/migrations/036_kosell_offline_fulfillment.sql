CREATE TABLE IF NOT EXISTS kosell_offline_listing_mappings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER NOT NULL REFERENCES playerok_connections(id) ON DELETE CASCADE,
    playerok_item_id TEXT NOT NULL,
    kosell_product_id INTEGER NOT NULL CHECK(kosell_product_id > 0),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, connection_id, playerok_item_id)
);
CREATE INDEX IF NOT EXISTS idx_kosell_offline_mappings_user_conn
    ON kosell_offline_listing_mappings(user_id, connection_id, enabled);

CREATE TABLE IF NOT EXISTS kosell_offline_fulfillments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER NOT NULL REFERENCES playerok_connections(id) ON DELETE CASCADE,
    playerok_deal_id TEXT NOT NULL,
    playerok_item_id TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    buyer_ref TEXT NOT NULL,
    kosell_product_id INTEGER NOT NULL CHECK(kosell_product_id > 0),
    operation_key TEXT NOT NULL,
    issue_id INTEGER,
    status TEXT NOT NULL CHECK(status IN ('started','issued','waiting','sending','sent','failed','unknown')),
    error_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, connection_id, playerok_deal_id),
    UNIQUE(user_id, operation_key)
);
CREATE INDEX IF NOT EXISTS idx_kosell_offline_fulfillments_pending
    ON kosell_offline_fulfillments(user_id, connection_id, status, updated_at);
