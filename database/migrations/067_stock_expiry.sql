-- Permanent opt-in for this seller/account/exact pool. Reconnect may move a pool.
CREATE TABLE customer_stock_expiry_policy (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    template_item_id TEXT NOT NULL CHECK (length(trim(template_item_id))>0 AND template_item_id<>'*'
        AND substr(template_item_id,1,5)<>'name:'),
    version INTEGER NOT NULL CHECK (version=1),
    enabled_at TEXT NOT NULL,
    PRIMARY KEY(user_id,account_id,template_item_id),
    FOREIGN KEY(user_id,account_id) REFERENCES customer_stock_keys(user_id,account_id)
);
CREATE TRIGGER expiry_policy_keep BEFORE DELETE ON customer_stock_expiry_policy
WHEN EXISTS (SELECT 1 FROM users WHERE id=OLD.user_id)
BEGIN SELECT RAISE(ABORT,'expiry_policy_required'); END;
CREATE TRIGGER expiry_policy_fixed BEFORE UPDATE ON customer_stock_expiry_policy
BEGIN SELECT RAISE(ABORT,'expiry_policy_required'); END;

-- Existing rows and rollback imports have no declaration. Lot immutability from 066 applies.
ALTER TABLE customer_stock_lots ADD COLUMN expiry_template_ref TEXT;
ALTER TABLE customer_stock_lots ADD COLUMN expires_at TEXT;
ALTER TABLE customer_stock_lots ADD COLUMN expiry_kind TEXT NOT NULL DEFAULT 'unknown'
    CHECK (expiry_kind IN ('unknown','never','utc') AND
      ((expiry_kind='utc' AND expires_at IS NOT NULL AND length(expires_at)=20
        AND strftime('%Y-%m-%dT%H:%M:%SZ',expires_at,'+0 seconds') IS expires_at)
       OR (expiry_kind<>'utc' AND expires_at IS NULL)));

-- Old SQL cannot acknowledge a guarded reservation or a new claim attempt.
-- The claim counter must advance even on retries following a failed lookup.
ALTER TABLE customer_delivery_stock_items ADD COLUMN expiry_writer INTEGER NOT NULL DEFAULT 0;
ALTER TABLE customer_deliveries ADD COLUMN expiry_attempt INTEGER NOT NULL DEFAULT 0;

CREATE VIEW customer_stock_policy_scope AS
SELECT v.*, p.version AS policy_version
FROM customer_stock_coverage v
LEFT JOIN customer_stock_expiry_policy p ON p.user_id=v.user_id AND p.account_id=v.account_id
    AND p.template_item_id=v.template_item_id;

-- A reconnect may change connection_id, never the identity of a guarded unit.
CREATE TRIGGER expiry_keep_pool BEFORE UPDATE OF template_item_id ON customer_delivery_stock_items
WHEN OLD.template_item_id<>NEW.template_item_id AND EXISTS (
    SELECT 1 FROM customer_stock_policy_scope WHERE id=OLD.id AND policy_version IS NOT NULL)
BEGIN SELECT RAISE(ABORT,'expiry_pool_immutable'); END;

CREATE TRIGGER expiry_require_reserver BEFORE UPDATE OF status ON customer_delivery_stock_items
WHEN NEW.status='reserved' AND NEW.expiry_writer<=OLD.expiry_writer
    AND EXISTS (SELECT 1 FROM customer_stock_policy_scope WHERE id=OLD.id AND policy_version IS NOT NULL)
BEGIN SELECT RAISE(ABORT,'expiry_writer_required'); END;

-- The permanent policy is for the deal's requested item, not just the
-- stock source selected by the caller. Deleting/replacing its exact template
-- must not permit a wildcard/name/static fallback, including in old code.
CREATE TRIGGER expiry_require_exact_deal BEFORE INSERT ON customer_deliveries
WHEN EXISTS (
    SELECT 1 FROM customer_stock_expiry_policy p
    JOIN playerok_connections a ON a.user_id=p.user_id AND a.playerok_account_id=p.account_id
    WHERE a.id=NEW.connection_id AND p.user_id=NEW.user_id AND p.template_item_id=NEW.item_id)
AND (NEW.status<>'pending' OR NEW.expiry_attempt<>0 OR NOT EXISTS (
    SELECT 1 FROM customer_delivery_stock_items s
    JOIN customer_stock_policy_scope v ON v.id=s.id
    WHERE s.user_id=NEW.user_id AND s.connection_id=NEW.connection_id
      AND s.template_item_id=NEW.item_id AND s.deal_id=NEW.playerok_deal_id
      AND s.secret_ref=NEW.secret_ref AND s.status='reserved' AND s.expiry_writer=1
      AND v.policy_version=1))
BEGIN SELECT RAISE(ABORT,'expiry_writer_required'); END;

CREATE TRIGGER expiry_require_claimant BEFORE UPDATE OF status ON customer_deliveries
WHEN NEW.status='sending' AND (
    EXISTS (SELECT 1 FROM customer_delivery_stock_items s
        JOIN customer_stock_policy_scope v ON v.id=s.id
        WHERE s.user_id=NEW.user_id AND s.secret_ref=NEW.secret_ref AND v.policy_version IS NOT NULL)
    OR EXISTS (SELECT 1 FROM customer_stock_expiry_policy p
        JOIN playerok_connections a ON a.user_id=p.user_id AND a.playerok_account_id=p.account_id
        WHERE a.id=NEW.connection_id AND p.user_id=NEW.user_id AND p.template_item_id=NEW.item_id))
AND (NEW.expiry_attempt<>NEW.attempts OR NEW.expiry_attempt<=OLD.expiry_attempt OR NOT EXISTS (
    SELECT 1 FROM customer_delivery_stock_items s JOIN customer_stock_policy_scope v ON v.id=s.id
    WHERE s.user_id=NEW.user_id AND s.connection_id=NEW.connection_id
      AND s.template_item_id=NEW.item_id AND s.deal_id=NEW.playerok_deal_id
      AND s.secret_ref=NEW.secret_ref AND s.status='reserved' AND s.expiry_writer=1
      AND v.policy_version=1))
BEGIN SELECT RAISE(ABORT,'expiry_writer_required'); END;

-- stock_utc() is registered only on this application's eligibility reads.
CREATE VIEW customer_stock_eligibility AS
SELECT v.*, l.expires_at, l.expiry_kind,
    CASE WHEN NOT v.verified THEN 0
         WHEN v.policy_version IS NULL THEN 1
         WHEN v.policy_version=1 AND v.connection_status='active' AND t.enabled=1
           AND t.stock_mode='pool' AND t.secret_ref=l.expiry_template_ref
           AND (l.expiry_kind='never' OR (l.expiry_kind='utc' AND l.expires_at>stock_utc()))
         THEN 1 ELSE 0 END AS eligible
FROM customer_stock_policy_scope v
JOIN customer_delivery_stock_items s ON s.id=v.id
LEFT JOIN customer_stock_lot_units u ON u.history_id=s.history_id
LEFT JOIN customer_stock_lots l ON l.id=u.lot_id AND l.user_id=v.user_id
    AND l.account_id=v.account_id AND l.template_item_id=v.template_item_id AND l.version=1
LEFT JOIN customer_delivery_items t ON t.user_id=v.user_id AND t.connection_id=v.connection_id
    AND t.item_id=v.template_item_id;
