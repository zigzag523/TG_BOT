-- Dormant internal rule authorization. No enabling or fulfillment in this schema.
CREATE TABLE auto_procurement_rule_versions (
    rule_id TEXT PRIMARY KEY NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    telegram_id INTEGER NOT NULL,
    connection_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version>0),
    request_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    payload_digest TEXT NOT NULL CHECK(length(payload_digest)=64),
    created_at INTEGER NOT NULL,
    UNIQUE(user_id,request_key),
    UNIQUE(user_id,account_id,item_id,version)
);
CREATE TABLE auto_procurement_rule_approvals (
    rule_id TEXT NOT NULL REFERENCES auto_procurement_rule_versions(rule_id),
    role TEXT NOT NULL CHECK(role IN ('seller','owner')),
    actor_telegram_id INTEGER NOT NULL,
    payload_digest TEXT NOT NULL CHECK(length(payload_digest)=64),
    evidence_reference TEXT NOT NULL,
    approved_at INTEGER NOT NULL,
    PRIMARY KEY(rule_id,role)
) WITHOUT ROWID;
CREATE TABLE auto_procurement_rule_slots (
    user_id INTEGER NOT NULL REFERENCES users(id),
    account_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    current_rule_id TEXT NOT NULL REFERENCES auto_procurement_rule_versions(rule_id),
    stopped INTEGER NOT NULL DEFAULT 1 CHECK(stopped=1),
    stopped_at INTEGER NOT NULL,
    stopped_by INTEGER NOT NULL,
    PRIMARY KEY(user_id,account_id,item_id)
) WITHOUT ROWID;
CREATE TRIGGER auto_rule_version_fixed BEFORE UPDATE ON auto_procurement_rule_versions
BEGIN SELECT RAISE(ABORT,'immutable auto rule version'); END;
CREATE TRIGGER auto_rule_version_keep BEFORE DELETE ON auto_procurement_rule_versions
BEGIN SELECT RAISE(ABORT,'immutable auto rule version'); END;
CREATE TRIGGER auto_rule_version_no_replace BEFORE INSERT ON auto_procurement_rule_versions
WHEN EXISTS (SELECT 1 FROM auto_procurement_rule_versions WHERE rule_id=NEW.rule_id
             OR (user_id=NEW.user_id AND request_key=NEW.request_key)
             OR (user_id=NEW.user_id AND account_id=NEW.account_id AND item_id=NEW.item_id AND version=NEW.version))
BEGIN SELECT RAISE(ABORT,'duplicate auto rule version'); END;
CREATE TRIGGER auto_rule_approval_fixed BEFORE UPDATE ON auto_procurement_rule_approvals
BEGIN SELECT RAISE(ABORT,'immutable auto rule approval'); END;
CREATE TRIGGER auto_rule_approval_keep BEFORE DELETE ON auto_procurement_rule_approvals
BEGIN SELECT RAISE(ABORT,'immutable auto rule approval'); END;
CREATE TRIGGER auto_rule_approval_validate BEFORE INSERT ON auto_procurement_rule_approvals
WHEN EXISTS (SELECT 1 FROM auto_procurement_rule_approvals WHERE rule_id=NEW.rule_id AND role=NEW.role)
  OR NOT EXISTS (SELECT 1 FROM auto_procurement_rule_versions v WHERE v.rule_id=NEW.rule_id
                 AND v.payload_digest=NEW.payload_digest
                 AND (NEW.role='owner' OR v.telegram_id=NEW.actor_telegram_id))
BEGIN SELECT RAISE(ABORT,'invalid auto rule approval'); END;
CREATE TRIGGER auto_rule_slot_insert BEFORE INSERT ON auto_procurement_rule_slots
WHEN NOT EXISTS (SELECT 1 FROM auto_procurement_rule_versions r WHERE r.rule_id=NEW.current_rule_id
    AND r.user_id=NEW.user_id AND r.account_id=NEW.account_id AND r.item_id=NEW.item_id)
 OR EXISTS (SELECT 1 FROM auto_procurement_rule_slots s WHERE s.user_id=NEW.user_id AND s.account_id=NEW.account_id AND s.item_id=NEW.item_id)
BEGIN SELECT RAISE(ABORT,'invalid auto slot'); END;
CREATE TRIGGER auto_rule_slot_update BEFORE UPDATE ON auto_procurement_rule_slots
WHEN NEW.user_id<>OLD.user_id OR NEW.account_id<>OLD.account_id OR NEW.item_id<>OLD.item_id
 OR NOT EXISTS (SELECT 1 FROM auto_procurement_rule_versions n JOIN auto_procurement_rule_versions o
    ON o.rule_id=OLD.current_rule_id WHERE n.rule_id=NEW.current_rule_id
    AND n.user_id=NEW.user_id AND n.account_id=NEW.account_id AND n.item_id=NEW.item_id AND n.version>=o.version)
BEGIN SELECT RAISE(ABORT,'invalid auto slot version'); END;
CREATE TRIGGER auto_rule_slot_keep BEFORE DELETE ON auto_procurement_rule_slots
BEGIN SELECT RAISE(ABORT,'immutable auto rule slot'); END;
