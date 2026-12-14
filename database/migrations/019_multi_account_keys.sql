-- Завершение мультиаккаунтной изоляции.
-- В ранней версии connection_id уже был добавлен, но UNIQUE/PK оставались user-wide.
-- Разводим естественные ключи по магазину и переносим прежние строки без потери истории.

-- Сделки: сохраняем связь прибыли через составной FK (user_id, id).
CREATE TABLE deals_new (
    id               INTEGER PRIMARY KEY,
    user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id    INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL,
    playerok_deal_id TEXT    NOT NULL,
    item_id          TEXT,
    item_name        TEXT    NOT NULL DEFAULT '',
    status           TEXT    NOT NULL,
    category         TEXT    NOT NULL CHECK (category IN ('active', 'success', 'refund', 'cancelled')),
    price            REAL    CHECK (price IS NULL OR price >= 0),
    paid_at          TEXT,
    success_at       TEXT,
    refund_at        TEXT,
    cancel_at        TEXT,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    UNIQUE (user_id, id)
);
INSERT INTO deals_new(id,user_id,connection_id,playerok_deal_id,item_id,item_name,status,category,price,
                      paid_at,success_at,refund_at,cancel_at,created_at,updated_at)
SELECT id,user_id,connection_id,playerok_deal_id,item_id,item_name,status,category,price,
       paid_at,success_at,refund_at,cancel_at,created_at,updated_at FROM deals;

CREATE TABLE profit_records_new (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    deal_id    INTEGER NOT NULL,
    cost_price REAL    NOT NULL CHECK (cost_price >= 0),
    profit     REAL    NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    UNIQUE (deal_id),
    UNIQUE (user_id, deal_id),
    FOREIGN KEY (user_id, deal_id) REFERENCES deals_new(user_id, id) ON DELETE CASCADE
);
INSERT INTO profit_records_new(id,user_id,deal_id,cost_price,profit,is_default)
SELECT id,user_id,deal_id,cost_price,profit,is_default FROM profit_records;
DROP TABLE profit_records;
DROP TABLE deals;
ALTER TABLE deals_new RENAME TO deals;
ALTER TABLE profit_records_new RENAME TO profit_records;
CREATE UNIQUE INDEX uq_deals_connection_key
    ON deals(user_id, COALESCE(connection_id, 0), playerok_deal_id);
CREATE INDEX idx_deals_user_category ON deals(user_id, category);
CREATE INDEX idx_deals_user_success ON deals(user_id, success_at);
CREATE INDEX idx_deals_user_conn_category ON deals(user_id, connection_id, category);
CREATE INDEX idx_deals_user_conn_success ON deals(user_id, connection_id, success_at);
CREATE INDEX idx_profit_user ON profit_records(user_id);

-- Кэш карточек: один и тот же внешний item_id может существовать в двух магазинах.
CREATE TABLE items_cache_new (
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL,
    item_id       TEXT    NOT NULL,
    name          TEXT    NOT NULL,
    price         REAL,
    status        TEXT    NOT NULL,
    approval_date TEXT,
    synced_at     TEXT    NOT NULL
);
INSERT INTO items_cache_new(user_id,connection_id,item_id,name,price,status,approval_date,synced_at)
SELECT user_id,connection_id,item_id,name,price,status,approval_date,synced_at FROM items_cache;
DROP TABLE items_cache;
ALTER TABLE items_cache_new RENAME TO items_cache;
CREATE UNIQUE INDEX uq_items_cache_connection_key
    ON items_cache(user_id, COALESCE(connection_id, 0), item_id);
CREATE INDEX idx_items_cache_age ON items_cache(user_id, status, approval_date);
CREATE INDEX idx_items_cache_user_conn ON items_cache(user_id, connection_id, status);

-- Операции перевыставления и пересоздания тоже имеют внешний ID товара, не уникальный между магазинами.
CREATE TABLE relist_operations_new (
    id            INTEGER PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL,
    item_id       TEXT    NOT NULL,
    status        TEXT    NOT NULL CHECK (status IN ('started', 'verified', 'failed', 'unknown')),
    error         TEXT    NOT NULL DEFAULT '',
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL
);
INSERT INTO relist_operations_new(id,user_id,connection_id,item_id,status,error,created_at,updated_at)
SELECT id,user_id,connection_id,item_id,status,error,created_at,updated_at FROM relist_operations;
DROP TABLE relist_operations;
ALTER TABLE relist_operations_new RENAME TO relist_operations;
CREATE UNIQUE INDEX uq_relist_connection_item
    ON relist_operations(user_id, COALESCE(connection_id, 0), item_id);
CREATE INDEX idx_relist_user_status ON relist_operations(user_id, status);
CREATE INDEX idx_relist_user_connection_status ON relist_operations(user_id, connection_id, status);

CREATE TABLE recreate_operations_new (
    id            INTEGER PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL,
    old_item_id   TEXT    NOT NULL,
    new_item_id   TEXT,
    status        TEXT    NOT NULL CHECK (status IN ('started','created','published','approved','done','failed','unknown')),
    backup_json   TEXT    NOT NULL,
    error         TEXT    NOT NULL DEFAULT '',
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0
);
INSERT INTO recreate_operations_new(id,user_id,connection_id,old_item_id,new_item_id,status,backup_json,error,
                                    created_at,updated_at,attempts)
