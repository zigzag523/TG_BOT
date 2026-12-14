-- Перевыставление EXPIRED (publish той же карточки). Одна строка на товар пользователя; история — в operation_logs.
CREATE TABLE relist_operations (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    item_id    TEXT    NOT NULL,
    status     TEXT    NOT NULL CHECK (status IN ('started', 'verified', 'failed', 'unknown')),
    error      TEXT    NOT NULL DEFAULT '',
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    UNIQUE (user_id, item_id)
);
CREATE INDEX idx_relist_user_status ON relist_operations(user_id, status);
