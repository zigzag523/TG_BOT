-- Explicit seller consent/request, immutable exact listing + selected voucher.
-- Owner may later confirm the identity only; neither table enables procurement.
CREATE TABLE auto_procurement_mapping_requests (
    request_id TEXT PRIMARY KEY NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    telegram_id INTEGER NOT NULL,
    connection_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL CHECK(length(request_digest)=64),
    payload_json TEXT NOT NULL,
    payload_digest TEXT NOT NULL CHECK(length(payload_digest)=64),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL CHECK(expires_at>created_at),
    UNIQUE(user_id,request_key)
);
CREATE INDEX auto_mapping_request_seller ON auto_procurement_mapping_requests(user_id,created_at DESC,request_id);
CREATE INDEX auto_mapping_request_queue ON auto_procurement_mapping_requests(created_at DESC,request_id);
CREATE TABLE auto_procurement_mapping_decisions (
    request_id TEXT PRIMARY KEY NOT NULL REFERENCES auto_procurement_mapping_requests(request_id),
    actor_telegram_id INTEGER NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('approved','declined','withdrawn')),
    mapping_id TEXT REFERENCES auto_procurement_identity_mappings(mapping_id),
    decision_digest TEXT NOT NULL CHECK(length(decision_digest)=64),
    decided_at INTEGER NOT NULL,
    CHECK((decision='approved' AND mapping_id IS NOT NULL) OR
          (decision IN ('declined','withdrawn') AND mapping_id IS NULL))
);
CREATE TRIGGER auto_mapping_request_fixed BEFORE UPDATE ON auto_procurement_mapping_requests
BEGIN SELECT RAISE(ABORT,'immutable mapping request'); END;
CREATE TRIGGER auto_mapping_request_keep BEFORE DELETE ON auto_procurement_mapping_requests
BEGIN SELECT RAISE(ABORT,'immutable mapping request'); END;
CREATE TRIGGER auto_mapping_request_no_replace BEFORE INSERT ON auto_procurement_mapping_requests
WHEN EXISTS(SELECT 1 FROM auto_procurement_mapping_requests WHERE request_id=NEW.request_id
OR (user_id=NEW.user_id AND request_key=NEW.request_key))
BEGIN SELECT RAISE(ABORT,'mapping request exists'); END;
CREATE TRIGGER auto_mapping_decision_fixed BEFORE UPDATE ON auto_procurement_mapping_decisions
BEGIN SELECT RAISE(ABORT,'immutable mapping decision'); END;
CREATE TRIGGER auto_mapping_decision_keep BEFORE DELETE ON auto_procurement_mapping_decisions
BEGIN SELECT RAISE(ABORT,'immutable mapping decision'); END;
CREATE TRIGGER auto_mapping_decision_no_replace BEFORE INSERT ON auto_procurement_mapping_decisions
WHEN EXISTS(SELECT 1 FROM auto_procurement_mapping_decisions WHERE request_id=NEW.request_id)
BEGIN SELECT RAISE(ABORT,'mapping decision exists'); END;
