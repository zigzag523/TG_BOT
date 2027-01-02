"""Record an administrator's attestation. No payment initiation or provider calls."""
import re

from database.repositories.scope_procurement import MAX_MINOR, seller_balance


class CreditConflict(Exception):
    pass


def record_manual_credit(perms, actor, data):
    def check_config(*, require_current_owner=True):
        config = perms.config
        if config.manual_procurement_credit is not True or config.mock_mode is not False:
            raise PermissionError("Ручное пополнение отключено.")
        if require_current_owner and config.owner_telegram_id != actor:
            raise PermissionError("Доступ закрыт.")
    check_config(require_current_owner=False)
    admin = perms.require_owner(actor)
    if set(data) != {"seller_telegram_id", "amount_minor", "currency", "payment_id", "attestation"}:
        raise ValueError("invalid_fields")
    seller, amount, payment = data["seller_telegram_id"], data["amount_minor"], data["payment_id"]
    if (type(seller) is not int or not 0 < seller <= MAX_MINOR
            or type(amount) is not int or not 0 < amount <= MAX_MINOR
            or data["currency"] != "RUB" or data["attestation"] != "external_payment_received_and_checked"
            or not isinstance(payment, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,95}", payment)):
        raise ValueError("invalid_attestation")
    evidence = "manual:" + payment
    with perms.repo.db.tx(durable=True) as c:
        # Recheck actual current configuration, not the snapshot before
        # owner authorization or waiting for the durable SQLite write lock.
        check_config()
        if not c.execute("SELECT 1 FROM users WHERE id=? AND telegram_id=? AND status='active'",
                         (admin.id, actor)).fetchone():
            raise PermissionError("Доступ закрыт.")
        # A replay is evidence of an already-recorded external payment, not
        # a fresh credit. Return the immutable result even when the store was
        # disconnected between the initial commit and the HTTP acknowledgement.
        previous = c.execute(
            "SELECT e.id,e.user_id,e.seller_telegram_id,e.amount_minor,e.currency,e.kind,e.attestation,u.telegram_id "
            "FROM procurement_entries e JOIN users u ON u.id=e.user_id WHERE e.evidence_ref=?", (evidence,)).fetchone()
        if previous:
            if tuple(previous)[2:] != (seller, amount, "RUB", "credit", data["attestation"], seller):
                raise CreditConflict
            return dict(status="already_recorded", entry_id=previous["id"])

        target = c.execute(
            "SELECT u.id FROM users u WHERE u.telegram_id=? AND u.status='active' AND EXISTS ("
            "SELECT 1 FROM playerok_connections p WHERE p.user_id=u.id AND p.connection_status='active' "
            "AND length(trim(p.playerok_account_id))>0)", (seller,)).fetchone()
        if target is None:
            raise ValueError("invalid_seller")
        uid = target["id"]

        c.execute("INSERT INTO procurement_accounts(user_id,currency,currency_evidence) VALUES (?,'RUB',?) "
                  "ON CONFLICT(user_id) DO NOTHING", (uid, evidence))
        state = seller_balance(c, uid)
        if state["status"] not in ("ready", "unfunded"):
            raise CreditConflict
        if state["status"] == "ready" and state["available_minor"] + state["reserved_minor"] + amount > MAX_MINOR:
            raise CreditConflict
        check_config()
        entry = c.execute(
            "INSERT INTO procurement_entries(user_id,currency,kind,amount_minor,evidence_ref,"
            "admin_telegram_id,seller_telegram_id,attestation) VALUES (?,'RUB','credit',?,?,?,?,?)",
            (uid, amount, evidence, actor, seller, data["attestation"]))
        return dict(status="recorded", entry_id=entry.lastrowid)
