-- Очередь изменения цен и счётчик повторов публикации при пересоздании.
ALTER TABLE recreate_operations ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;

CREATE TABLE price_changes (
    id              INTEGER PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    item_id         TEXT    NOT NULL,
    old_price       INTEGER NOT NULL CHECK (old_price > 0),
    new_price       INTEGER NOT NULL CHECK (new_price > 0),
    reason          TEXT    NOT NULL CHECK (reason IN ('manual', 'discount')),
    status          TEXT    NOT NULL CHECK (status IN ('queued', 'applying', 'applied', 'failed', 'cancelled')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT    NOT NULL,
    error           TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
-- Один активный запрос на товар: очередь не накапливает конфликтующие изменения.
CREATE UNIQUE INDEX idx_price_active ON price_changes(user_id, item_id) WHERE status IN ('queued', 'applying');
CREATE INDEX idx_price_due ON price_changes(user_id, status, next_attempt_at);
