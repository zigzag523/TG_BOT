-- Каталог Playerok: кешируем только публичную схему категорий/игр, без данных продавца.
CREATE TABLE playerok_catalog_cache (
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER NOT NULL REFERENCES playerok_connections(id) ON DELETE CASCADE,
    cache_key     TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    cached_at     TEXT NOT NULL,
    PRIMARY KEY (user_id, connection_id, cache_key)
);
CREATE INDEX idx_catalog_cache_age
    ON playerok_catalog_cache(user_id, connection_id, cached_at);
