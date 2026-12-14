-- Постоянная история инцидентов Seller Radar. Данные изолированы по пользователю и аккаунту.
CREATE TABLE seller_radar_incidents (
    id              INTEGER PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_key  INTEGER NOT NULL DEFAULT 0,
    incident_key    TEXT NOT NULL,
    severity        TEXT NOT NULL CHECK (severity IN ('critical','high','medium','info')),
    title           TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    item_count      INTEGER NOT NULL DEFAULT 1 CHECK (item_count >= 0),
    status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','resolved')),
    first_seen_at   TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL,
    resolved_at     TEXT,
    UNIQUE(user_id, connection_key, incident_key)
);
CREATE INDEX idx_seller_radar_active
    ON seller_radar_incidents(user_id, connection_key, status, last_seen_at);
