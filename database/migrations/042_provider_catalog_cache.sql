CREATE TABLE IF NOT EXISTS provider_catalog_cache (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider_key TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    sync_status TEXT NOT NULL CHECK(sync_status IN ('ok','error')),
    last_attempt_at TEXT NOT NULL,
    last_success_at TEXT,
    last_error_code TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(user_id, provider_key)
);
