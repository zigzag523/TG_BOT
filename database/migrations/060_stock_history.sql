-- One encrypted random verification key per seller and verified Playerok account.
-- Both tables outlive a connection, a template and the removable pool rows.
CREATE TABLE customer_stock_keys (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL CHECK (length(trim(account_id)) > 0),
    version INTEGER NOT NULL CHECK (version = 1),
    key_ref TEXT NOT NULL,
    verifier BLOB NOT NULL CHECK (typeof(verifier)='blob' AND length(verifier) = 32),
    PRIMARY KEY (user_id, account_id)
);

CREATE TABLE customer_stock_history (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    fingerprint BLOB NOT NULL CHECK (typeof(fingerprint)='blob' AND length(fingerprint) = 32),
    secret_ref TEXT NOT NULL,
    FOREIGN KEY (user_id, account_id) REFERENCES customer_stock_keys(user_id, account_id),
    UNIQUE (user_id, account_id, fingerprint),
    UNIQUE (user_id, secret_ref)
);

-- No decrypt/backfill. Keep all original statuses, including in-flight rows.
ALTER TABLE customer_delivery_stock_items ADD COLUMN history_id INTEGER REFERENCES customer_stock_history(id);
CREATE UNIQUE INDEX idx_stock_history_link ON customer_delivery_stock_items(history_id)
    WHERE history_id IS NOT NULL;

CREATE VIEW customer_stock_coverage AS
SELECT s.id, s.user_id, s.connection_id, s.template_item_id, s.status, s.created_at, s.updated_at,
       p.playerok_account_id AS account_id, p.connection_status,
       h.id IS NOT NULL AND k.version IS 1 AS verified
FROM customer_delivery_stock_items s
LEFT JOIN playerok_connections p ON p.id=s.connection_id AND p.user_id=s.user_id
LEFT JOIN customer_stock_history h ON h.id=s.history_id AND h.user_id=s.user_id
    AND h.account_id=p.playerok_account_id AND h.secret_ref=s.secret_ref
LEFT JOIN customer_stock_keys k ON k.user_id=h.user_id AND k.account_id=h.account_id;

-- Reject pre-060 writers even on application rollback. Keep unproved rows
-- as reconciliation evidence. Existing in-flight transitions are unaffected.
CREATE TRIGGER stock_require_history AFTER INSERT ON customer_delivery_stock_items
WHEN NOT EXISTS (SELECT 1 FROM customer_stock_coverage WHERE id=NEW.id AND verified)
BEGIN
    SELECT RAISE(ABORT, 'stock_history_required');
END;
CREATE TRIGGER stock_hold_legacy BEFORE UPDATE OF status ON customer_delivery_stock_items
WHEN OLD.status='available' AND NOT EXISTS (
    SELECT 1 FROM customer_stock_coverage WHERE id=OLD.id AND verified)
BEGIN
    SELECT RAISE(ABORT, 'stock_history_required');
END;
CREATE TRIGGER stock_keep_legacy BEFORE DELETE ON customer_delivery_stock_items
WHEN EXISTS (SELECT 1 FROM users WHERE id=OLD.user_id) AND NOT EXISTS (
    SELECT 1 FROM customer_stock_coverage WHERE id=OLD.id AND verified)
BEGIN
    SELECT RAISE(ABORT, 'stock_history_required');
END;
