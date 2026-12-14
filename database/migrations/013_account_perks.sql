-- Пробный период и бонус первой покупки привязаны к Playerok-профилю, а не к Telegram-аккаунту:
-- новый Telegram-аккаунт с тем же профилем Playerok не получает их повторно.
CREATE TABLE playerok_account_perks (
    account_id    TEXT PRIMARY KEY,
    trial_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    trial_at      TEXT,
    bonus_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    bonus_at      TEXT
);
