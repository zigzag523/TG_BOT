-- Public random revision for the seller's exact local template. No secret-derived tokens.
CREATE TABLE customer_stock_revisions (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    connection_id INTEGER NOT NULL REFERENCES playerok_connections(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    revision TEXT NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    PRIMARY KEY(user_id,connection_id,item_id)
);
INSERT INTO customer_stock_revisions(user_id,connection_id,item_id)
SELECT user_id,connection_id,item_id FROM customer_delivery_items WHERE connection_id IS NOT NULL;

CREATE TRIGGER variant_new_template AFTER INSERT ON customer_delivery_items
WHEN NEW.connection_id IS NOT NULL
BEGIN
    INSERT INTO customer_stock_revisions(user_id,connection_id,item_id)
    VALUES(NEW.user_id,NEW.connection_id,NEW.item_id);
END;
CREATE TRIGGER variant_remove_template AFTER DELETE ON customer_delivery_items
BEGIN
    DELETE FROM customer_stock_revisions WHERE user_id=OLD.user_id
        AND connection_id=OLD.connection_id AND item_id=OLD.item_id;
END;
CREATE TRIGGER variant_change_template AFTER UPDATE OF secret_ref,connection_id,item_id ON customer_delivery_items
BEGIN
    DELETE FROM customer_stock_revisions WHERE user_id=OLD.user_id
        AND connection_id=OLD.connection_id AND item_id=OLD.item_id;
    INSERT INTO customer_stock_revisions(user_id,connection_id,item_id)
    SELECT NEW.user_id,NEW.connection_id,NEW.item_id WHERE NEW.connection_id IS NOT NULL;
END;
CREATE TRIGGER variant_change_account AFTER UPDATE OF playerok_account_id,encrypted_credentials_reference,connection_status
ON playerok_connections
WHEN OLD.playerok_account_id IS NOT NEW.playerok_account_id
    OR OLD.encrypted_credentials_reference IS NOT NEW.encrypted_credentials_reference
    OR OLD.connection_status IS NOT NEW.connection_status
BEGIN
    UPDATE customer_stock_revisions SET revision=lower(hex(randomblob(16)))
    WHERE user_id=NEW.user_id AND connection_id=NEW.id;
END;

-- Every variant policy inherits 067's permanent requested-item and expiry guards.
CREATE TABLE customer_stock_variants (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    template_item_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version=1),
    platform TEXT NOT NULL CHECK(length(platform) BETWEEN 1 AND 32 AND platform NOT GLOB '*[^A-Z0-9_-]*'
        AND platform NOT IN ('UNKNOWN','GLOBAL','ANY')),
    region TEXT NOT NULL CHECK(region='N/A' OR region GLOB '[A-Z][A-Z]'),
    denomination_minor INTEGER,
    currency TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    CHECK ((denomination_minor IS NULL AND currency='N/A') OR
           (typeof(denomination_minor)='integer' AND denomination_minor BETWEEN 1 AND 9999999999
            AND currency GLOB '[A-Z][A-Z][A-Z]')),
    FOREIGN KEY(user_id,account_id,template_item_id)
        REFERENCES customer_stock_expiry_policy(user_id,account_id,template_item_id),
    UNIQUE(user_id,account_id,template_item_id)
);
CREATE TRIGGER variant_no_replace BEFORE INSERT ON customer_stock_variants
WHEN EXISTS (SELECT 1 FROM customer_stock_variants WHERE id=NEW.id OR
    (user_id=NEW.user_id AND account_id=NEW.account_id AND template_item_id=NEW.template_item_id))
BEGIN SELECT RAISE(ABORT,'variant_immutable'); END;
CREATE TRIGGER variant_no_update BEFORE UPDATE ON customer_stock_variants
BEGIN SELECT RAISE(ABORT,'variant_immutable'); END;
CREATE TRIGGER variant_no_delete BEFORE DELETE ON customer_stock_variants
WHEN EXISTS (SELECT 1 FROM users WHERE id=OLD.user_id)
BEGIN SELECT RAISE(ABORT,'variant_immutable'); END;

-- 066 prevents lot replacement, edits and deletion. No retroactive attribution.
ALTER TABLE customer_stock_lots ADD COLUMN variant_id INTEGER REFERENCES customer_stock_variants(id);
ALTER TABLE customer_stock_lots ADD COLUMN variant_revision TEXT;
ALTER TABLE customer_delivery_stock_items ADD COLUMN variant_writer INTEGER NOT NULL DEFAULT 0;
ALTER TABLE customer_deliveries ADD COLUMN variant_attempt INTEGER NOT NULL DEFAULT 0;

CREATE TRIGGER variant_require_reserver BEFORE UPDATE OF status ON customer_delivery_stock_items
WHEN NEW.status='reserved' AND NEW.variant_writer<=OLD.variant_writer AND EXISTS (
    SELECT 1 FROM customer_stock_coverage v JOIN customer_stock_variants m
      ON m.user_id=v.user_id AND m.account_id=v.account_id AND m.template_item_id=v.template_item_id
    WHERE v.id=OLD.id)
BEGIN SELECT RAISE(ABORT,'variant_writer_required'); END;
CREATE TRIGGER variant_require_claimant BEFORE UPDATE OF status ON customer_deliveries
WHEN NEW.status='sending' AND (NEW.variant_attempt<>NEW.attempts OR NEW.variant_attempt<=OLD.variant_attempt)
AND EXISTS (
    SELECT 1 FROM customer_stock_variants m JOIN playerok_connections a
      ON a.user_id=m.user_id AND a.playerok_account_id=m.account_id
    WHERE a.id=NEW.connection_id AND m.user_id=NEW.user_id AND m.template_item_id=NEW.item_id)
BEGIN SELECT RAISE(ABORT,'variant_writer_required'); END;

DROP VIEW customer_stock_eligibility;
CREATE VIEW customer_stock_eligibility AS
SELECT v.*, l.expires_at, l.expiry_kind, m.version AS variant_version,
    CASE WHEN NOT v.verified THEN 0
         WHEN m.id IS NOT NULL AND (m.version<>1 OR v.policy_version IS NOT 1
           OR l.variant_id IS NOT m.id OR l.imported_connection_id IS NOT v.connection_id
           OR r.revision IS NULL OR l.variant_revision IS NOT r.revision) THEN 0
         WHEN m.id IS NULL AND l.variant_id IS NOT NULL THEN 0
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
    AND t.item_id=v.template_item_id
LEFT JOIN customer_stock_variants m ON m.user_id=v.user_id AND m.account_id=v.account_id
    AND m.template_item_id=v.template_item_id
LEFT JOIN customer_stock_revisions r ON r.user_id=v.user_id AND r.connection_id=v.connection_id
    AND r.item_id=v.template_item_id;
