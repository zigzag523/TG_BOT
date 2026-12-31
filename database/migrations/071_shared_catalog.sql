-- Operator fixtures only. No foreign keys to seller accounts or provider connections.
CREATE TABLE shared_mock_sources (
    source TEXT PRIMARY KEY NOT NULL CHECK (source IN ('mock-a', 'mock-b')),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    price_minor INTEGER NOT NULL CHECK (typeof(price_minor) = 'integer' AND price_minor BETWEEN 1 AND 999999999)
);

INSERT INTO shared_mock_sources(source, price_minor) VALUES ('mock-a', 10000), ('mock-b', 10550);
