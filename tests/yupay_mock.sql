-- Fixture only. Never installed by production migrations.
CREATE TABLE mock_vouchers (
    order_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    account TEXT NOT NULL,
    connection_id INTEGER NOT NULL,
    operation TEXT NOT NULL,
    sku TEXT NOT NULL,
    deal TEXT,
    preview TEXT NOT NULL,
    binding TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'preview',
    actual_usd TEXT,
    lot_id INTEGER UNIQUE REFERENCES customer_stock_lots(id),
    UNIQUE(user_id,account,operation),
    UNIQUE(user_id,account,deal)
);
CREATE UNIQUE INDEX mock_unresolved ON mock_vouchers(user_id,account,sku)
    WHERE state='uncertain';
CREATE TRIGGER mock_intent_fixed BEFORE UPDATE OF order_id,user_id,account,connection_id,
    operation,sku,deal,preview,binding ON mock_vouchers
BEGIN SELECT RAISE(ABORT,'fixed intent'); END;

-- Exclude the ordinary delivery queue while this deal has a pending or held unit.
CREATE TRIGGER mock_hold BEFORE INSERT ON customer_deliveries
WHEN EXISTS (SELECT 1 FROM mock_vouchers v JOIN playerok_connections p
             ON p.id=NEW.connection_id AND p.user_id=v.user_id AND p.playerok_account_id=v.account
             WHERE v.user_id=NEW.user_id AND v.deal=NEW.playerok_deal_id
             AND v.state IN ('uncertain','reserved'))
BEGIN SELECT RAISE(ABORT,'voucher hold'); END;
