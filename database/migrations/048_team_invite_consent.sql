-- Team access requires explicit consent from the invited Telegram account.
-- Legacy rows (created before consent existed) become pending invitations and do not
-- grant access until the invited user accepts from their own Telegram account.
ALTER TABLE team_members
    ADD COLUMN consent_status TEXT NOT NULL DEFAULT 'pending'
    CHECK (consent_status IN ('pending', 'accepted', 'declined'));
ALTER TABLE team_members
    ADD COLUMN accepted_at TEXT;

CREATE INDEX idx_team_members_member_status
    ON team_members(member_telegram_id, consent_status);
