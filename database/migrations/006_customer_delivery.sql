-- Секреты цифровой выдачи лежат только в SecretStore; в БД хранится ссылка.
CREATE TABLE customer_delivery_items (
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    item_id     TEXT    NOT NULL,
    secret_ref  TEXT    NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    PRIMARY KEY (user_id, item_id)
);

CREATE TABLE customer_deliveries (
    id              INTEGER PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    playerok_deal_id TEXT   NOT NULL,
    item_id         TEXT    NOT NULL,
    chat_id         TEXT    NOT NULL,
    secret_ref      TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','sending','sent','failed','unknown','abandoned')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    error           TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    sent_at         TEXT,
    UNIQUE (user_id, playerok_deal_id)
);
CREATE INDEX idx_customer_deliveries_retry ON customer_deliveries(status, next_attempt_at);
