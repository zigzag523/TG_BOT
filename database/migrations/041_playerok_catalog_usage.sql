-- Персональная популярность каталога: только выборы владельца конкретного подключения.
CREATE TABLE playerok_catalog_usage (
    user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id    INTEGER NOT NULL,
    catalog_key      TEXT NOT NULL,
    game_id          TEXT NOT NULL,
    game_name        TEXT NOT NULL,
    category_id      TEXT NOT NULL,
    category_name    TEXT NOT NULL,
    obtaining_type_id TEXT NOT NULL,
    obtaining_name   TEXT NOT NULL,
    options_json     TEXT NOT NULL DEFAULT '[]',
    selected_count   INTEGER NOT NULL DEFAULT 1 CHECK (selected_count >= 1),
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (user_id, connection_id, catalog_key),
    FOREIGN KEY (user_id, connection_id) REFERENCES playerok_connections(user_id, id) ON DELETE CASCADE
);
CREATE INDEX idx_playerok_catalog_usage_popular
    ON playerok_catalog_usage(user_id, connection_id, selected_count DESC, updated_at DESC);
