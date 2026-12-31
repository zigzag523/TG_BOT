-- Old indicative prices were never executable. Require explicit re-publication.
ALTER TABLE shared_mock_sources ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;
UPDATE shared_mock_sources SET enabled = 0,
    price_minor = CASE WHEN source='mock-a' AND price_minor=10000 THEN 110
                       WHEN source='mock-b' AND price_minor=10550 THEN 100 ELSE price_minor END;
