ALTER TABLE telegram_star_payments ADD COLUMN subscription_before_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(subscription_before_json));
ALTER TABLE telegram_star_payments ADD COLUMN subscription_after_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(subscription_after_json));
ALTER TABLE telegram_star_payments ADD COLUMN subscription_reconcile_required INTEGER NOT NULL DEFAULT 0
    CHECK (subscription_reconcile_required IN (0,1));
