-- Verified historical Playerok OUT transaction fees. NULL means unverified.
ALTER TABLE deals ADD COLUMN transaction_fee REAL CHECK(transaction_fee IS NULL OR transaction_fee >= 0);
-- Force exactly one full read-only history reconciliation after upgrade.
-- Retain all other per-account settings and every existing deal/cost.
UPDATE user_settings
SET settings_json = json_remove(settings_json, '$.sales_sync', '$.sales_sync_cursor', '$.sales_sync_scanned');
UPDATE user_settings
SET settings_json = json_set(settings_json, '$.accounts', json((
    SELECT json_group_object(key, json_remove(value, '$.sales_sync', '$.sales_sync_cursor', '$.sales_sync_scanned'))
    FROM json_each(user_settings.settings_json, '$.accounts')
)))
WHERE json_type(settings_json, '$.accounts') = 'object';
