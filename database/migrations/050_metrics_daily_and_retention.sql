-- Суточные агрегаты метрик карточек: сырые снимки можно безопасно чистить после rollup.
CREATE TABLE IF NOT EXISTS item_metric_daily (
    user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_key INTEGER NOT NULL DEFAULT 0,
    item_id        TEXT    NOT NULL,
    day            TEXT    NOT NULL,
    views          INTEGER,
    deals          INTEGER,
    price          REAL,
    status         TEXT    NOT NULL DEFAULT '',
    captured_at    TEXT    NOT NULL,
    PRIMARY KEY (user_id, connection_key, item_id, day)
);
CREATE INDEX IF NOT EXISTS idx_item_metrics_daily_scope
    ON item_metric_daily(user_id, connection_key, day);
CREATE INDEX IF NOT EXISTS idx_item_metrics_snapshots_collected
    ON item_metric_snapshots(collected_at);
