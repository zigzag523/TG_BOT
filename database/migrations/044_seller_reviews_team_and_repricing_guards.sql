-- Stage 115: persistent seller review sync, team access and safer auto-repricing limits.
CREATE TABLE seller_reviews (
    user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id    INTEGER NOT NULL REFERENCES playerok_connections(id) ON DELETE CASCADE,
    review_id        TEXT NOT NULL,
    deal_id          TEXT,
    item_name        TEXT,
    rating           REAL CHECK (rating IS NULL OR rating BETWEEN 1 AND 5),
    review_text      TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT '',
    buyer_username   TEXT,
    created_at       TEXT,
    updated_at       TEXT,
    synced_at        TEXT NOT NULL,
    PRIMARY KEY (user_id, connection_id, review_id),
    FOREIGN KEY (user_id, connection_id) REFERENCES playerok_connections(user_id, id) ON DELETE CASCADE
);
CREATE INDEX idx_seller_reviews_newest
    ON seller_reviews(user_id, connection_id, created_at DESC);

CREATE TABLE team_members (
    id                  INTEGER PRIMARY KEY,
    owner_user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    member_telegram_id  INTEGER NOT NULL UNIQUE CHECK (member_telegram_id > 0),
    role                TEXT NOT NULL CHECK (role IN ('operator','analyst')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE(owner_user_id, member_telegram_id)
);
CREATE INDEX idx_team_members_owner ON team_members(owner_user_id, created_at);

ALTER TABLE competitor_price_rules
    ADD COLUMN max_daily_drop_percent INTEGER NOT NULL DEFAULT 10
    CHECK (max_daily_drop_percent BETWEEN 1 AND 25);
ALTER TABLE competitor_price_rules
    ADD COLUMN cooldown_minutes INTEGER NOT NULL DEFAULT 60
    CHECK (cooldown_minutes BETWEEN 15 AND 1440);
