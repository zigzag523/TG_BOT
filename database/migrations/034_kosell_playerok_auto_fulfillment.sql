CREATE TABLE IF NOT EXISTS kosell_listing_mappings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER NOT NULL REFERENCES playerok_connections(id) ON DELETE CASCADE,
    playerok_item_id TEXT NOT NULL,
    kosell_product_id INTEGER NOT NULL CHECK(kosell_product_id > 0),
    duration_hours INTEGER NOT NULL CHECK(duration_hours BETWEEN 1 AND 720),
    currency TEXT NOT NULL CHECK(currency IN ('RUB','USD')),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, connection_id, playerok_item_id)
);
CREATE INDEX IF NOT EXISTS idx_kosell_mappings_user_conn ON kosell_listing_mappings(user_id, connection_id, enabled);

CREATE TABLE IF NOT EXISTS kosell_fulfillments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER NOT NULL REFERENCES playerok_connections(id) ON DELETE CASCADE,
    playerok_deal_id TEXT NOT NULL,
    playerok_item_id TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    buyer_id TEXT,
    kosell_product_id INTEGER NOT NULL,
    duration_hours INTEGER NOT NULL,
    currency TEXT NOT NULL CHECK(currency IN ('RUB','USD')),
    operation_key TEXT NOT NULL,
    rental_uid TEXT,
    status TEXT NOT NULL CHECK(status IN ('started','rented','waiting','sending','sent','failed','unknown')),
    error_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, connection_id, playerok_deal_id),
    UNIQUE(user_id, operation_key)
);
CREATE INDEX IF NOT EXISTS idx_kosell_fulfillments_pending ON kosell_fulfillments(user_id, connection_id, status, updated_at);
