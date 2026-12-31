-- Five personal, local filter slots per exact seller connection. A deleted slot
-- retains only its revision so delayed edits cannot revive an obsolete filter.
CREATE TABLE catalog_saved_views (
    user_id INTEGER NOT NULL,
    connection_id INTEGER NOT NULL,
    actor_telegram_id INTEGER NOT NULL,
    slot INTEGER NOT NULL CHECK (slot BETWEEN 1 AND 5),
    revision INTEGER NOT NULL CHECK (revision > 0),
    status TEXT CHECK (status IN ('ALL','APPROVED','DRAFT','EXPIRED','SOLD',
                                 'PENDING_APPROVAL','PENDING_MODERATION','DECLINED','BLOCKED')),
    favorites_only INTEGER CHECK (favorites_only IN (0,1)),
    CHECK ((status IS NULL) = (favorites_only IS NULL)),
    PRIMARY KEY (user_id, connection_id, actor_telegram_id, slot),
    FOREIGN KEY (user_id, connection_id)
        REFERENCES playerok_connections(user_id, id) ON DELETE CASCADE
);