SELECT id,user_id,connection_id,old_item_id,new_item_id,status,backup_json,error,created_at,updated_at,attempts
FROM recreate_operations;
DROP TABLE recreate_operations;
ALTER TABLE recreate_operations_new RENAME TO recreate_operations;
CREATE UNIQUE INDEX uq_recreate_connection_old_item
    ON recreate_operations(user_id, COALESCE(connection_id, 0), old_item_id);
CREATE INDEX idx_recreate_user_status ON recreate_operations(user_id, status);
CREATE INDEX idx_recreate_user_connection_status ON recreate_operations(user_id, connection_id, status);

-- Шаблоны автовыдачи (включая общий '*') принадлежат выбранному магазину.
CREATE TABLE customer_delivery_items_new (
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL,
    item_id       TEXT    NOT NULL,
    secret_ref    TEXT    NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    stock_left    INTEGER CHECK (stock_left IS NULL OR stock_left >= 0)
);
INSERT INTO customer_delivery_items_new(user_id,connection_id,item_id,secret_ref,enabled,created_at,updated_at,stock_left)
SELECT d.user_id,
       (SELECT c.id FROM playerok_connections c WHERE c.user_id=d.user_id
        ORDER BY (c.connection_status <> 'disabled') DESC,c.id DESC LIMIT 1),
       d.item_id,d.secret_ref,d.enabled,d.created_at,d.updated_at,d.stock_left
FROM customer_delivery_items d;
DROP TABLE customer_delivery_items;
ALTER TABLE customer_delivery_items_new RENAME TO customer_delivery_items;
CREATE UNIQUE INDEX uq_customer_delivery_item_connection
    ON customer_delivery_items(user_id, COALESCE(connection_id, 0), item_id);

-- Метрики карточек и мониторинг цен запускаются циклом для каждого подключения.
ALTER TABLE item_metric_snapshots ADD COLUMN connection_id INTEGER
    REFERENCES playerok_connections(id) ON DELETE SET NULL;
UPDATE item_metric_snapshots
SET connection_id = (
    SELECT c.id FROM playerok_connections c WHERE c.user_id=item_metric_snapshots.user_id
    ORDER BY (c.connection_status <> 'disabled') DESC,c.id DESC LIMIT 1
);
CREATE INDEX idx_item_metrics_user_connection_date
    ON item_metric_snapshots(user_id, connection_id, item_id, collected_at);

CREATE TABLE competitor_price_watches_new (
    id                INTEGER PRIMARY KEY,
    user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id     INTEGER REFERENCES playerok_connections(id) ON DELETE SET NULL,
    item_id           TEXT NOT NULL,
    label             TEXT NOT NULL DEFAULT '',
    threshold_percent REAL NOT NULL DEFAULT 5 CHECK (threshold_percent > 0 AND threshold_percent <= 100),
    baseline_price    REAL,
    last_price        REAL,
    last_alert_price  REAL,
    last_checked_at   TEXT,
    enabled           INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
INSERT INTO competitor_price_watches_new(id,user_id,connection_id,item_id,label,threshold_percent,baseline_price,
                                         last_price,last_alert_price,last_checked_at,enabled,created_at,updated_at)
SELECT w.id,w.user_id,
       (SELECT c.id FROM playerok_connections c WHERE c.user_id=w.user_id
        ORDER BY (c.connection_status <> 'disabled') DESC,c.id DESC LIMIT 1),
       w.item_id,w.label,w.threshold_percent,w.baseline_price,w.last_price,w.last_alert_price,w.last_checked_at,
       w.enabled,w.created_at,w.updated_at
FROM competitor_price_watches w;
DROP TABLE competitor_price_watches;
ALTER TABLE competitor_price_watches_new RENAME TO competitor_price_watches;
CREATE UNIQUE INDEX uq_competitor_watch_connection_item
    ON competitor_price_watches(user_id, COALESCE(connection_id, 0), item_id);
CREATE INDEX idx_competitor_watches_user_enabled
    ON competitor_price_watches(user_id, connection_id, enabled);


-- Идемпотентность событий тоже разделяется по магазину. Старые события без префикса
-- закрепляем за активным (или первым доступным) аккаунтом; уже помеченные
-- connection_id события Excel не переписываем.
UPDATE processed_events
SET event_id = CAST(COALESCE(
    (SELECT CAST(json_extract(us.settings_json, '$.active_connection_id') AS INTEGER)
     FROM user_settings us
     WHERE us.user_id = processed_events.user_id
       AND EXISTS (SELECT 1 FROM playerok_connections chosen
                   WHERE chosen.user_id = us.user_id
                     AND chosen.id = CAST(json_extract(us.settings_json, '$.active_connection_id') AS INTEGER)
                     AND chosen.connection_status <> 'disabled')),
    (SELECT c.id FROM playerok_connections c
     WHERE c.user_id = processed_events.user_id AND c.connection_status <> 'disabled'
     ORDER BY c.id LIMIT 1)
) AS TEXT) || ':' || event_id
WHERE EXISTS (SELECT 1 FROM playerok_connections c
              WHERE c.user_id = processed_events.user_id AND c.connection_status <> 'disabled')
  AND NOT EXISTS (SELECT 1 FROM playerok_connections c
                  WHERE c.user_id = processed_events.user_id
                    AND substr(processed_events.event_id, 1, length(CAST(c.id AS TEXT)) + 1)
                        = CAST(c.id AS TEXT) || ':');
