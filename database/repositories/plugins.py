"""Системные операции `Repository`: внешние плагины, Kosell-маппинги и журнал операций.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

import json
import re

from core.identifiers import is_uuid
from core.partner_identity import partner_cache_key
from ..fulfillment_fence import procurement_exists_for_connection


class RepositoryPluginsMixin:
    """Внешние плагины, Kosell-маппинги и журнал операций."""

    def save_plugin_connection(self, user_id: int, plugin_key: str, secret_ref: str,
                               config_json: str = "{}", *, expected_ref=..., partner_games=None, reauthorize=None) -> dict:
        plugin_key = str(plugin_key).strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{2,40}", plugin_key):
            raise ValueError("Некорректный ключ плагина.")
        if not re.fullmatch(r"[0-9a-f]{32}", str(secret_ref)):
            raise ValueError("Некорректная ссылка на секрет.")
        data = json.loads(config_json or "{}")
        if not isinstance(data, dict) or len(config_json.encode("utf-8")) > 4096:
            raise ValueError("Некорректные настройки плагина.")
        now = self.now_iso()
        with self.db.tx() as c:
            if reauthorize is not None:
                reauthorize()
            if expected_ref is not ...:
                current = c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key=?",
                                    (int(user_id), plugin_key)).fetchone()
                if (current["secret_ref"] if current else None) != expected_ref:
                    raise ValueError("connection_changed")
            if partner_games is not None:
                self._purge_partner_revision(c, user_id, plugin_key, expected_ref, partner_games)
            if plugin_key in {"resellcodes_rest", "foxreload_rest"}:
                c.execute("DELETE FROM provider_catalog_cache WHERE user_id=? AND provider_key=?",
                          (int(user_id), plugin_key))
            if plugin_key == "yupay_reseller":
                c.execute("DELETE FROM provider_catalog_cache WHERE user_id=? AND (provider_key='yupay_reseller' OR provider_key GLOB 'yupay_v2_*')", (int(user_id),))
            c.execute("INSERT INTO plugin_connections(user_id,plugin_key,secret_ref,config_json,status,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?) ON CONFLICT(user_id,plugin_key) DO UPDATE SET "
                      "secret_ref=excluded.secret_ref,config_json=excluded.config_json,status='active',updated_at=excluded.updated_at",
                      (int(user_id), plugin_key, str(secret_ref), json.dumps(data, separators=(",", ":")), "active", now, now))
            row = c.execute("SELECT id,user_id,plugin_key,config_json,status,created_at,updated_at FROM plugin_connections "
                            "WHERE user_id=? AND plugin_key=?", (int(user_id), plugin_key)).fetchone()
            return dict(row)

    def replace_yupay_connection(self, user_id: int, telegram_id: int, expected_ref: str | None,
                                 secret_ref: str, catalog: dict) -> dict:
        """Atomically replace a seller's own key and publish only its verified V1 snapshot."""
        if not re.fullmatch(r"[0-9a-f]{32}", str(secret_ref)) or not isinstance(catalog, dict):
            raise ValueError("invalid_yupay_connection")
        catalog = {**catalog, "credential_bound": True}
        encoded = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 20 * 1024 * 1024:
            raise ValueError("Каталог поставщика превышает допустимый размер.")
        now = self.now_iso()
        with self.db.tx() as c:
            if not c.execute("SELECT 1 FROM users WHERE id=? AND telegram_id=? AND status='active'",
                             (int(user_id), int(telegram_id))).fetchone():
                raise ValueError("owner_changed")
            row = c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key='yupay_reseller'",
                            (int(user_id),)).fetchone()
            if (row["secret_ref"] if row else None) != expected_ref:
                raise ValueError("connection_changed")
            c.execute("DELETE FROM provider_catalog_cache WHERE user_id=? AND "
                      "(provider_key='yupay_reseller' OR provider_key GLOB 'yupay_v2_*')", (int(user_id),))
            c.execute("INSERT INTO plugin_connections(user_id,plugin_key,secret_ref,config_json,status,created_at,updated_at) "
                      "VALUES(?,'yupay_reseller',?,'{}','active',?,?) ON CONFLICT(user_id,plugin_key) DO UPDATE SET "
                      "secret_ref=excluded.secret_ref,config_json=excluded.config_json,status='active',updated_at=excluded.updated_at",
                      (int(user_id), secret_ref, now, now))
            c.execute("INSERT INTO provider_catalog_cache(user_id,provider_key,payload_json,sync_status,last_attempt_at,"
                      "last_success_at,last_error_code,updated_at) VALUES(?,'yupay_reseller',?,'ok',?,?,NULL,?)",
                      (int(user_id), encoded, now, now, now))
        return {"payload": catalog, "sync_status": "ok", "last_attempt_at": now,
                "last_success_at": now, "last_error_code": None}

    def delete_yupay_connection(self, user_id: int, telegram_id: int, expected_ref: str | None) -> dict | None:
        """Seller-only deletion; don't remove a key that was replaced by another request."""
        with self.db.tx() as c:
            if not c.execute("SELECT 1 FROM users WHERE id=? AND telegram_id=? AND status='active'",
                             (int(user_id), int(telegram_id))).fetchone():
                raise ValueError("owner_changed")
            row = c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key='yupay_reseller'",
                            (int(user_id),)).fetchone()
            if (row["secret_ref"] if row else None) != expected_ref:
                raise ValueError("connection_changed")
            if not row:
                return None
            c.execute("DELETE FROM plugin_connections WHERE user_id=? AND plugin_key='yupay_reseller'", (int(user_id),))
            c.execute("DELETE FROM provider_catalog_cache WHERE user_id=? AND "
                      "(provider_key='yupay_reseller' OR provider_key GLOB 'yupay_v2_*')", (int(user_id),))
            return {"secret_ref": str(row["secret_ref"])}

    def get_plugin_connection(self, user_id: int, plugin_key: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT id,user_id,plugin_key,secret_ref,config_json,status,created_at,updated_at "
                            "FROM plugin_connections WHERE user_id=? AND plugin_key=?", (int(user_id), str(plugin_key))).fetchone()
            return dict(row) if row else None

    def list_plugin_connections(self, user_id: int) -> list[dict]:
        with self.db.tx(write=False) as c:
            rows = c.execute("SELECT id,user_id,plugin_key,config_json,status,created_at,updated_at "
                             "FROM plugin_connections WHERE user_id=? ORDER BY plugin_key", (int(user_id),)).fetchall()
            return [dict(row) for row in rows]

    @staticmethod
    def _purge_partner_revision(c, user_id, plugin_key, expected_ref, games):
        if expected_ref is ...:
            raise ValueError("Нужна версия подключения поставщика.")
        if expected_ref is None:
            return
        keys = [partner_cache_key(plugin_key, expected_ref, game) for game in (None, *games)]
        c.executemany("DELETE FROM provider_catalog_cache WHERE user_id=? AND provider_key=?",
                      [(int(user_id), key) for key in keys])

    def delete_plugin_connection(self, user_id: int, plugin_key: str, *, expected_ref=..., partner_games=None, reauthorize=None) -> dict | None:
        with self.db.tx() as c:
            if reauthorize is not None:
                reauthorize()
            row = c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key=?",
                            (int(user_id), str(plugin_key))).fetchone()
            if expected_ref is not ... and (row["secret_ref"] if row else None) != expected_ref:
                raise ValueError("connection_changed")
            if row is None:
                return None
            if partner_games is not None:
                self._purge_partner_revision(c, user_id, plugin_key, expected_ref, partner_games)
            if plugin_key in {"resellcodes_rest", "foxreload_rest"}:
                c.execute("DELETE FROM provider_catalog_cache WHERE user_id=? AND provider_key=?",
                          (int(user_id), plugin_key))
            if plugin_key == "yupay_reseller":
                c.execute("DELETE FROM provider_catalog_cache WHERE user_id=? AND (provider_key='yupay_reseller' OR provider_key GLOB 'yupay_v2_*')", (int(user_id),))
            c.execute("DELETE FROM plugin_connections WHERE user_id=? AND plugin_key=?", (int(user_id), str(plugin_key)))
            return {"secret_ref": str(row["secret_ref"])}

    def save_kosell_mapping(self, user_id: int, connection_id: int, playerok_item_id: str,
                             kosell_product_id: int, duration_hours: int, currency: str) -> dict:
        item_id = str(playerok_item_id).strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            raise ValueError("Некорректный ID объявления Playerok.")
        if int(kosell_product_id) <= 0 or not 1 <= int(duration_hours) <= 720 or currency not in {"RUB", "USD"}:
            raise ValueError("Некорректные параметры KOSell mapping.")
        now = self.now_iso()
        with self.db.tx() as c:
            owned = c.execute("SELECT id FROM playerok_connections WHERE id=? AND user_id=? AND connection_status<>'disabled'",
                              (int(connection_id), int(user_id))).fetchone()
            if owned is None:
                raise ValueError("Playerok connection does not belong to this user.")
            c.execute("INSERT INTO kosell_listing_mappings(user_id,connection_id,playerok_item_id,kosell_product_id,duration_hours,currency,enabled,created_at,updated_at) " 
                      "VALUES(?,?,?,?,?,?,1,?,?) ON CONFLICT(user_id,connection_id,playerok_item_id) DO UPDATE SET "
                      "kosell_product_id=excluded.kosell_product_id,duration_hours=excluded.duration_hours,currency=excluded.currency,enabled=1,updated_at=excluded.updated_at",
                      (int(user_id), int(connection_id), item_id, int(kosell_product_id), int(duration_hours), currency, now, now))
            row = c.execute("SELECT id,playerok_item_id,kosell_product_id,duration_hours,currency,enabled,created_at,updated_at "
                            "FROM kosell_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                            (int(user_id), int(connection_id), item_id)).fetchone()
            return dict(row)

    def get_kosell_mapping(self, user_id: int, connection_id: int, playerok_item_id: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT id,playerok_item_id,kosell_product_id,duration_hours,currency,enabled,created_at,updated_at "
                            "FROM kosell_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                            (int(user_id), int(connection_id), str(playerok_item_id))).fetchone()
            return dict(row) if row else None

    def list_kosell_mappings(self, user_id: int, connection_id: int) -> list[dict]:
        with self.db.tx(write=False) as c:
            rows = c.execute("SELECT id,playerok_item_id,kosell_product_id,duration_hours,currency,enabled,created_at,updated_at "
                             "FROM kosell_listing_mappings WHERE user_id=? AND connection_id=? ORDER BY id DESC",
                             (int(user_id), int(connection_id))).fetchall()
            return [dict(row) for row in rows]

    def delete_kosell_mapping(self, user_id: int, connection_id: int, playerok_item_id: str) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM kosell_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                             (int(user_id), int(connection_id), str(playerok_item_id))).rowcount == 1

    def begin_kosell_fulfillment(self, user_id: int, connection_id: int, deal_id: str, item_id: str,
                                 chat_id: str, buyer_id: str | None, mapping: dict, operation_key: str) -> tuple[dict, bool]:
        now = self.now_iso()
        with self.db.tx(durable=True) as c:
            if procurement_exists_for_connection(c,user_id,connection_id,str(deal_id)):
                raise ValueError("Сделка уже закреплена за закупкой.")
            row = c.execute("SELECT * FROM kosell_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            if row:
                return dict(row), False
            c.execute("INSERT INTO kosell_fulfillments(user_id,connection_id,playerok_deal_id,playerok_item_id,chat_id,buyer_id,"
                      "kosell_product_id,duration_hours,currency,operation_key,status,error_code,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,'started','',?,?)",
                      (int(user_id), int(connection_id), str(deal_id), str(item_id), str(chat_id),
                       str(buyer_id) if buyer_id is not None else None, int(mapping["kosell_product_id"]),
                       int(mapping["duration_hours"]), str(mapping["currency"]), str(operation_key), now, now))
            row = c.execute("SELECT * FROM kosell_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            return dict(row), True

    def update_kosell_fulfillment(self, user_id: int, connection_id: int, deal_id: str, status: str,
                                 rental_uid: str | None = None, error_code: str = "") -> bool:
        allowed = {"started", "rented", "waiting", "sending", "sent", "failed", "unknown"}
        if status not in allowed:
            raise ValueError("Некорректный статус KOSell fulfillment.")
        safe_error = re.sub(r"[^A-Za-z0-9_.-]", "_", str(error_code))[:80]
        with self.db.tx(durable=True) as c:
            return c.execute("UPDATE kosell_fulfillments SET status=?,rental_uid=COALESCE(?,rental_uid),error_code=?,updated_at=? "
                             "WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                             (status, rental_uid, safe_error, self.now_iso(), int(user_id), int(connection_id), str(deal_id))).rowcount == 1

    def claim_kosell_fulfillment_send(self, user_id: int, connection_id: int, deal_id: str,
                                      rental_uid: str) -> bool:
        """Atomically allow only one worker to send credentials for a paid deal."""
        with self.db.tx(durable=True) as c:
            return c.execute(
                "UPDATE kosell_fulfillments SET status='sending',rental_uid=COALESCE(?,rental_uid),updated_at=? "
                "WHERE user_id=? AND connection_id=? AND playerok_deal_id=? AND status IN ('rented','waiting')",
                (str(rental_uid), self.now_iso(), int(user_id), int(connection_id), str(deal_id)),
            ).rowcount == 1

    def get_kosell_fulfillment(self, user_id: int, connection_id: int, deal_id: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT * FROM kosell_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            return dict(row) if row else None

    def list_kosell_fulfillments(self, user_id: int, connection_id: int, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit), 100))
        with self.db.tx(write=False) as c:
            rows = c.execute("SELECT playerok_deal_id,playerok_item_id,kosell_product_id,duration_hours,currency,rental_uid,status,error_code,created_at,updated_at "
                             "FROM kosell_fulfillments WHERE user_id=? AND connection_id=? ORDER BY id DESC LIMIT ?",
                             (int(user_id), int(connection_id), limit)).fetchall()
            return [dict(row) for row in rows]

    def save_kosell_offline_mapping(self, user_id: int, connection_id: int, playerok_item_id: str,
                                    kosell_product_id: int) -> dict:
        item_id = str(playerok_item_id).strip()
        if not item_id or len(item_id) > 128 or any(ch.isspace() for ch in item_id):
            raise ValueError("Некорректный ID объявления Playerok.")
        if int(kosell_product_id) <= 0:
            raise ValueError("Некорректный ID игры KOSell Offline.")
        now = self.now_iso()
        with self.db.tx() as c:
            owned = c.execute("SELECT id FROM playerok_connections WHERE id=? AND user_id=? AND connection_status<>'disabled'",
                              (int(connection_id), int(user_id))).fetchone()
            if owned is None:
                raise ValueError("Playerok connection does not belong to this user.")
            c.execute("INSERT INTO kosell_offline_listing_mappings(user_id,connection_id,playerok_item_id,kosell_product_id,enabled,created_at,updated_at) "
                      "VALUES(?,?,?,?,1,?,?) ON CONFLICT(user_id,connection_id,playerok_item_id) DO UPDATE SET "
                      "kosell_product_id=excluded.kosell_product_id,enabled=1,updated_at=excluded.updated_at",
                      (int(user_id), int(connection_id), item_id, int(kosell_product_id), now, now))
            row = c.execute("SELECT id,playerok_item_id,kosell_product_id,enabled,created_at,updated_at "
                            "FROM kosell_offline_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                            (int(user_id), int(connection_id), item_id)).fetchone()
            return dict(row)

    def get_kosell_offline_mapping(self, user_id: int, connection_id: int, playerok_item_id: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT id,playerok_item_id,kosell_product_id,enabled,created_at,updated_at "
                            "FROM kosell_offline_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                            (int(user_id), int(connection_id), str(playerok_item_id))).fetchone()
            return dict(row) if row else None

    def list_kosell_offline_mappings(self, user_id: int, connection_id: int) -> list[dict]:
        with self.db.tx(write=False) as c:
            rows = c.execute("SELECT id,playerok_item_id,kosell_product_id,enabled,created_at,updated_at "
                             "FROM kosell_offline_listing_mappings WHERE user_id=? AND connection_id=? ORDER BY id DESC",
                             (int(user_id), int(connection_id))).fetchall()
            return [dict(row) for row in rows]

    def delete_kosell_offline_mapping(self, user_id: int, connection_id: int, playerok_item_id: str) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM kosell_offline_listing_mappings WHERE user_id=? AND connection_id=? AND playerok_item_id=?",
                             (int(user_id), int(connection_id), str(playerok_item_id))).rowcount == 1

    def begin_kosell_offline_fulfillment(self, user_id: int, connection_id: int, deal_id: str,
                                         item_id: str, chat_id: str, buyer_ref: str,
                                         mapping: dict, operation_key: str) -> tuple[dict, bool]:
        now = self.now_iso()
        with self.db.tx(durable=True) as c:
            if procurement_exists_for_connection(c,user_id,connection_id,str(deal_id)):
                raise ValueError("Сделка уже закреплена за закупкой.")
            row = c.execute("SELECT * FROM kosell_offline_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            if row:
                return dict(row), False
            c.execute("INSERT INTO kosell_offline_fulfillments(user_id,connection_id,playerok_deal_id,playerok_item_id,chat_id,buyer_ref,"
                      "kosell_product_id,operation_key,status,error_code,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?, 'started','',?,?)",
                      (int(user_id), int(connection_id), str(deal_id), str(item_id), str(chat_id), str(buyer_ref),
                       int(mapping["kosell_product_id"]), str(operation_key), now, now))
            row = c.execute("SELECT * FROM kosell_offline_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            return dict(row), True

    def update_kosell_offline_fulfillment(self, user_id: int, connection_id: int, deal_id: str, status: str,
                                          issue_id: int | None = None, error_code: str = "") -> bool:
        allowed = {"started", "issued", "waiting", "sending", "sent", "failed", "unknown"}
        if status not in allowed:
            raise ValueError("Некорректный статус KOSell Offline fulfillment.")
        safe_error = re.sub(r"[^A-Za-z0-9_.-]", "_", str(error_code))[:80]
        with self.db.tx(durable=True) as c:
            return c.execute("UPDATE kosell_offline_fulfillments SET status=?,issue_id=COALESCE(?,issue_id),error_code=?,updated_at=? "
                             "WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                             (status, issue_id, safe_error, self.now_iso(), int(user_id), int(connection_id), str(deal_id))).rowcount == 1

    def claim_kosell_offline_fulfillment_send(self, user_id: int, connection_id: int, deal_id: str,
                                              issue_id: int) -> bool:
        with self.db.tx(durable=True) as c:
            return c.execute(
                "UPDATE kosell_offline_fulfillments SET status='sending',issue_id=COALESCE(?,issue_id),updated_at=? "
                "WHERE user_id=? AND connection_id=? AND playerok_deal_id=? AND status IN ('issued','waiting')",
                (int(issue_id), self.now_iso(), int(user_id), int(connection_id), str(deal_id)),
            ).rowcount == 1

    def get_kosell_offline_fulfillment(self, user_id: int, connection_id: int, deal_id: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT * FROM kosell_offline_fulfillments WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                            (int(user_id), int(connection_id), str(deal_id))).fetchone()
            return dict(row) if row else None

    def list_kosell_offline_fulfillments(self, user_id: int, connection_id: int, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit), 100))
        with self.db.tx(write=False) as c:
            rows = c.execute("SELECT playerok_deal_id,playerok_item_id,kosell_product_id,buyer_ref,issue_id,status,error_code,created_at,updated_at "
                             "FROM kosell_offline_fulfillments WHERE user_id=? AND connection_id=? ORDER BY id DESC LIMIT ?",
                             (int(user_id), int(connection_id), limit)).fetchall()
            return [dict(row) for row in rows]

    def begin_plugin_operation(self, user_id: int, plugin_key: str, operation_key: str, action: str) -> tuple[dict, bool]:
        if not is_uuid(str(operation_key)):
            raise ValueError("operation_key должен быть UUID.")
        now = self.now_iso()
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM plugin_operations WHERE user_id=? AND plugin_key=? AND operation_key=?",
                            (int(user_id), str(plugin_key), str(operation_key))).fetchone()
            if row:
                if row["action"] != str(action):
                    raise ValueError("Idempotency key уже использован для другого действия.")
                return dict(row), False
            c.execute("INSERT INTO plugin_operations(user_id,plugin_key,operation_key,action,status,result_json,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?)", (int(user_id), str(plugin_key), str(operation_key), str(action),
                                                  "started", "{}", now, now))
            row = c.execute("SELECT * FROM plugin_operations WHERE user_id=? AND plugin_key=? AND operation_key=?",
                            (int(user_id), str(plugin_key), str(operation_key))).fetchone()
            return dict(row), True

    def get_latest_plugin_operation(self, user_id: int, plugin_key: str, action: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT operation_key,action,status,result_json,created_at,updated_at FROM plugin_operations "
                            "WHERE user_id=? AND plugin_key=? AND action=? ORDER BY id DESC LIMIT 1",
                            (int(user_id), str(plugin_key), str(action))).fetchone()
            return dict(row) if row else None

    def get_plugin_operation(self, user_id: int, plugin_key: str, operation_key: str) -> dict | None:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT * FROM plugin_operations WHERE user_id=? AND plugin_key=? AND operation_key=?",
                            (int(user_id), str(plugin_key), str(operation_key))).fetchone()
            return dict(row) if row else None

    def finish_plugin_operation(self, user_id: int, plugin_key: str, operation_key: str,
                                status: str, result: dict | None = None) -> bool:
        if status not in {"succeeded", "failed", "unknown"}:
            raise ValueError("Некорректный статус операции.")
        safe = dict(result or {})
        # Никогда не сохраняем аккаунтные credentials, ключи и секретные payload.
        for key in tuple(safe):
            if any(part in str(key).casefold() for part in ("password", "credential", "api_key", "token", "secret", "guard_code")):
                safe.pop(key, None)
        encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))[:8192]
        with self.db.tx() as c:
            return c.execute("UPDATE plugin_operations SET status=?,result_json=?,updated_at=? "
                             "WHERE user_id=? AND plugin_key=? AND operation_key=?",
                             (status, encoded, self.now_iso(), int(user_id), str(plugin_key), str(operation_key))).rowcount == 1

    def list_plugin_operations(self, user_id: int, plugin_key: str | None = None, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit), 100))
        with self.db.tx(write=False) as c:
            if plugin_key:
                rows = c.execute("SELECT plugin_key,operation_key,action,status,result_json,created_at,updated_at FROM plugin_operations "
                                 "WHERE user_id=? AND plugin_key=? ORDER BY id DESC LIMIT ?",
                                 (int(user_id), str(plugin_key), limit)).fetchall()
            else:
                rows = c.execute("SELECT plugin_key,operation_key,action,status,result_json,created_at,updated_at FROM plugin_operations "
                                 "WHERE user_id=? ORDER BY id DESC LIMIT ?", (int(user_id), limit)).fetchall()
            return [dict(row) for row in rows]
