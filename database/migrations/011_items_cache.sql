-- Снимок товаров пользователя: статистика, пересоздание и EXPIRED работают без обхода Playerok.
CREATE TABLE items_cache (
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    item_id       TEXT    NOT NULL,
    name          TEXT    NOT NULL,
    price         REAL,
    status        TEXT    NOT NULL,
    approval_date TEXT,
    synced_at     TEXT    NOT NULL,
    PRIMARY KEY (user_id, item_id)
);
CREATE INDEX idx_items_cache_age ON items_cache(user_id, status, approval_date);
