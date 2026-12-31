"""Local key expiry note, bound atomically to the current owned credential generation."""
from __future__ import annotations

import hashlib
import hmac
import json


class ScopeKeyLifecycleMixin:
    def _key_lifecycle_identity(self, c, actor: int, plan: str, service_owner: bool, pepper: str):
        cid = self.connection_id
        if cid is None:
            raise PermissionError("key_lifecycle_scope_changed")
        rows = c.execute(
            "SELECT pc.id,pc.playerok_account_id,pc.encrypted_credentials_reference,pc.connection_status "
            "FROM playerok_connections pc JOIN users u ON pc.user_id=u.id "
            "WHERE pc.user_id=? AND u.telegram_id=? AND u.status='active' "
            "AND pc.connection_status<>'disabled'", (self.user_id, actor)).fetchall()
        row = next((r for r in rows if r["id"] == cid), None)
        settings = c.execute("SELECT settings_json FROM user_settings WHERE user_id=?", (self.user_id,)).fetchone()
        selected = json.loads(settings["settings_json"]).get("active_connection_id") if settings else None
        if ((selected is not None and (type(selected) is not int or selected != cid))
                or (selected is None and len(rows) != 1)
                or row is None or row["connection_status"] not in ("active","auth_failed","error")
                or not row["playerok_account_id"] or row["playerok_account_id"] != row["playerok_account_id"].strip()
                or not row["encrypted_credentials_reference"] or not row["encrypted_credentials_reference"].strip()):
            raise PermissionError("key_lifecycle_scope_changed")
        if not service_owner:
            now = self._now()
            grant = c.execute(
                "SELECT plan,enabled_features FROM subscriptions WHERE user_id=? AND status='active' "
                "AND starts_at<=? AND expires_at>? ORDER BY expires_at DESC LIMIT 1",
                (self.user_id, now, now)).fetchone()
            if (grant is None or grant["plan"] != plan
                    or "items_list" not in json.loads(grant["enabled_features"])):
                raise PermissionError("key_lifecycle_scope_changed")
        # Do not store or return the credential ref or key. Namespace-separated
        # keyed digest is a generation identifier, never an authorization token.
        source = json.dumps(["key-lifecycle-v1", self.user_id, cid, row["playerok_account_id"],
                             row["encrypted_credentials_reference"]], separators=(",", ":")).encode()
        generation = hmac.new(pepper.encode(), source, hashlib.sha256).hexdigest()
        return generation, row["connection_status"]

    def _key_lifecycle_data(self, c, generation, status):
        row = c.execute(
            "SELECT generation,revision,mode,expiry_date,recorded_at FROM key_lifecycle_metadata "
            "WHERE user_id=? AND connection_id=?", (self.user_id,self.connection_id)).fetchone()
        if row is None or not hmac.compare_digest(row["generation"],generation):
            return {"generation":generation,"revision":0,"mode":"unknown","expiry_date":None,
                    "recorded_at":None,"connection_status":status}
        return {**dict(row),"connection_status":status}

    def key_lifecycle_read(self, actor: int, plan: str, service_owner: bool, pepper: str) -> dict:
        with self._db.tx(write=False) as c:
            generation,status=self._key_lifecycle_identity(c,actor,plan,service_owner,pepper)
            return self._key_lifecycle_data(c,generation,status)

    def key_lifecycle_set(self, actor: int, plan: str, service_owner: bool, pepper: str, *,
                          generation: str, revision: int, mode: str, expiry_date: str | None) -> dict:
        with self._db.tx() as c:
            actual,status=self._key_lifecycle_identity(c,actor,plan,service_owner,pepper)
            if not hmac.compare_digest(actual,generation):
                raise ValueError("stale_key_generation")
            previous=self._key_lifecycle_data(c,actual,status)
            if previous["revision"] != revision:
                raise ValueError("stale_key_lifecycle")
            if previous["mode"] == mode and previous["expiry_date"] == expiry_date:
                return previous
            now=self._now()
            c.execute(
                "INSERT INTO key_lifecycle_metadata(user_id,connection_id,generation,revision,mode,expiry_date,recorded_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(user_id,connection_id) DO UPDATE SET "
                "generation=excluded.generation,revision=excluded.revision,mode=excluded.mode,"
                "expiry_date=excluded.expiry_date,recorded_at=excluded.recorded_at",
                (self.user_id,self.connection_id,actual,revision+1,mode,expiry_date,now))
            return self._key_lifecycle_data(c,actual,status)
