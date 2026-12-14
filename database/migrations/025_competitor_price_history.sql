-- История фактических изменений публичной цены отслеживаемых карточек.
CREATE TABLE competitor_price_history (
    id            INTEGER PRIMARY KEY,
    watch_id      INTEGER NOT NULL REFERENCES competitor_price_watches(id) ON DELETE CASCADE,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER,
    price         REAL NOT NULL CHECK (price > 0),
    recorded_at   TEXT NOT NULL
);
CREATE INDEX idx_competitor_history_scope
    ON competitor_price_history(user_id, connection_id, watch_id, recorded_at);
