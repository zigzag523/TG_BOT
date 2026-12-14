-- Автовыдача кодов подписки покупателям на Playerok (таблица только владельца сервиса).
CREATE TABLE license_deliveries (
    id              INTEGER PRIMARY KEY,
    deal_id         TEXT    NOT NULL UNIQUE,         -- одна выдача на сделку: защита от повторов
    item_id         TEXT    NOT NULL,
    buyer_id        TEXT,
    chat_id         TEXT    NOT NULL,
    license_id      INTEGER NOT NULL REFERENCES licenses(id) ON DELETE RESTRICT,
    plan            TEXT    NOT NULL CHECK (plan IN ('START', 'PRO', 'ULTRA')),
    duration_days   INTEGER NOT NULL CHECK (duration_days > 0),
    status          TEXT    NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'unknown', 'abandoned')),
    code_ref        TEXT,                            -- ссылка на зашифрованный код, пока он не доставлен
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    sent_at         TEXT,
    error           TEXT    NOT NULL DEFAULT '',
    CHECK (status <> 'sent' OR sent_at IS NOT NULL)
);
CREATE INDEX idx_deliveries_due ON license_deliveries(status, next_attempt_at);
