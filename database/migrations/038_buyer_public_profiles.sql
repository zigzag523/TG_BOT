-- Safe public Playerok buyer profile cache, scoped to the seller account.
ALTER TABLE buyer_profiles ADD COLUMN username TEXT;
ALTER TABLE buyer_profiles ADD COLUMN display_name TEXT;
ALTER TABLE buyer_profiles ADD COLUMN profile_checked_at TEXT;
CREATE INDEX idx_buyer_profile_checked
    ON buyer_profiles(user_id, connection_id, profile_checked_at);
