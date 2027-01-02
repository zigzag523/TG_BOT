-- Synthetic evidence only. Old mock rows matched by title are never eligible.
ALTER TABLE mock_playerok_deals ADD COLUMN exact_item_id TEXT;
ALTER TABLE mock_playerok_deals ADD COLUMN paid_at TEXT;
ALTER TABLE mock_playerok_deals ADD COLUMN fee_minor INTEGER CHECK(fee_minor >= 0);
ALTER TABLE mock_playerok_deals ADD COLUMN currency TEXT;

CREATE TABLE mock_procurement_policy (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    connection_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    consent_at INTEGER NOT NULL,
    revision TEXT NOT NULL,
    settings TEXT NOT NULL,
    PRIMARY KEY(user_id, account_id, connection_id, item_id)
);

-- A reconnect must never make the same sale chargeable again.
CREATE TABLE mock_procurement_orders (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL,
    connection_id INTEGER NOT NULL,
    deal_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL UNIQUE,
    sequence INTEGER NOT NULL CHECK(sequence BETWEEN 1 AND 32),
    revision TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    paid_at INTEGER,
    net INTEGER,
    provider TEXT NOT NULL,
    sku TEXT NOT NULL,
    quote TEXT NOT NULL,
    total INTEGER NOT NULL CHECK(total >= 0),
    result TEXT NOT NULL CHECK(result IN ('BLOCKED','UNKNOWN','SUCCESS','DECLINED','REFUNDED')),
    delivered_at INTEGER,
    review TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(user_id,account_id,deal_id,sequence),
    UNIQUE(user_id,account_id,deal_id,provider),
    UNIQUE(user_id,attempt_id),
    CHECK(delivered_at IS NULL OR result='SUCCESS')
);
CREATE UNIQUE INDEX mock_procurement_active ON mock_procurement_orders(user_id,account_id,deal_id)
    WHERE result NOT IN ('DECLINED','REFUNDED');
CREATE INDEX mock_procurement_daily ON mock_procurement_orders(user_id,created_at);

-- One demo opening balance per seller, independent of the selected connection.
-- No personal API keys, real balances, transfers or replenishment.
CREATE TABLE mock_procurement_journal (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    attempt_id TEXT,
    kind TEXT NOT NULL CHECK(kind IN ('OPEN','HOLD','CAPTURE','RELEASE','LOSS')),
    amount INTEGER NOT NULL CHECK(typeof(amount)='integer' AND amount > 0),
    recorded_at INTEGER NOT NULL,
    CHECK((kind='OPEN')=(attempt_id IS NULL)),
    FOREIGN KEY(user_id,attempt_id) REFERENCES mock_procurement_orders(user_id,attempt_id) ON DELETE CASCADE,
    UNIQUE(user_id,attempt_id,kind)
);
CREATE UNIQUE INDEX mock_open_once ON mock_procurement_journal(user_id) WHERE kind='OPEN';
CREATE UNIQUE INDEX mock_settle_once ON mock_procurement_journal(user_id,attempt_id)
    WHERE kind IN ('CAPTURE','RELEASE');
CREATE TRIGGER mock_journal_no_update BEFORE UPDATE ON mock_procurement_journal
BEGIN SELECT RAISE(ABORT,'immutable_mock_journal'); END;
CREATE TRIGGER mock_journal_no_delete BEFORE DELETE ON mock_procurement_journal
WHEN EXISTS (SELECT 1 FROM users WHERE id=OLD.user_id)
BEGIN SELECT RAISE(ABORT,'immutable_mock_journal'); END;
CREATE TRIGGER mock_journal_no_replace BEFORE INSERT ON mock_procurement_journal
WHEN EXISTS (SELECT 1 FROM mock_procurement_journal WHERE id=NEW.id OR
    (user_id=NEW.user_id AND attempt_id IS NEW.attempt_id AND
    (kind=NEW.kind OR (kind IN ('CAPTURE','RELEASE') AND NEW.kind IN ('CAPTURE','RELEASE')))))
BEGIN SELECT RAISE(ABORT,'immutable_mock_journal'); END;

-- Fake remote account. Simulates a supplier which remembers accepted submissions
-- even when the bot process dies before receiving/recording the response.
CREATE TABLE mock_supplier_receipts (
    attempt_id TEXT PRIMARY KEY REFERENCES mock_procurement_orders(attempt_id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('SUCCESS','DECLINED','REFUNDED','UNKNOWN'))
);
