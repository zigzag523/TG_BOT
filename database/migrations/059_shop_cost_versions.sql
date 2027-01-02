-- Only an explicit shop opt-in creates a general version. All 058 rows stay item-only.
ALTER TABLE item_cost_versions ADD COLUMN is_general INTEGER NOT NULL DEFAULT 0
    CHECK (is_general = 0 OR (is_general = 1 AND item_id = ''));
