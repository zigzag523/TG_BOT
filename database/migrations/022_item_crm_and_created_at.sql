-- Дата фактического создания товара и пользовательская CRM-разметка карточек.
ALTER TABLE items_cache ADD COLUMN created_at TEXT;

CREATE TABLE item_organization (
    id            INTEGER PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER REFERENCES playerok_connections(id) ON DELETE CASCADE,
    item_id       TEXT NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    folder        TEXT NOT NULL DEFAULT '',
    tags_json     TEXT NOT NULL DEFAULT '[]',
    favorite      INTEGER NOT NULL DEFAULT 0 CHECK (favorite IN (0,1)),
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX uq_item_organization_connection_item
    ON item_organization(user_id, COALESCE(connection_id, 0), item_id);
CREATE INDEX idx_item_organization_folder
    ON item_organization(user_id, connection_id, folder, favorite);
