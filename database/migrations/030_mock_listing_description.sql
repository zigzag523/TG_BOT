-- Demo listing descriptions allow the Mini App card editor to work in isolated mock mode.
ALTER TABLE mock_playerok_items
ADD COLUMN description TEXT NOT NULL DEFAULT '';
