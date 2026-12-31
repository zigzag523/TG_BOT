-- Bounded review slots with tiny immutable local observation projections.
-- No action execution, external listing proof, or historical metric stream.
CREATE TABLE sku_review_journal (
    user_id INTEGER NOT NULL,
    connection_id INTEGER NOT NULL,
    account_id TEXT NOT NULL CHECK (length(trim(account_id)) > 0),
    slot INTEGER NOT NULL CHECK (slot BETWEEN 1 AND 20),
    revision INTEGER NOT NULL CHECK (revision > 0),
    item_id TEXT CHECK (item_id IS NULL OR length(item_id) BETWEEN 1 AND 128),
    review_kind TEXT CHECK (review_kind IN ('cost','stock','card','parameters')),
    due_on TEXT CHECK (due_on IS NULL OR length(due_on)=10),
    state TEXT CHECK (state IN ('planned','reviewed')),
    baseline_at TEXT,
    baseline_price REAL CHECK (baseline_price IS NULL OR baseline_price >= 0),
    baseline_status TEXT,
    followup_at TEXT,
    followup_price REAL CHECK (followup_price IS NULL OR followup_price >= 0),
    followup_status TEXT,
    actor_telegram_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((item_id IS NULL) = (review_kind IS NULL)),
    CHECK ((item_id IS NULL) = (state IS NULL)),
    CHECK (item_id IS NOT NULL OR (due_on IS NULL AND baseline_at IS NULL AND followup_at IS NULL)),
    CHECK (baseline_at IS NOT NULL OR (baseline_price IS NULL AND baseline_status IS NULL)),
    CHECK (followup_at IS NOT NULL OR (followup_price IS NULL AND followup_status IS NULL)),
    PRIMARY KEY (user_id,connection_id,account_id,slot),
    FOREIGN KEY (user_id,connection_id)
        REFERENCES playerok_connections(user_id,id) ON DELETE CASCADE
);
