"""Данные одного пользователя `UserScope`: подключения поставщиков и снимки каталогов.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

import hashlib
import json
import re

from core.partner_identity import partner_cache_key


def _rsc_revision(user_id, ref):
    # Only a fingerprint of the opaque secret-store reference goes into SQLite JSON.
    return hashlib.sha256(f"resellcodes:{user_id}:{ref}".encode()).hexdigest()


_BOUND_CACHE_KEYS = {"resellcodes_rest": "_rsc_revision", "foxreload_rest": "_fox_revision"}


def _cache_revision(key, user_id, ref):
    if key == "resellcodes_rest":
        return _rsc_revision(user_id, ref)
    return hashlib.sha256(f"foxreload:{user_id}:{ref}".encode()).hexdigest()


def _check_revision(c, user_id, key, expected_ref):
    if key in _BOUND_CACHE_KEYS and not expected_ref:
        raise ValueError("Нужна версия подключения поставщика.")
    if key.startswith("yupay_v2_"):
        if expected_ref is None:
            raise ValueError("Нужна версия подключения YuPay.")
        key = "yupay_reseller"
    if expected_ref is not None and not c.execute(
        "SELECT 1 FROM plugin_connections WHERE user_id=? AND plugin_key=? AND secret_ref=? AND status='active'",
        (user_id, key, expected_ref),
    ).fetchone():
        raise ValueError("Подключение поставщика изменилось.")


class ScopeProviderMixin:
    """Подключения поставщиков и снимки каталогов."""

    def card_preview_routes(self, item_id, game, version, refs=None):
        key = (self.user_id, self.connection_id, item_id, game)
        with self._db.tx(write=refs is not None) as c:
            if refs is not None:
                c.execute(
                    "INSERT INTO card_preview_routes(user_id,connection_id,item_id,game,version,refs_json) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(user_id,connection_id,item_id,game) DO UPDATE SET "
                    "version=excluded.version,refs_json=excluded.refs_json",
                    (*key, version, json.dumps(refs)),
                )
            row = c.execute(
                "SELECT refs_json FROM card_preview_routes WHERE user_id=? AND connection_id=? "
                "AND item_id=? AND game=? AND version=?", (*key, version),
            ).fetchone()
        return json.loads(row["refs_json"]) if row else []

    def get_plugin_connection(self, plugin_key: str) -> dict | None:
        return self._repo.get_plugin_connection(self.user_id, plugin_key)

    def list_plugin_connections(self) -> list[dict]:
        return self._repo.list_plugin_connections(self.user_id)

    def save_plugin_connection(self, plugin_key: str, secret_ref: str, config_json: str = "{}", *,
                               expected_ref=..., partner_games=None, reauthorize=None) -> dict:
        if partner_games is not None or reauthorize is not None:
            return self._repo.save_plugin_connection(self.user_id, plugin_key, secret_ref, config_json,
                                                     expected_ref=expected_ref, partner_games=partner_games, reauthorize=reauthorize)
        if expected_ref is ...:
            return self._repo.save_plugin_connection(self.user_id, plugin_key, secret_ref, config_json)
        return self._repo.save_plugin_connection(self.user_id, plugin_key, secret_ref, config_json,
                                                 expected_ref=expected_ref)

    def replace_yupay_connection(self, telegram_id, expected_ref, secret_ref, catalog):
        return self._repo.replace_yupay_connection(self.user_id, telegram_id, expected_ref, secret_ref, catalog)

    def delete_yupay_connection(self, telegram_id, expected_ref):
        return self._repo.delete_yupay_connection(self.user_id, telegram_id, expected_ref)

    def delete_plugin_connection(self, plugin_key: str, *, expected_ref=..., partner_games=None, reauthorize=None) -> dict | None:
        if expected_ref is ... and partner_games is None and reauthorize is None:
            return self._repo.delete_plugin_connection(self.user_id, plugin_key)
        return self._repo.delete_plugin_connection(self.user_id, plugin_key,
                                                   expected_ref=expected_ref, partner_games=partner_games, reauthorize=reauthorize)

    def get_provider_catalog_cache(self, provider_key: str) -> dict | None:
        provider_key = str(provider_key).strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{2,40}", provider_key):
            raise ValueError("Некорректный ключ поставщика.")
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT payload_json,sync_status,last_attempt_at,last_success_at,last_error_code "
                "FROM provider_catalog_cache WHERE user_id=? AND provider_key=?",
                (self.user_id, provider_key),
            ).fetchone()
            if provider_key in _BOUND_CACHE_KEYS:
                connection = c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? "
                                       "AND plugin_key=? AND status='active'",
                                       (self.user_id, provider_key)).fetchone()
                if not connection:
                    return None
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if provider_key in _BOUND_CACHE_KEYS:
            if payload.pop(_BOUND_CACHE_KEYS[provider_key], None) != _cache_revision(provider_key, self.user_id, connection["secret_ref"]):
                if row["last_success_at"] or row["sync_status"] != "error":
                    return None
                payload = {}
        return {
            "payload": payload,
            **({"credential_verified": bool(row["last_success_at"])} if provider_key in _BOUND_CACHE_KEYS else {}),
            "sync_status": row["sync_status"],
            "last_attempt_at": row["last_attempt_at"],
            "last_success_at": row["last_success_at"],
            "last_error_code": row["last_error_code"],
        }

    def write_partner_cache_pair(self, connection_key, ref, game, *, payload=None, error=None,
                                 preserve_game=None):
        """Publish/mark the current account's two revision-specific cache rows atomically."""
        if (not re.fullmatch(r"[a-z0-9_]{2,40}", connection_key)
                or not connection_key.endswith(f"_{self.connection_id or 0}")
                or not isinstance(ref, str) or not re.fullmatch("[0-9a-f]{32}", ref)
                or not isinstance(game, str) or not game
                or (payload is None) == (error is None)
                or payload is not None and (not isinstance(payload, dict) or payload.get("game") != game)):
            raise ValueError("invalid_partner_cache")
        latest, selected = partner_cache_key(connection_key, ref), partner_cache_key(connection_key, ref, game)
        now = self._now()
        with self._db.tx() as c:
            _check_revision(c, self.user_id, connection_key, ref)
            if preserve_game is not None:
                # Migrate the legacy single-game row only if it still represents that
                # exact game; preserve original prices and timestamps.
                row = c.execute("SELECT payload_json FROM provider_catalog_cache WHERE user_id=? AND provider_key=?",
                                (self.user_id, latest)).fetchone()
                try:
                    prior = json.loads(row["payload_json"]) if row else {}
                except (TypeError, ValueError):
                    prior = {}
                if isinstance(prior, dict) and prior.get("game") == preserve_game:
                    c.execute("INSERT INTO provider_catalog_cache(user_id,provider_key,payload_json,sync_status,last_attempt_at,"
                              "last_success_at,last_error_code,updated_at) "
                              "SELECT user_id,?,payload_json,sync_status,last_attempt_at,last_success_at,last_error_code,updated_at "
                              "FROM provider_catalog_cache WHERE user_id=? AND provider_key=? "
                              "ON CONFLICT(user_id,provider_key) DO NOTHING",
                              (partner_cache_key(connection_key, ref, preserve_game), self.user_id, latest))
            if payload is not None:
                encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                if len(encoded.encode("utf-8")) > 20 * 1024 * 1024:
                    raise ValueError("Каталог поставщика превышает допустимый размер.")
                for key in (latest, selected):
                    c.execute("INSERT INTO provider_catalog_cache(user_id,provider_key,payload_json,sync_status,last_attempt_at,"
                              "last_success_at,last_error_code,updated_at) VALUES(?,?,?,'ok',?,?,NULL,?) "
                              "ON CONFLICT(user_id,provider_key) DO UPDATE SET payload_json=excluded.payload_json,"
                              "sync_status='ok',last_attempt_at=excluded.last_attempt_at,last_success_at=excluded.last_success_at,"
                              "last_error_code=NULL,updated_at=excluded.updated_at",
                              (self.user_id, key, encoded, now, now, now))
            else:
                safe_code = re.sub(r"[^A-Za-z0-9_.-]", "_", str(error))[:80] or "upstream_error"
                for key in (latest, selected):
                    c.execute("INSERT INTO provider_catalog_cache(user_id,provider_key,payload_json,sync_status,last_attempt_at,"
                              "last_success_at,last_error_code,updated_at) VALUES(?,?,'{}','error',?,NULL,?,?) "
                              "ON CONFLICT(user_id,provider_key) DO UPDATE SET sync_status='error',"
                              "last_attempt_at=excluded.last_attempt_at,last_error_code=excluded.last_error_code,"
                              "updated_at=excluded.updated_at",
                              (self.user_id, key, now, safe_code, now))

    def preserve_provider_catalog_cache(self, source_key: str, destination_key: str, *, game: str) -> None:
        """Copy a legacy game snapshot once without changing its timestamps."""
        if (not re.fullmatch(r"[a-z0-9_]{2,40}", source_key)
                or not re.fullmatch(r"[a-z0-9_]{2,40}", destination_key)):
            raise ValueError("Некорректный ключ поставщика.")
        with self._db.tx() as c:
            row = c.execute(
                "SELECT payload_json FROM provider_catalog_cache WHERE user_id=? AND provider_key=?",
                (self.user_id, source_key),
            ).fetchone()
            try:
                payload = json.loads(row["payload_json"]) if row else {}
            except (TypeError, ValueError):
                return
            if not isinstance(payload, dict) or payload.get("game") != game:
                return
            c.execute(
                "INSERT INTO provider_catalog_cache(user_id,provider_key,payload_json,sync_status,last_attempt_at,"
                "last_success_at,last_error_code,updated_at) "
                "SELECT user_id,?,payload_json,sync_status,last_attempt_at,last_success_at,last_error_code,updated_at "
                "FROM provider_catalog_cache WHERE user_id=? AND provider_key=? "
                "ON CONFLICT(user_id,provider_key) DO NOTHING",
                (destination_key, self.user_id, source_key),
            )

    def save_provider_catalog_cache(self, provider_key: str, payload: dict, *, expected_ref=None) -> dict:
        provider_key = str(provider_key).strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{2,40}", provider_key) or not isinstance(payload, dict):
            raise ValueError("Некорректный снимок каталога.")
        stored = payload
        if provider_key in _BOUND_CACHE_KEYS:
            stored = {**payload, _BOUND_CACHE_KEYS[provider_key]: _cache_revision(provider_key, self.user_id, expected_ref)}
        encoded = json.dumps(stored, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 20 * 1024 * 1024:
            raise ValueError("Каталог поставщика превышает допустимый размер.")
        now = self._now()
        with self._db.tx() as c:
            _check_revision(c, self.user_id, provider_key, expected_ref)
            c.execute(
                "INSERT INTO provider_catalog_cache(user_id,provider_key,payload_json,sync_status,last_attempt_at,"
                "last_success_at,last_error_code,updated_at) VALUES(?,?,?,'ok',?,?,NULL,?) "
                "ON CONFLICT(user_id,provider_key) DO UPDATE SET payload_json=excluded.payload_json,"
                "sync_status='ok',last_attempt_at=excluded.last_attempt_at,last_success_at=excluded.last_success_at,"
                "last_error_code=NULL,updated_at=excluded.updated_at",
                (self.user_id, provider_key, encoded, now, now, now),
            )
        return {"payload": payload, "sync_status": "ok", "last_attempt_at": now,
                "last_success_at": now, "last_error_code": None}

    def mark_provider_catalog_sync_error(self, provider_key: str, error_code: str, *, expected_ref=None) -> dict:
        provider_key = str(provider_key).strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{2,40}", provider_key):
            raise ValueError("Некорректный ключ поставщика.")
        safe_code = re.sub(r"[^A-Za-z0-9_.-]", "_", str(error_code or "upstream_error"))[:80] or "upstream_error"
        now = self._now()
        with self._db.tx() as c:
            _check_revision(c, self.user_id, provider_key, expected_ref)
            c.execute(
                "INSERT INTO provider_catalog_cache(user_id,provider_key,payload_json,sync_status,last_attempt_at,"
                "last_success_at,last_error_code,updated_at) VALUES(?,?, '{}','error',?,NULL,?,?) "
                "ON CONFLICT(user_id,provider_key) DO UPDATE SET sync_status='error',"
                "last_attempt_at=excluded.last_attempt_at,last_error_code=excluded.last_error_code,"
                "updated_at=excluded.updated_at",
                (self.user_id, provider_key, now, safe_code, now),
            )
        return self.get_provider_catalog_cache(provider_key) or {}
