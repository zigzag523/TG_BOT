-- Мастер создания карточек, сохранённые черновики, метрики и мониторинг публичных цен.
-- Значения товара (включая поля с логинами/ключами и фото) хранятся только в SecretStore;
-- в этой таблице остаются ссылки и технические статусы.
CREATE TABLE listing_drafts (
    id               INTEGER PRIMARY KEY,
    user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id    INTEGER NOT NULL,
    source_item_id   TEXT NOT NULL DEFAULT '',
    secret_ref       TEXT NOT NULL,
    fingerprint      TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft','creating','created','unknown','cancelled')),
    playerok_item_id TEXT,
    safe_error       TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE (user_id, id)
);
CREATE INDEX idx_listing_drafts_user_status ON listing_drafts(user_id, status, updated_at);
CREATE INDEX idx_listing_drafts_fingerprint ON listing_drafts(user_id, fingerprint, updated_at);

CREATE TABLE competitor_price_watches (
    id                INTEGER PRIMARY KEY,
    user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    item_id           TEXT NOT NULL,
    label             TEXT NOT NULL DEFAULT '',
    threshold_percent REAL NOT NULL DEFAULT 5 CHECK (threshold_percent > 0 AND threshold_percent <= 100),
    baseline_price    REAL,
    last_price        REAL,
    last_alert_price  REAL,
    last_checked_at   TEXT,
    enabled           INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE (user_id, item_id)
);
CREATE INDEX idx_competitor_watches_user_enabled ON competitor_price_watches(user_id, enabled);

CREATE TABLE item_metric_snapshots (
    id           INTEGER PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    item_id      TEXT NOT NULL,
    name         TEXT NOT NULL DEFAULT '',
    price        REAL,
    status       TEXT NOT NULL DEFAULT '',
    views        INTEGER,
    deals        INTEGER,
    collected_at TEXT NOT NULL
);
CREATE INDEX idx_item_metrics_user_item_date ON item_metric_snapshots(user_id, item_id, collected_at);
