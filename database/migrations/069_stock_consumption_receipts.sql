-- Local successful send evidence only. Never backfill or infer settlement.
CREATE TABLE customer_stock_consumption_receipts (
    history_id INTEGER PRIMARY KEY REFERENCES customer_stock_history(id) ON DELETE CASCADE,
    lot_id INTEGER NOT NULL REFERENCES customer_stock_lots(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    original_connection_id INTEGER NOT NULL,
    delivery_id INTEGER NOT NULL,
    playerok_deal_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    template_item_id TEXT NOT NULL,
    attempt INTEGER NOT NULL CHECK(typeof(attempt)='integer' AND attempt>0),
    sent_at TEXT NOT NULL,
    currency TEXT NOT NULL CHECK(currency='RUB'),
    unit_cost_minor INTEGER CHECK(unit_cost_minor IS NULL OR
        (typeof(unit_cost_minor)='integer' AND unit_cost_minor BETWEEN 0 AND 9999999999)),
    UNIQUE(user_id,account_id,playerok_deal_id)
);
CREATE INDEX idx_stock_consumption_period ON customer_stock_consumption_receipts(user_id,account_id,sent_at);

CREATE TRIGGER stock_consumption_proof BEFORE INSERT ON customer_stock_consumption_receipts
WHEN NOT EXISTS (
    SELECT 1 FROM customer_deliveries d
    JOIN customer_delivery_bindings b ON b.delivery_id=d.id AND b.user_id=d.user_id
      AND b.connection_id=d.connection_id AND b.playerok_deal_id=d.playerok_deal_id
    JOIN customer_delivery_stock_items s ON s.user_id=d.user_id AND s.connection_id=d.connection_id
      AND s.deal_id=d.playerok_deal_id AND s.secret_ref=d.secret_ref
    JOIN customer_stock_history h ON h.id=s.history_id AND h.user_id=d.user_id
      AND h.account_id=b.playerok_account_id AND h.secret_ref=s.secret_ref
    JOIN customer_stock_lot_units u ON u.history_id=h.id
    JOIN customer_stock_lots l ON l.id=u.lot_id AND l.user_id=h.user_id AND l.account_id=h.account_id
      AND l.template_item_id=s.template_item_id AND l.version=1
    WHERE d.id=NEW.delivery_id AND d.user_id=NEW.user_id AND d.connection_id=NEW.original_connection_id
      AND d.playerok_deal_id=NEW.playerok_deal_id AND d.item_id=NEW.item_id
      AND b.playerok_account_id=NEW.account_id AND d.status='sent'
      AND d.attempts=NEW.attempt AND d.sent_at=NEW.sent_at AND s.status='sent'
      AND s.updated_at=NEW.sent_at AND s.template_item_id=NEW.template_item_id
      AND h.id=NEW.history_id AND l.id=NEW.lot_id AND l.currency=NEW.currency
      AND l.unit_cost_minor IS NEW.unit_cost_minor
      AND (SELECT COUNT(*) FROM customer_delivery_stock_items other WHERE other.user_id=d.user_id
           AND other.connection_id=d.connection_id AND other.deal_id=d.playerok_deal_id)=1
)
BEGIN SELECT RAISE(ABORT,'stock_consumption_proof_required'); END;
CREATE TRIGGER stock_consumption_no_replace BEFORE INSERT ON customer_stock_consumption_receipts
WHEN EXISTS (SELECT 1 FROM customer_stock_consumption_receipts WHERE history_id=NEW.history_id
    OR (user_id=NEW.user_id AND account_id=NEW.account_id
       AND playerok_deal_id=NEW.playerok_deal_id))
BEGIN SELECT RAISE(ABORT,'stock_consumption_immutable'); END;
CREATE TRIGGER stock_consumption_no_update BEFORE UPDATE ON customer_stock_consumption_receipts
BEGIN SELECT RAISE(ABORT,'stock_consumption_immutable'); END;
CREATE TRIGGER stock_consumption_no_delete BEFORE DELETE ON customer_stock_consumption_receipts
WHEN EXISTS (SELECT 1 FROM users WHERE id=OLD.user_id)
BEGIN SELECT RAISE(ABORT,'stock_consumption_immutable'); END;
