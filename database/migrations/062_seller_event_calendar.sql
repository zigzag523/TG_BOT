-- Bounded seller-declared calendar slots. Cleared slots retain only revision.
-- Source and account mapping are local metadata, never proof of demand.
CREATE TABLE seller_event_calendar (
    user_id INTEGER NOT NULL,
    connection_id INTEGER NOT NULL,
    account_id TEXT NOT NULL CHECK (length(trim(account_id)) > 0),
    slot INTEGER NOT NULL CHECK (slot BETWEEN 1 AND 30),
    revision INTEGER NOT NULL CHECK (revision > 0),
    title TEXT CHECK (title IS NULL OR length(title) BETWEEN 1 AND 80),
    category TEXT CHECK (category IS NULL OR length(category) BETWEEN 1 AND 80),
    event_date TEXT CHECK (event_date IS NULL OR length(event_date) = 10),
    source_url TEXT CHECK (source_url IS NULL OR length(source_url) BETWEEN 9 AND 200),
    actor_telegram_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((title IS NULL) = (category IS NULL)),
    CHECK ((title IS NULL) = (event_date IS NULL)),
    CHECK ((title IS NULL) = (source_url IS NULL)),
    PRIMARY KEY (user_id, connection_id, account_id, slot),
    FOREIGN KEY (user_id, connection_id)
        REFERENCES playerok_connections(user_id,id) ON DELETE CASCADE
);
