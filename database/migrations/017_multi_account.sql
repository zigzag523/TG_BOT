-- Несколько аккаунтов Playerok на пользователя: сделки и кэш товаров привязываются к подключению.
ALTER TABLE deals       ADD COLUMN connection_id INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL;
ALTER TABLE items_cache ADD COLUMN connection_id INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL;

-- Старые данные закрепляются за текущим аккаунтом пользователя (активный, иначе последний по id).
UPDATE deals SET connection_id = (
    SELECT c.id FROM playerok_connections c WHERE c.user_id = deals.user_id
    ORDER BY (c.connection_status <> 'disabled') DESC, c.id DESC LIMIT 1);
UPDATE items_cache SET connection_id = (
    SELECT c.id FROM playerok_connections c WHERE c.user_id = items_cache.user_id
    ORDER BY (c.connection_status <> 'disabled') DESC, c.id DESC LIMIT 1);

CREATE INDEX idx_deals_user_conn_category ON deals(user_id, connection_id, category);
CREATE INDEX idx_deals_user_conn_success  ON deals(user_id, connection_id, success_at);
CREATE INDEX idx_items_cache_user_conn    ON items_cache(user_id, connection_id, status);
