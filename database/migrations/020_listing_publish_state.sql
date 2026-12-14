-- Отдельно храним результат публикации уже созданного черновика.
-- Не расширяем статусы listing_drafts: CREATED остаётся фактом создания,
-- publish_state фиксирует дальнейший отдельный шаг публикации.
ALTER TABLE listing_drafts
    ADD COLUMN publish_state TEXT NOT NULL DEFAULT 'not_requested'
    CHECK (publish_state IN ('not_requested','pending','published','moderation','unavailable','failed','unknown'));
ALTER TABLE listing_drafts ADD COLUMN published_at TEXT;
