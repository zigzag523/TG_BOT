-- Manual advisory key expiry, separate from credential storage. Opaque
-- generation binding prevents stale edits after a key replacement.
CREATE TABLE key_lifecycle_metadata (
    user_id INTEGER NOT NULL,
    connection_id INTEGER NOT NULL,
    generation TEXT NOT NULL CHECK(length(generation)=64),
    revision INTEGER NOT NULL CHECK(revision > 0),
    mode TEXT NOT NULL CHECK(mode IN ('unknown','date','no_expiry')),
    expiry_date TEXT,
    recorded_at TEXT NOT NULL,
    CHECK ((mode='date' AND expiry_date IS NOT NULL AND length(expiry_date)=10)
        OR (mode<>'date' AND expiry_date IS NULL)),
    PRIMARY KEY (user_id, connection_id),
    FOREIGN KEY (user_id, connection_id)
        REFERENCES playerok_connections(user_id,id) ON DELETE CASCADE
);
