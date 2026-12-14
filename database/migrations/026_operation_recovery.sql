-- Журнал попыток восстановления и межпроцессная блокировка на пользователя/аккаунт.
CREATE TABLE operation_attempts (
    id              INTEGER PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id   INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL,
    connection_key  INTEGER NOT NULL DEFAULT 0,
    operation_type  TEXT NOT NULL CHECK (operation_type IN
                    ('pricing','relist','recreate','customer_delivery','service_delivery')),
    operation_key   TEXT NOT NULL,
    attempt_no      INTEGER NOT NULL CHECK (attempt_no > 0),
    status          TEXT NOT NULL CHECK (status IN ('started','succeeded','failed','unknown','skipped')),
    error_code      TEXT NOT NULL DEFAULT '',
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    UNIQUE (user_id, connection_key, operation_type, operation_key, attempt_no)
);
CREATE INDEX idx_operation_attempts_scope
    ON operation_attempts(user_id, connection_key, operation_type, started_at);
CREATE INDEX idx_operation_attempts_status
    ON operation_attempts(user_id, connection_key, status, started_at);

CREATE TABLE recovery_locks (
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_key  INTEGER NOT NULL DEFAULT 0,
    lock_name       TEXT NOT NULL,
    owner_token     TEXT NOT NULL,
    lease_until     TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (user_id, connection_key, lock_name)
);
CREATE INDEX idx_recovery_locks_lease ON recovery_locks(lease_until);
