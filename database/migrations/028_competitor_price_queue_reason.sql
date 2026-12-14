-- Разрешаем отдельную причину в очереди цен для подтверждённых рекомендаций конкурентов.
-- Все существующие строки и connection_id сохраняются без изменения состояния.

DROP INDEX IF EXISTS idx_price_active;
DROP INDEX IF EXISTS idx_price_due_connection;
DROP INDEX IF EXISTS idx_price_due;

ALTER TABLE price_changes RENAME TO price_changes_legacy;

CREATE TABLE price_changes (
    id              INTEGER PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    item_id         TEXT NOT NULL,
    old_price       INTEGER NOT NULL CHECK (old_price > 0),
    new_price       INTEGER NOT NULL CHECK (new_price > 0),
    reason          TEXT NOT NULL CHECK (reason IN ('manual','discount','competitor_recommendation')),
    status          TEXT NOT NULL CHECK (status IN ('queued','applying','applied','failed','cancelled')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    error           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    connection_id   INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL
);

INSERT INTO price_changes(
    id,user_id,item_id,old_price,new_price,reason,status,attempts,next_attempt_at,error,
    created_at,updated_at,connection_id
)
SELECT id,user_id,item_id,old_price,new_price,reason,status,attempts,next_attempt_at,error,
       created_at,updated_at,connection_id
FROM price_changes_legacy;

DROP TABLE price_changes_legacy;

CREATE UNIQUE INDEX idx_price_active
    ON price_changes(user_id, COALESCE(connection_id, 0), item_id)
    WHERE status IN ('queued','applying');
CREATE INDEX idx_price_due_connection
    ON price_changes(user_id,connection_id,status,next_attempt_at);
