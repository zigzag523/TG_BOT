-- Многопользовательская схема. Все пользовательские данные привязаны к users(id).
-- Время хранится как UTC ISO-8601 'YYYY-MM-DDTHH:MM:SSZ' (сравнивается как строка).

CREATE TABLE users (
    id          INTEGER PRIMARY KEY,
    telegram_id INTEGER NOT NULL UNIQUE,
    created_at  TEXT    NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'blocked'))
);

CREATE TABLE licenses (
    id            INTEGER PRIMARY KEY,
    code_hash     TEXT    NOT NULL UNIQUE,      -- HMAC-SHA256(pepper, код); сам код не хранится
    code_hint     TEXT    NOT NULL,             -- последние 4 символа, чтобы владелец узнал код
    plan          TEXT    NOT NULL CHECK (plan IN ('START', 'PRO', 'ULTRA')),
    duration_days INTEGER NOT NULL CHECK (duration_days > 0),
    status        TEXT    NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'activated', 'revoked')),
    created_at    TEXT    NOT NULL,
    activated_by  INTEGER REFERENCES users(id) ON DELETE RESTRICT,
    activated_at  TEXT,
    CHECK (status <> 'new' OR (activated_by IS NULL AND activated_at IS NULL)),
    CHECK (status <> 'activated' OR (activated_by IS NOT NULL AND activated_at IS NOT NULL))
);
CREATE INDEX idx_licenses_status ON licenses(status);

CREATE TABLE subscriptions (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    license_id INTEGER REFERENCES licenses(id) ON DELETE SET NULL,
    plan       TEXT    NOT NULL CHECK (plan IN ('START', 'PRO', 'ULTRA')),
    starts_at  TEXT    NOT NULL,
    expires_at TEXT    NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'cancelled')),
    CHECK (expires_at > starts_at)
);
CREATE INDEX idx_subscriptions_user ON subscriptions(user_id, expires_at);
CREATE UNIQUE INDEX uq_subscriptions_license ON subscriptions(license_id) WHERE license_id IS NOT NULL;

-- Один пользователь может иметь несколько подключений (лимит задаёт сервис, не схема).
CREATE TABLE playerok_connections (
    id                              INTEGER PRIMARY KEY,
    user_id                         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    encrypted_credentials_reference TEXT,       -- ССЫЛКА на секрет в хранилище, не сам секрет
    playerok_account_id             TEXT,
    connection_status               TEXT NOT NULL DEFAULT 'pending'
        CHECK (connection_status IN ('pending', 'active', 'auth_failed', 'error', 'disabled')),
    created_at                      TEXT NOT NULL,
    updated_at                      TEXT NOT NULL,
    UNIQUE (user_id, id)
);
CREATE INDEX idx_connections_user ON playerok_connections(user_id);
-- Один аккаунт Playerok не может быть одновременно подключён двум пользователям.
CREATE UNIQUE INDEX uq_connections_account ON playerok_connections(playerok_account_id)
    WHERE playerok_account_id IS NOT NULL AND connection_status <> 'disabled';

CREATE TABLE user_settings (
    id            INTEGER PRIMARY KEY,
    user_id       INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    settings_json TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(settings_json))
);

CREATE TABLE deals (
    id               INTEGER PRIMARY KEY,
    user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    playerok_deal_id TEXT    NOT NULL,
    item_id          TEXT,
    item_name        TEXT    NOT NULL DEFAULT '',
    status           TEXT    NOT NULL,          -- исходный статус Playerok (PAID, CONFIRMED, ...)
    category         TEXT    NOT NULL CHECK (category IN ('active', 'success', 'refund', 'cancelled')),
    price            REAL    CHECK (price IS NULL OR price >= 0),
    paid_at          TEXT,
    success_at       TEXT,
    refund_at        TEXT,
    cancel_at        TEXT,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    UNIQUE (user_id, playerok_deal_id),
    UNIQUE (user_id, id)
);
CREATE INDEX idx_deals_user_category ON deals(user_id, category);
CREATE INDEX idx_deals_user_success ON deals(user_id, success_at);

CREATE TABLE processed_events (
    id           INTEGER PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_id     TEXT    NOT NULL,
    event_type   TEXT    NOT NULL,
    processed_at TEXT    NOT NULL,
    UNIQUE (user_id, event_type, event_id)
);
CREATE INDEX idx_events_processed_at ON processed_events(processed_at);

-- Составной внешний ключ гарантирует: прибыль можно привязать только к сделке ТОГО ЖЕ пользователя.
CREATE TABLE profit_records (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    deal_id    INTEGER NOT NULL,
    cost_price REAL    NOT NULL CHECK (cost_price >= 0),
    profit     REAL    NOT NULL,
    UNIQUE (deal_id),
    FOREIGN KEY (user_id, deal_id) REFERENCES deals(user_id, id) ON DELETE CASCADE
);
CREATE INDEX idx_profit_user ON profit_records(user_id);

CREATE TABLE automation_tasks (
    id        INTEGER PRIMARY KEY,
    user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    task_type TEXT    NOT NULL,
    settings  TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(settings)),
    enabled   INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1))
);
CREATE INDEX idx_tasks_user_enabled ON automation_tasks(user_id, enabled);

CREATE TABLE operation_logs (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    operation  TEXT    NOT NULL,
    result     TEXT    NOT NULL CHECK (result IN ('ok', 'denied', 'fail')),
    details    TEXT    NOT NULL DEFAULT '',     -- без секретов; обрезается кодом
    created_at TEXT    NOT NULL
);
CREATE INDEX idx_logs_user_time ON operation_logs(user_id, created_at);
CREATE INDEX idx_logs_user_op ON operation_logs(user_id, operation, result, created_at);
