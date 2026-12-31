-- Cost declarations are independent of fulfillment eligibility. No legacy backfill.
CREATE TABLE customer_stock_lots (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    imported_connection_id INTEGER NOT NULL,
    template_item_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (typeof(quantity)='integer' AND quantity BETWEEN 1 AND 500),
    recorded_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version=1),
    currency TEXT NOT NULL CHECK (currency='RUB'),
    -- NULL means unknown. Zero is an explicit seller declaration.
    unit_cost_minor INTEGER CHECK (unit_cost_minor IS NULL OR
        (typeof(unit_cost_minor)='integer' AND unit_cost_minor BETWEEN 0 AND 9999999999)),
    FOREIGN KEY (user_id, account_id) REFERENCES customer_stock_keys(user_id, account_id)
);
CREATE INDEX idx_stock_lots_account ON customer_stock_lots(user_id,account_id);

CREATE TABLE customer_stock_lot_units (
    history_id INTEGER PRIMARY KEY REFERENCES customer_stock_history(id) ON DELETE CASCADE,
    lot_id INTEGER NOT NULL REFERENCES customer_stock_lots(id) ON DELETE CASCADE
);
CREATE INDEX idx_stock_lot_members ON customer_stock_lot_units(lot_id);

CREATE TRIGGER stock_lot_proof BEFORE INSERT ON customer_stock_lot_units
WHEN EXISTS (SELECT 1 FROM customer_stock_lot_units WHERE history_id=NEW.history_id)
OR NOT EXISTS (
    SELECT 1 FROM customer_stock_lots l
    JOIN customer_stock_coverage v ON v.user_id=l.user_id AND v.account_id=l.account_id
        AND v.connection_id=l.imported_connection_id AND v.template_item_id=l.template_item_id
    JOIN customer_delivery_stock_items s ON s.id=v.id
    WHERE l.id=NEW.lot_id AND s.history_id=NEW.history_id
        AND l.quantity > (SELECT COUNT(*) FROM customer_stock_lot_units WHERE lot_id=l.id)
        AND v.verified AND v.status='available'
)
BEGIN
    SELECT RAISE(ABORT, 'stock_lot_proof_required');
END;

CREATE TRIGGER stock_lot_no_replace BEFORE INSERT ON customer_stock_lots
WHEN EXISTS (SELECT 1 FROM customer_stock_lots WHERE id=NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'stock_lot_immutable');
END;
CREATE TRIGGER stock_lot_no_update BEFORE UPDATE ON customer_stock_lots
BEGIN
    SELECT RAISE(ABORT, 'stock_lot_immutable');
END;
CREATE TRIGGER stock_lot_no_delete BEFORE DELETE ON customer_stock_lots
WHEN EXISTS (SELECT 1 FROM users WHERE id=OLD.user_id)
BEGIN
    SELECT RAISE(ABORT, 'stock_lot_immutable');
END;
CREATE TRIGGER stock_lot_unit_no_update BEFORE UPDATE ON customer_stock_lot_units
BEGIN
    SELECT RAISE(ABORT, 'stock_lot_immutable');
END;
CREATE TRIGGER stock_lot_unit_no_delete BEFORE DELETE ON customer_stock_lot_units
WHEN EXISTS (SELECT 1 FROM customer_stock_lots l JOIN users u ON u.id=l.user_id WHERE l.id=OLD.lot_id)
BEGIN
    SELECT RAISE(ABORT, 'stock_lot_immutable');
END;
