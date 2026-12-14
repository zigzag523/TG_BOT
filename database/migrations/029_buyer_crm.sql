-- Buyer CRM: привязка сделок к покупателю и заметки/сегменты в рамках UserScope аккаунта.
ALTER TABLE deals ADD COLUMN buyer_id TEXT;
CREATE INDEX idx_deals_buyer_scope
    ON deals(user_id, connection_id, buyer_id, category);

CREATE TABLE buyer_profiles (
    id            INTEGER PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER REFERENCES playerok_connections(id) ON DELETE CASCADE,
    buyer_id      TEXT NOT NULL,
    segment       TEXT NOT NULL DEFAULT 'regular'
                  CHECK (segment IN ('regular','vip','watch','blocked')),
    tags_json     TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(tags_json)),
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX uq_buyer_profile_scope
    ON buyer_profiles(user_id, COALESCE(connection_id, 0), buyer_id);
CREATE INDEX idx_buyer_profile_segment
    ON buyer_profiles(user_id, connection_id, segment, updated_at);
