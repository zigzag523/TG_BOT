-- Normalize UUID buyer identifiers in existing deals and collapse duplicate CRM profiles.
-- normalize_buyer_id is registered on every Database connection by database.engine.
CREATE TEMP TABLE buyer_profile_id_map (
    id INTEGER PRIMARY KEY,
    keeper_id INTEGER NOT NULL,
    normalized_buyer_id TEXT NOT NULL
);

INSERT INTO buyer_profile_id_map(id, keeper_id, normalized_buyer_id)
SELECT p.id,
       (SELECT p2.id
        FROM buyer_profiles AS p2
        WHERE p2.user_id = p.user_id
          AND COALESCE(p2.connection_id, 0) = COALESCE(p.connection_id, 0)
          AND normalize_buyer_id(p2.buyer_id) = normalize_buyer_id(p.buyer_id)
        ORDER BY p2.updated_at DESC, p2.id DESC
        LIMIT 1),
       normalize_buyer_id(p.buyer_id)
FROM buyer_profiles AS p
WHERE normalize_buyer_id(p.buyer_id) IS NOT NULL;

-- Keep the most recently edited profile metadata; retain the earliest creation time.
UPDATE buyer_profiles
SET segment = (
        SELECT source.segment FROM buyer_profiles AS source
        JOIN buyer_profile_id_map AS id_map ON id_map.id = source.id
        WHERE id_map.keeper_id = buyer_profiles.id
        ORDER BY source.updated_at DESC, source.id DESC LIMIT 1
    ),
    tags_json = (
        SELECT source.tags_json FROM buyer_profiles AS source
        JOIN buyer_profile_id_map AS id_map ON id_map.id = source.id
        WHERE id_map.keeper_id = buyer_profiles.id
        ORDER BY source.updated_at DESC, source.id DESC LIMIT 1
    ),
    note = (
        SELECT source.note FROM buyer_profiles AS source
        JOIN buyer_profile_id_map AS id_map ON id_map.id = source.id
        WHERE id_map.keeper_id = buyer_profiles.id
        ORDER BY source.updated_at DESC, source.id DESC LIMIT 1
    ),
    username = (
        SELECT source.username FROM buyer_profiles AS source
        JOIN buyer_profile_id_map AS id_map ON id_map.id = source.id
        WHERE id_map.keeper_id = buyer_profiles.id AND source.username IS NOT NULL
        ORDER BY source.profile_checked_at DESC, source.updated_at DESC, source.id DESC LIMIT 1
    ),
    display_name = (
        SELECT source.display_name FROM buyer_profiles AS source
        JOIN buyer_profile_id_map AS id_map ON id_map.id = source.id
        WHERE id_map.keeper_id = buyer_profiles.id AND source.display_name IS NOT NULL
        ORDER BY source.profile_checked_at DESC, source.updated_at DESC, source.id DESC LIMIT 1
    ),
    profile_checked_at = (
        SELECT MAX(source.profile_checked_at) FROM buyer_profiles AS source
        JOIN buyer_profile_id_map AS id_map ON id_map.id = source.id
        WHERE id_map.keeper_id = buyer_profiles.id
    ),
    created_at = (
        SELECT MIN(source.created_at) FROM buyer_profiles AS source
        JOIN buyer_profile_id_map AS id_map ON id_map.id = source.id
        WHERE id_map.keeper_id = buyer_profiles.id
    ),
    updated_at = (
        SELECT MAX(source.updated_at) FROM buyer_profiles AS source
        JOIN buyer_profile_id_map AS id_map ON id_map.id = source.id
        WHERE id_map.keeper_id = buyer_profiles.id
    )
WHERE id IN (SELECT DISTINCT keeper_id FROM buyer_profile_id_map);

DELETE FROM buyer_profiles
WHERE id IN (
    SELECT id FROM buyer_profile_id_map WHERE id <> keeper_id
);

UPDATE buyer_profiles
SET buyer_id = (
    SELECT normalized_buyer_id FROM buyer_profile_id_map
    WHERE buyer_profile_id_map.id = buyer_profiles.id
)
WHERE id IN (SELECT id FROM buyer_profile_id_map);

UPDATE deals
SET buyer_id = normalize_buyer_id(buyer_id)
WHERE buyer_id IS NOT NULL AND buyer_id <> '';

DROP TABLE buyer_profile_id_map;
