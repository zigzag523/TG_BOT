CREATE TABLE IF NOT EXISTS plugin_connections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    plugin_key TEXT NOT NULL,
    secret_ref TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled','error')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, plugin_key)
);
CREATE INDEX IF NOT EXISTS idx_plugin_connections_user ON plugin_connections(user_id, status);

CREATE TABLE IF NOT EXISTS plugin_operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    plugin_key TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('started','succeeded','failed','unknown')),
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, plugin_key, operation_key)
);
CREATE INDEX IF NOT EXISTS idx_plugin_operations_user ON plugin_operations(user_id, plugin_key, created_at);

CREATE TABLE IF NOT EXISTS telegram_star_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    telegram_charge_id TEXT NOT NULL UNIQUE,
    plan TEXT NOT NULL CHECK(plan IN ('START','PRO','ULTRA')),
    duration_days INTEGER NOT NULL CHECK(duration_days BETWEEN 1 AND 3660),
    amount INTEGER NOT NULL CHECK(amount > 0),
    currency TEXT NOT NULL CHECK(currency='XTR'),
    paid_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_star_payments_user ON telegram_star_payments(user_id, paid_at);

-- Existing ULTRA subscriptions gain the new plugin-manager flag; lower plans are unchanged.
UPDATE subscriptions
SET enabled_features = substr(enabled_features, 1, length(enabled_features) - 1) || ',"plugins"]'
WHERE plan = 'ULTRA'
  AND enabled_features LIKE '%]'
  AND enabled_features NOT LIKE '%"plugins"%';
