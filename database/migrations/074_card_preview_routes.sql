-- Explicit owner preferences for estimates only. No execution state.
CREATE TABLE card_preview_routes (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER NOT NULL REFERENCES playerok_connections(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    game TEXT NOT NULL,
    version TEXT NOT NULL,
    refs_json TEXT NOT NULL,
    PRIMARY KEY(user_id, connection_id, item_id, game)
);
