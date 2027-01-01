-- No seed, implicit currency or opening credit. A trusted writer is intentionally absent.
CREATE TABLE procurement_accounts (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    currency TEXT NOT NULL CHECK(currency IN ('RUB','USD','EUR')),
    currency_evidence TEXT NOT NULL CHECK(length(trim(currency_evidence)) > 0),
    UNIQUE(user_id, currency)
);

CREATE TABLE procurement_entries (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    currency TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('credit','hold','capture','release')),
    amount_minor INTEGER NOT NULL CHECK(typeof(amount_minor)='integer' AND amount_minor BETWEEN 1 AND 9007199254740991),
    evidence_ref TEXT NOT NULL UNIQUE CHECK(length(trim(evidence_ref)) > 0),
    reservation TEXT,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK((kind='credit' AND reservation IS NULL) OR
          (kind<>'credit' AND reservation IS NOT NULL AND length(trim(reservation))>0)),
    FOREIGN KEY(user_id,currency) REFERENCES procurement_accounts(user_id,currency)
);
CREATE INDEX procurement_entries_owner ON procurement_entries(user_id,id);
CREATE UNIQUE INDEX procurement_single_hold ON procurement_entries(user_id,reservation) WHERE kind='hold';
CREATE UNIQUE INDEX procurement_single_resolution ON procurement_entries(user_id,reservation)
    WHERE kind IN ('capture','release');
