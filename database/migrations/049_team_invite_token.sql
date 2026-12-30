-- One immutable consent token per invitation attempt. Re-inviting the same Telegram ID
-- (owner change or role change) rotates the token, so stale buttons/links are rejected.
ALTER TABLE team_members ADD COLUMN invite_token TEXT;
ALTER TABLE team_members ADD COLUMN invite_version INTEGER NOT NULL DEFAULT 1;

UPDATE team_members
SET invite_token = lower(hex(randomblob(16)))
WHERE consent_status = 'pending' AND invite_token IS NULL;

CREATE UNIQUE INDEX uq_team_members_invite_token
    ON team_members(invite_token)
    WHERE invite_token IS NOT NULL;
