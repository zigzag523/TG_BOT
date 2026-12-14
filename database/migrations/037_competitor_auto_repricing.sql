-- Optional automatic competitor repricing; disabled for all existing and new rules by default.
ALTER TABLE competitor_price_rules
    ADD COLUMN auto_apply INTEGER NOT NULL DEFAULT 0
    CHECK (auto_apply IN (0,1));

ALTER TABLE competitor_price_rules
    ADD COLUMN max_drop_percent INTEGER NOT NULL DEFAULT 10
    CHECK (max_drop_percent BETWEEN 1 AND 25);

-- Keep the auto-repricing baseline independent from notification delivery retries.
ALTER TABLE competitor_price_watches ADD COLUMN last_auto_price REAL;

-- Add a distinct audit reason to the existing guarded price queue without losing pending work.
DROP INDEX IF EXISTS idx_price_active;
DROP INDEX IF EXISTS idx_price_due_connection;
DROP INDEX IF EXISTS idx_price_due;

ALTER TABLE price_changes RENAME TO price_changes_legacy_auto;

CREATE TABLE price_changes (
    id              INTEGER PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    item_id         TEXT NOT NULL,
    old_price       INTEGER NOT NULL CHECK (old_price > 0),
    new_price       INTEGER NOT NULL CHECK (new_price > 0),
    reason          TEXT NOT NULL CHECK (reason IN ('manual','discount','competitor_recommendation','competitor_auto_reprice')),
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
FROM price_changes_legacy_auto;

DROP TABLE price_changes_legacy_auto;

CREATE UNIQUE INDEX idx_price_active
    ON price_changes(user_id, COALESCE(connection_id, 0), item_id)
    WHERE status IN ('queued','applying');
CREATE INDEX idx_price_due_connection
    ON price_changes(user_id,connection_id,status,next_attempt_at);
