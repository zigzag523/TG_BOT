-- Stage 82: связи мониторинга конкурентов с собственными товарами и одноразовый склад автовыдачи.
-- Значения склада остаются в SecretStore; БД хранит только зашифрованные ссылки и статусы.

ALTER TABLE customer_delivery_items
    ADD COLUMN stock_mode TEXT NOT NULL DEFAULT 'static'
    CHECK (stock_mode IN ('static','pool'));

CREATE TABLE customer_delivery_stock_items (
    id               INTEGER PRIMARY KEY,
    user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id    INTEGER REFERENCES playerok_connections(id) ON DELETE CASCADE,
    template_item_id TEXT NOT NULL,
    secret_ref       TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'available'
        CHECK (status IN ('available','reserved','sent','unknown','abandoned')),
    deal_id          TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX idx_customer_delivery_stock_available
    ON customer_delivery_stock_items(user_id, connection_id, template_item_id, status, id);
CREATE INDEX idx_customer_delivery_stock_deal
    ON customer_delivery_stock_items(user_id, connection_id, deal_id);

CREATE TABLE competitor_price_rules (
    id              INTEGER PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id   INTEGER REFERENCES playerok_connections(id) ON DELETE CASCADE,
    watch_id        INTEGER NOT NULL UNIQUE REFERENCES competitor_price_watches(id) ON DELETE CASCADE,
    own_item_id     TEXT NOT NULL,
    strategy        TEXT NOT NULL DEFAULT 'undercut'
        CHECK (strategy IN ('undercut','match')),
    adjustment      INTEGER NOT NULL DEFAULT 1 CHECK (adjustment BETWEEN 0 AND 100000),
    min_price       INTEGER NOT NULL CHECK (min_price >= 1),
    target_profit   INTEGER CHECK (target_profit IS NULL OR target_profit >= 0),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX idx_competitor_rules_user_connection
    ON competitor_price_rules(user_id, connection_id);
