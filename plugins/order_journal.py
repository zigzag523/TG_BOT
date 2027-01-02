"""Durable submission fence. Pass stable server-side scope IDs, never credentials.

Only the winner of claim may submit. All other paths reconcile by read, even
after a crash between commit and transmission. No time-based claim release.

Adapter contract for YuPay, G2Bulk and BulkEpin:
* Construct one scope per stable tenant, seller, connection and provider.
  Use a globally unique merchant order ID. Rotating a key must preserve scope.
* digest the approved selection, original cap, currency, quantity, exact
  recipient fields and order ID. Never include passwords or API material.
* get before preflight, claim after validation. Send only when won=True.
* record a verified response with the remote ID and immutable evidence digest.
  For ambiguity leave unknown. Reconcile with authenticated reads only and
  validate the original fingerprint and evidence before accepting a final.
* Only verified delivered artifacts get a digest. claim_artifact must win
  before release. A crash after claim requires manual handling.

"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import sqlite3

from .order_contracts import amount, require, token
from core.restore_quarantine import RestoreQuarantined, assert_no_sidecar, assert_unquarantined


def digest(value) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class Entry:
    scope: tuple[str, str, str, str]
    order_id: str
    fingerprint: str
    price_cap: str
    state: str
    remote_ref: str | None
    evidence: str | None
    artifact_digest: str | None
    claimed: bool
    revision: int

    @property
    def final(self):
        return self.state in ("delivered", "refunded", "declined")


_KEY = "tenant_id=? AND seller_id=? AND connection_id=? AND provider=? AND order_id=?"


def _hash(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


class OrderJournal:
    def __init__(self, path, *, tenant_id: str, seller_id: str, connection_id: str, provider: str):
        self.path = path
        self.scope = tenant_id, seller_id, connection_id, provider
        require(all(token(part) for part in self.scope), "invalid_scope")

    @contextmanager
    def _tx(self, *, write=False):
        # Separate connection per transaction. Never hold this lock across I/O
        # with a provider. FULL also syncs a WAL commit before exposing a claim.
        if write:
            assert_no_sidecar(self.path)
        with closing(sqlite3.connect(self.path, timeout=30, isolation_level=None)) as db:
            if write:
                assert_unquarantined(self.path, db)
            else:
                try:
                    assert_unquarantined(self.path, db)
                except RestoreQuarantined:
                    db.execute("PRAGMA query_only=ON")
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    def _get(self, db, order_id):
        row = db.execute("SELECT * FROM provider_order_journal WHERE " + _KEY,
                         (*self.scope, order_id)).fetchone()
        if row is None:
            return None
        return Entry(self.scope, order_id, row["fingerprint"], row["price_cap"], row["state"],
                     row["remote_ref"], row["evidence"], row["artifact_digest"],
                     row["claimed_at"] is not None, row["revision"])

    def get(self, order_id: str) -> Entry | None:
        require(token(order_id))
        with self._tx() as db:
            return self._get(db, order_id)

    def claim(self, order_id: str, fingerprint: str, price_cap: str) -> tuple[Entry, bool]:
        require(token(order_id) and _hash(fingerprint) and type(price_cap) is str and amount(price_cap))
        with self._tx(write=True) as db:
            prior = self._get(db, order_id)
            if prior:
                require(prior.fingerprint == fingerprint, "operation_conflict")
                return prior, False
            db.execute("""INSERT INTO provider_order_journal
                       (tenant_id,seller_id,connection_id,provider,order_id,fingerprint,price_cap)
                       VALUES (?,?,?,?,?,?,?)""", (*self.scope, order_id, fingerprint, price_cap))
            return self._get(db, order_id), True

    def record(self, entry: Entry, state: str, *, remote_ref=None, evidence=None,
               artifact_digest=None) -> Entry:
        """Persist validated provider evidence. A stale reader cannot overwrite a newer result."""
        require(entry.scope == self.scope and state in (
            "unknown", "accepted", "pending", "delivered", "refunded", "declined"))
        require(remote_ref is None or token(remote_ref))
        require(evidence is None or _hash(evidence))
        require(artifact_digest is None or state == "delivered" and _hash(artifact_digest))
        with self._tx(write=True) as db:
            current = self._get(db, entry.order_id)
            require(current and current.fingerprint == entry.fingerprint, "operation_conflict")
            if current.final or current.revision != entry.revision:
                return current
            require(current.remote_ref in (None, remote_ref) or remote_ref is None, "remote_conflict")
            require(current.evidence in (None, evidence) or evidence is None, "evidence_conflict")
            require(state in ("unknown", "declined") or (remote_ref or current.remote_ref),
                    "missing_reference")
            if state == "unknown" and current.state == "unknown" and not remote_ref and not evidence:
                return current
            db.execute("""UPDATE provider_order_journal SET state=?,remote_ref=COALESCE(remote_ref,?),
                       evidence=COALESCE(evidence,?),artifact_digest=?,revision=revision+1,
                       updated_at=CURRENT_TIMESTAMP WHERE """ + _KEY,
                       (state, remote_ref, evidence, artifact_digest, *self.scope, entry.order_id))
            return self._get(db, entry.order_id)

    def claim_artifact(self, entry: Entry, artifact_digest: str) -> bool:
        """Commit at-most-once release before returning control to the adapter."""
        require(entry.scope == self.scope and _hash(artifact_digest))
        with self._tx(write=True) as db:
            changed = db.execute("""UPDATE provider_order_journal SET claimed_at=CURRENT_TIMESTAMP,
                updated_at=CURRENT_TIMESTAMP,revision=revision+1 WHERE """ + _KEY + """
                AND fingerprint=? AND state='delivered' AND artifact_digest=? AND claimed_at IS NULL""",
                (*self.scope, entry.order_id, entry.fingerprint, artifact_digest))
            return changed.rowcount == 1
