-- Store immutable identity snapshots on the journal row itself.
ALTER TABLE procurement_entries ADD COLUMN admin_telegram_id INTEGER;
ALTER TABLE procurement_entries ADD COLUMN seller_telegram_id INTEGER;
ALTER TABLE procurement_entries ADD COLUMN attestation TEXT;

CREATE TRIGGER procurement_rub_only BEFORE INSERT ON procurement_accounts
WHEN NEW.currency <> 'RUB'
BEGIN SELECT RAISE(ABORT, 'RUB required'); END;

CREATE TRIGGER procurement_account_fixed BEFORE UPDATE ON procurement_accounts
BEGIN SELECT RAISE(ABORT, 'fixed procurement account'); END;

CREATE TRIGGER procurement_entry_fixed BEFORE UPDATE ON procurement_entries
BEGIN SELECT RAISE(ABORT, 'immutable procurement journal'); END;

CREATE TRIGGER procurement_entry_keep BEFORE DELETE ON procurement_entries
BEGIN SELECT RAISE(ABORT, 'immutable procurement journal'); END;

-- INSERT OR REPLACE can bypass DELETE triggers when recursive_triggers is off.
CREATE TRIGGER procurement_entry_no_replace BEFORE INSERT ON procurement_entries
WHEN EXISTS (SELECT 1 FROM procurement_entries WHERE id=NEW.id OR evidence_ref=NEW.evidence_ref)
  OR (NEW.reservation IS NOT NULL AND EXISTS (
      SELECT 1 FROM procurement_entries WHERE user_id=NEW.user_id AND reservation=NEW.reservation
      AND (kind='hold')=(NEW.kind='hold')))
BEGIN SELECT RAISE(ABORT, 'duplicate procurement entry'); END;

CREATE TRIGGER procurement_manual_provenance BEFORE INSERT ON procurement_entries
WHEN NEW.evidence_ref GLOB 'manual:*' AND (
    NEW.kind <> 'credit' OR NEW.currency <> 'RUB'
    OR NEW.attestation IS NOT 'external_payment_received_and_checked'
    OR NEW.admin_telegram_id IS NULL OR NEW.seller_telegram_id IS NULL
    OR NOT EXISTS (SELECT 1 FROM users WHERE id=NEW.user_id AND telegram_id=NEW.seller_telegram_id AND status='active')
    OR NOT EXISTS (SELECT 1 FROM users WHERE telegram_id=NEW.admin_telegram_id AND status='active'))
BEGIN SELECT RAISE(ABORT, 'invalid manual credit'); END;
