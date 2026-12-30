CREATE TABLE buyer_paid_replies (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER NOT NULL REFERENCES playerok_connections(id) ON DELETE CASCADE,
    seller_id TEXT NOT NULL,
    buyer_id TEXT NOT NULL,
    text TEXT NOT NULL CHECK (length(text) <= 1500),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, connection_id, seller_id, buyer_id),
    CHECK (enabled = 0 OR length(text) > 0)
);
