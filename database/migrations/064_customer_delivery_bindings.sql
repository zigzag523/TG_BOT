-- Keep provenance separate from mutable queue rows and their public projections.
-- No historical backfill. A missing binding cannot authorize any send.
CREATE TABLE customer_delivery_bindings (
    delivery_id INTEGER PRIMARY KEY REFERENCES customer_deliveries(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    connection_id INTEGER NOT NULL,
    playerok_deal_id TEXT NOT NULL,
    playerok_account_id TEXT NOT NULL,
    credentials_ref TEXT NOT NULL,
    actor_telegram_id INTEGER NOT NULL
);
