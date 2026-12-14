-- Идемпотентность импорта Excel: hash строки резервируется через processed_events,
-- а таблица ниже хранит безопасный технический результат (ID карточки не является секретом).
CREATE TABLE excel_import_rows (
    id              INTEGER PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id   INTEGER NOT NULL,
    row_hash        TEXT NOT NULL,
    row_number      INTEGER NOT NULL,
    item_name       TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL CHECK (status IN ('processing','created_unverified','created_verified','not_sent','unknown')),
    new_item_id     TEXT,
    error           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (user_id, connection_id, row_hash)
);
CREATE INDEX idx_excel_import_rows_user_date ON excel_import_rows(user_id, updated_at);
