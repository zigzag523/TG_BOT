ALTER TABLE telegram_star_payments ADD COLUMN refund_status TEXT NOT NULL DEFAULT 'none'
    CHECK(refund_status IN ('none','started','refunded','unknown'));
ALTER TABLE telegram_star_payments ADD COLUMN refunded_at TEXT;
CREATE INDEX IF NOT EXISTS idx_star_payments_refund ON telegram_star_payments(refund_status, paid_at);
