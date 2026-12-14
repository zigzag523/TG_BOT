-- Пересоздание карточек: резервная копия старой карточки и состояние операции.
-- Одна строка на (пользователь, старый товар); история — в operation_logs.
CREATE TABLE recreate_operations (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    old_item_id TEXT    NOT NULL,
    new_item_id TEXT,
    status      TEXT    NOT NULL CHECK (status IN ('started','created','published','approved','done','failed','unknown')),
    backup_json TEXT    NOT NULL,
    error       TEXT    NOT NULL DEFAULT '',
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    UNIQUE (user_id, old_item_id)
);
CREATE INDEX idx_recreate_user_status ON recreate_operations(user_id, status);
