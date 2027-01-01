from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from database.engine import Database
from plugins.order_journal import OrderJournal, digest


def test_journal(tmp_path):
    path = tmp_path / "journal.db"
    db = Database(path)
    assert "077_provider_order_journal" in db.migrate()
    assert not db.migrate()
    scope = dict(tenant_id="tenant", seller_id="seller", connection_id="conn", provider="bulkepin")
    port = OrderJournal(path, **scope)
    fp = digest(["synthetic-recipient", "sku", "USD", "2.00"])
    entry, won = port.claim("a", fp, "1.20")
    assert won and entry.state == "unknown"
    for key in scope:
        assert OrderJournal(path, **{**scope, key: "other"}).get("a") is None
    assert OrderJournal(path, **scope).claim("a", fp, "1.21") == (entry, False)
    with pytest.raises(ValueError, match="conflict"):
        port.claim("a", digest("other"), "1.20")
    with pytest.raises(sqlite3.IntegrityError):
        with db.tx() as conn:
            conn.execute("UPDATE provider_order_journal SET fingerprint=?", (digest("other"),))
    ack = port.record(entry, "accepted", remote_ref="remote", evidence=digest("receipt"))
    assert port.record(entry, "unknown") == ack
    with pytest.raises(ValueError, match="remote_conflict"):
        port.record(ack, "pending", remote_ref="other")
    unknown = port.record(ack, "unknown")
    assert unknown.remote_ref == "remote" and unknown.evidence == ack.evidence
    artifact = digest("synthetic-code")
    done = port.record(unknown, "delivered", artifact_digest=artifact)
    assert port.record(done, "refunded") == done
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(lambda _: OrderJournal(path, **scope).claim_artifact(done, artifact), range(8))) == 1
    assert port.get("a").claimed
    assert not db.integrity_problems()
    assert b"synthetic-recipient" not in path.read_bytes()
    assert b"synthetic-code" not in path.read_bytes()
