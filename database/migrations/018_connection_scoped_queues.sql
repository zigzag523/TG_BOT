-- Очереди цен и автовыдачи должны выполняться тем же аккаунтом Playerok,
-- который создал операцию. Исторические записи закрепляем за последним активным подключением.

-- Незавершённые операции публикации также принадлежат конкретному магазину.
ALTER TABLE relist_operations ADD COLUMN connection_id INTEGER
    REFERENCES playerok_connections(id) ON DELETE SET NULL;
ALTER TABLE recreate_operations ADD COLUMN connection_id INTEGER
    REFERENCES playerok_connections(id) ON DELETE SET NULL;

UPDATE relist_operations
SET connection_id = (
    SELECT c.id FROM playerok_connections c
    WHERE c.user_id = relist_operations.user_id
    ORDER BY (c.connection_status <> 'disabled') DESC, c.id DESC
    LIMIT 1
);
UPDATE recreate_operations
SET connection_id = (
    SELECT c.id FROM playerok_connections c
    WHERE c.user_id = recreate_operations.user_id
    ORDER BY (c.connection_status <> 'disabled') DESC, c.id DESC
    LIMIT 1
);
CREATE INDEX idx_relist_user_connection_status ON relist_operations(user_id, connection_id, status);
CREATE INDEX idx_recreate_user_connection_status ON recreate_operations(user_id, connection_id, status);

ALTER TABLE price_changes ADD COLUMN connection_id INTEGER
    REFERENCES playerok_connections(id) ON DELETE SET NULL;

UPDATE price_changes
SET connection_id = (
    SELECT c.id FROM playerok_connections c
    WHERE c.user_id = price_changes.user_id
    ORDER BY (c.connection_status <> 'disabled') DESC, c.id DESC
    LIMIT 1
);

DROP INDEX IF EXISTS idx_price_active;
DROP INDEX IF EXISTS idx_price_due;
CREATE UNIQUE INDEX idx_price_active
    ON price_changes(user_id, COALESCE(connection_id, 0), item_id)
    WHERE status IN ('queued', 'applying');
CREATE INDEX idx_price_due_connection
    ON price_changes(user_id, connection_id, status, next_attempt_at);

-- Пересоздаём очередь автовыдачи, чтобы уникальность сделки учитывала аккаунт Playerok.
DROP INDEX IF EXISTS idx_customer_deliveries_retry;
ALTER TABLE customer_deliveries RENAME TO customer_deliveries_legacy;
CREATE TABLE customer_deliveries (
    id               INTEGER PRIMARY KEY,
    user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id    INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL,
    playerok_deal_id TEXT NOT NULL,
    item_id          TEXT NOT NULL,
    chat_id          TEXT NOT NULL,
    secret_ref       TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending','sending','sent','failed','unknown','abandoned')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TEXT,
    error            TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    sent_at          TEXT
);

INSERT INTO customer_deliveries(
    id, user_id, connection_id, playerok_deal_id, item_id, chat_id, secret_ref,
    status, attempts, next_attempt_at, error, created_at, updated_at, sent_at
)
SELECT d.id, d.user_id,
       (SELECT c.id FROM playerok_connections c WHERE c.user_id = d.user_id
        ORDER BY (c.connection_status <> 'disabled') DESC, c.id DESC LIMIT 1),
       d.playerok_deal_id, d.item_id, d.chat_id, d.secret_ref,
       d.status, d.attempts, d.next_attempt_at, d.error, d.created_at, d.updated_at, d.sent_at
FROM customer_deliveries_legacy d;

DROP TABLE customer_deliveries_legacy;
CREATE UNIQUE INDEX idx_customer_delivery_unique_connection
    ON customer_deliveries(user_id, COALESCE(connection_id, 0), playerok_deal_id);
CREATE INDEX idx_customer_deliveries_retry
    ON customer_deliveries(user_id, connection_id, status, next_attempt_at);
