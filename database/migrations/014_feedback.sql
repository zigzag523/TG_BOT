CREATE TABLE feedback_messages (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL CHECK (kind IN ('complaint', 'suggestion', 'other')),
    message    TEXT NOT NULL CHECK (length(message) BETWEEN 1 AND 2000),
    status     TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'read')),
    created_at TEXT NOT NULL
);
CREATE INDEX idx_feedback_status_created ON feedback_messages(status, created_at);
