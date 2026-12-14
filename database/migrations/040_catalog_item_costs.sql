-- Себестоимость создаваемых из каталога карточек. Значения в RUB для прибыли,
-- исходная валюта и курс сохраняются для прозрачности расчёта.
CREATE TABLE playerok_item_cost_defaults (
    user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id    INTEGER NOT NULL,
    item_id          TEXT NOT NULL,
    cost_price_rub   REAL NOT NULL CHECK (cost_price_rub >= 0),
    source_amount    REAL NOT NULL CHECK (source_amount >= 0),
    source_currency  TEXT NOT NULL CHECK (source_currency IN ('RUB','USDT')),
    fx_rate          REAL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (user_id, connection_id, item_id),
    FOREIGN KEY (user_id, connection_id) REFERENCES playerok_connections(user_id, id) ON DELETE CASCADE
);
CREATE INDEX idx_playerok_item_cost_defaults_item
    ON playerok_item_cost_defaults(user_id, connection_id, item_id);
