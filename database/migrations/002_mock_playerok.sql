-- Изолированные демонстрационные данные. Они никогда не смешиваются с реальными сделками.
CREATE TABLE mock_playerok_items (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    mock_item_id TEXT NOT NULL,
    title TEXT NOT NULL,
    price REAL NOT NULL CHECK (price >= 0),
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(user_id, mock_item_id)
);
CREATE INDEX idx_mock_items_user ON mock_playerok_items(user_id, status);

CREATE TABLE mock_playerok_deals (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    mock_deal_id TEXT NOT NULL,
    item_name TEXT NOT NULL,
    status TEXT NOT NULL,
    price REAL NOT NULL CHECK (price >= 0),
    created_at TEXT NOT NULL,
    UNIQUE(user_id, mock_deal_id)
);
CREATE INDEX idx_mock_deals_user ON mock_playerok_deals(user_id, status);

CREATE TABLE mock_playerok_messages (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    mock_message_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    text TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0 CHECK (is_read IN (0,1)),
    created_at TEXT NOT NULL,
    UNIQUE(user_id, mock_message_id)
);
CREATE INDEX idx_mock_messages_user ON mock_playerok_messages(user_id, is_read);
