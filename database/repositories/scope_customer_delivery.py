"""Данные одного пользователя `UserScope`: автовыдача цифровых товаров пользователя.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

from core.stock_identity import StockBatch, StockImportError


class ScopeCustomerDeliveryMixin:
    """Автовыдача цифровых товаров пользователя."""

    def set_customer_delivery_item(self, item_id: str, secret_ref: str) -> dict:
        now = self._now()
        with self._db.tx() as c:
            old = c.execute("SELECT secret_ref FROM customer_delivery_items WHERE user_id=? AND item_id=? AND connection_id IS ?",
                            (self.user_id, str(item_id), self.connection_id)).fetchone()
            c.execute("INSERT INTO customer_delivery_items(user_id,connection_id,item_id,secret_ref,enabled,created_at,updated_at) "
                      "VALUES (?,?,?, ?,1,?,?) "
                      "ON CONFLICT(user_id, COALESCE(connection_id, 0), item_id) DO UPDATE SET "
                      "secret_ref=excluded.secret_ref,enabled=1,updated_at=excluded.updated_at",
                      (self.user_id, self.connection_id, str(item_id), str(secret_ref), now, now))
            row = c.execute("SELECT item_id,secret_ref,enabled,stock_left,stock_mode,created_at,updated_at FROM customer_delivery_items "
                            "WHERE user_id=? AND item_id=? AND connection_id IS ?",
                            (self.user_id, str(item_id), self.connection_id)).fetchone()
            return {**dict(row), "previous_secret_ref": old["secret_ref"] if old else None}

    def customer_delivery_ref_in_use(self, secret_ref: str) -> bool:
        with self._db.tx(write=False) as c:
            return c.execute("SELECT 1 FROM customer_deliveries WHERE user_id=? AND secret_ref=? "
                             "AND status NOT IN ('sent','abandoned') LIMIT 1",
                             (self.user_id, secret_ref)).fetchone() is not None

    def get_customer_delivery_item(self, item_id: str) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute("SELECT item_id,secret_ref,enabled,stock_left,stock_mode,created_at,updated_at FROM customer_delivery_items "
                            "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                            (self.user_id, str(item_id), *self._cxp)).fetchone()
            return dict(row) if row else None

    def list_customer_delivery_items(self) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute("""
                SELECT t.item_id,t.enabled,t.stock_left,t.stock_mode,t.created_at,t.updated_at,r.revision
                FROM customer_delivery_items t LEFT JOIN customer_stock_revisions r ON r.user_id=t.user_id
                  AND r.connection_id=t.connection_id AND r.item_id=t.item_id
                WHERE t.user_id=? AND (? IS NULL OR t.connection_id=?) ORDER BY t.item_id
            """, (self.user_id, *self._cxp))]

    def _stock_unverified(self, c) -> int:
        # Include disabled predecessors and orphan templates. Unattributed
        # history cannot safely be assigned to any one of this seller's stores.
        return c.execute(
            "SELECT COUNT(*) FROM customer_stock_coverage WHERE user_id=? AND NOT verified "
            "AND (account_id=(SELECT playerok_account_id FROM playerok_connections WHERE user_id=? AND id=?) "
            "OR NULLIF(trim(account_id),'') IS NULL OR account_id<>trim(account_id))",
            (self.user_id, self.user_id, self.connection_id),
        ).fetchone()[0]

    def customer_delivery_stock_unverified(self) -> int:
        with self._db.tx(write=False) as c:
            return self._stock_unverified(c)

    def customer_delivery_stock_add(self, item_id: str, batch: StockBatch, *, on_publish=None) -> int:
        """Publish the entire encrypted batch and its permanent history together."""
        if (not isinstance(batch, StockBatch) or self.connection_id is None or batch.user_id != self.user_id
                or not batch.refs or len(batch.refs) != len(batch.values)):
            raise StockImportError("stock_scope_changed")
        now = self._now()
        scope = (self.user_id, batch.account_id)
        with self._db.tx() as c:
            template = c.execute(
                "SELECT t.stock_left FROM customer_delivery_items t JOIN playerok_connections p "
                "ON p.user_id=t.user_id AND p.id=t.connection_id "
                "WHERE t.user_id=? AND t.connection_id=? AND t.item_id=? AND t.secret_ref=? "
                "AND p.connection_status='active' AND p.playerok_account_id=?",
                (self.user_id, self.connection_id, item_id, batch.template_ref, batch.account_id),
            ).fetchone()
            if template is None:
                raise StockImportError("stock_scope_changed")
            if batch.lot.unit_cost_minor is not None and not batch.require_selected:
                raise StockImportError("stock_scope_changed")
            if batch.require_selected:
                if batch.reauthorize is None:
                    raise StockImportError("stock_scope_changed")
                batch.reauthorize()
                chosen = c.execute(
                    "SELECT COALESCE((SELECT json_extract(settings_json,'$.active_connection_id') "
                    "FROM user_settings WHERE user_id=?), (SELECT MIN(id) FROM playerok_connections "
                    "WHERE user_id=? AND connection_status<>'disabled'))",
                    (self.user_id, self.user_id),
                ).fetchone()[0]
                if chosen != self.connection_id:
                    raise StockImportError("stock_scope_changed")
            if template["stock_left"] is not None:
                raise ValueError("Сначала снимите старый лимит выдач, затем используйте одноразовый склад.")
            if self._stock_unverified(c):
                raise StockImportError("stock_history_incomplete")
            existing = c.execute(
                "SELECT version,key_ref,verifier FROM customer_stock_keys WHERE user_id=? AND account_id=?",
                scope,
            ).fetchone()
            if existing is None and c.execute(
                "SELECT 1 FROM customer_stock_history WHERE user_id=? AND account_id=? LIMIT 1", scope,
            ).fetchone():
                raise StockImportError("stock_key_unavailable")
            verifier, tags = batch.sign(existing)
            if existing is None:
                c.execute(
                    "INSERT INTO customer_stock_keys(user_id,account_id,version,key_ref,verifier) VALUES (?,?,1,?,?)",
                    (*scope, batch.new_key_ref, verifier),
                )
            policy_key = (*scope, item_id)
            policy = c.execute(
                "SELECT version FROM customer_stock_expiry_policy WHERE user_id=? AND account_id=? "
                "AND template_item_id=?", policy_key,
            ).fetchone()
            mapping = c.execute(
                "SELECT id,platform,region,denomination_minor,currency FROM customer_stock_variants "
                "WHERE user_id=? AND account_id=? AND template_item_id=?", policy_key,
            ).fetchone()
            spec = batch.lot.item_variant
            variant_id = None
            if spec:
                if not batch.require_selected or not c.execute(
                    "SELECT 1 FROM customer_stock_revisions WHERE user_id=? AND connection_id=? "
                    "AND item_id=? AND revision=?", (self.user_id, self.connection_id, item_id, batch.lot.revision),
                ).fetchone():
                    raise StockImportError("stock_scope_changed")
                if mapping and tuple(mapping)[1:] != spec.values():
                    raise StockImportError("stock_variant_mismatch")
            elif mapping:
                raise StockImportError("stock_variant_required")
            kind = batch.lot.expiry_kind
            if kind is not None:
                now = self._now()
                if (not batch.require_selected or item_id == "*" or item_id.startswith("name:")
                        or (batch.lot.expires_at is not None and batch.lot.expires_at <= now)):
                    raise StockImportError("invalid_stock_expiry")
                if policy is None or (spec and not mapping):
                    # Also cover disconnected predecessors and unresolved static attempts.
                    busy = c.execute("""
                        SELECT 1 FROM customer_stock_coverage
                        WHERE user_id=? AND account_id=? AND template_item_id=? AND status IN ('reserved','unknown')
                        UNION ALL
                        SELECT 1 FROM customer_deliveries d
                        JOIN playerok_connections p ON p.id=d.connection_id AND p.user_id=d.user_id
                        WHERE d.user_id=? AND p.playerok_account_id=? AND d.item_id=?
                          AND d.status NOT IN ('sent','abandoned') LIMIT 1
                    """, policy_key * 2).fetchone()
                    if busy:
                        raise StockImportError("stock_expiry_busy")
                if policy is None:
                    c.execute("INSERT INTO customer_stock_expiry_policy(user_id,account_id,template_item_id,version,enabled_at) VALUES (?,?,?,1,?)", (*policy_key, now))
            elif policy:
                raise StockImportError("stock_expiry_required")
            if spec:
                variant_id = mapping["id"] if mapping else c.execute(
                    "INSERT INTO customer_stock_variants(user_id,account_id,template_item_id,version,"
                    "platform,region,denomination_minor,currency,recorded_at) VALUES (?,?,?,1,?,?,?,?,?)",
                    (*policy_key, *spec.values(), now),
                ).lastrowid
            lot_id = c.execute(
                "INSERT INTO customer_stock_lots(user_id,account_id,imported_connection_id,template_item_id,"
                "quantity,recorded_at,version,currency,unit_cost_minor,expiry_template_ref,expiry_kind,expires_at,"
                "variant_id,variant_revision) VALUES (?,?,?,?,?,?,1,'RUB',?,?,?,?,?,?)",
                (*scope, self.connection_id, item_id, len(batch.refs), now, batch.lot.unit_cost_minor,
                 batch.template_ref if kind else None, kind or "unknown", batch.lot.expires_at, variant_id, batch.lot.revision),
            ).lastrowid
            for ref, tag in zip(batch.refs, tags, strict=True):
                inserted = c.execute(
                    "INSERT INTO customer_stock_history(user_id,account_id,fingerprint,secret_ref) VALUES (?,?,?,?) "
                    "ON CONFLICT(user_id,account_id,fingerprint) DO NOTHING", (*scope, tag, ref),
                )
                if not inserted.rowcount:
                    raise StockImportError("stock_duplicate")
                c.execute(
                    "INSERT INTO customer_delivery_stock_items(user_id,connection_id,template_item_id,secret_ref,"
                    "history_id,status,created_at,updated_at) VALUES (?,?,?,?,?,'available',?,?)",
                    (self.user_id, self.connection_id, item_id, ref, inserted.lastrowid, now, now),
                )
                linked = c.execute(
                    "INSERT INTO customer_stock_lot_units(history_id,lot_id) "
                    "SELECT h.id,l.id FROM customer_stock_history h JOIN customer_stock_lots l "
                    "ON l.id=? AND l.user_id=h.user_id AND l.account_id=h.account_id "
                    "WHERE h.id=? AND h.user_id=? AND h.account_id=? "
                    "AND l.imported_connection_id=? AND l.template_item_id=?",
                    (lot_id, inserted.lastrowid, self.user_id, batch.account_id,
                     self.connection_id, item_id),
                )
                if linked.rowcount != 1:
                    raise StockImportError("stock_scope_changed")
            c.execute(
                "UPDATE customer_delivery_items SET stock_mode='pool',updated_at=? "
                "WHERE user_id=? AND item_id=? AND connection_id=?",
                (now, self.user_id, item_id, self.connection_id),
            )
            # Link a receipt or reserve its unit before the new pool becomes visible.
            if on_publish is not None:
                on_publish(c, lot_id)
            # A failure after this point can mean an ambiguous commit. Prefer
            # orphaned encrypted files over removing a possibly published ref.
            batch.committing = True
        return len(batch.refs)

    def customer_delivery_stock_summary(self) -> list[dict]:
        """Only counts and states; never returns SecretStore references or payloads."""
        with self._db.tx(write=False) as c:
            c.create_function("stock_utc", 0, self._now)
            rows = c.execute(
                "SELECT template_item_id, CASE WHEN status='available' AND NOT eligible THEN 'quarantined' "
                "ELSE status END AS state, COUNT(*) AS amount FROM customer_stock_eligibility "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) GROUP BY template_item_id,state",
                (self.user_id, *self._cxp),
            ).fetchall()
        grouped: dict[str, dict[str, int]] = {}
        for row in rows:
            grouped.setdefault(str(row["template_item_id"]), {})[str(row["state"])] = int(row["amount"])
        return [{"item_id": key, **{name: values.get(name, 0) for name in
                ("available", "reserved", "sent", "unknown", "abandoned", "quarantined")}}
                for key, values in sorted(grouped.items())]

    def customer_delivery_stock_observed(self, start: str, end: str, account_id: str) -> dict:
        """Read verified inventory and proven sent positions in one local snapshot.

        A retained row is evidence of a position, not coverage of historical demand.
        No content, secret reference or identifier of a buyer/deal is returned.
        """
        if self.connection_id is None or not account_id:
            raise PermissionError()
        with self._db.tx(write=False) as c:
            c.create_function("stock_utc", 0, lambda: end)
            shop = c.execute(
                "SELECT 1 FROM playerok_connections WHERE user_id=? AND id=? "
                "AND connection_status='active' AND playerok_account_id=?",
                (self.user_id, self.connection_id, account_id),
            ).fetchone()
            if shop is None:
                raise PermissionError()
            rows = c.execute(
                "SELECT t.item_id, "
                "SUM(CASE WHEN v.eligible AND v.status='available' THEN 1 ELSE 0 END) available, "
                "SUM(CASE WHEN v.verified AND v.status='sent' AND EXISTS ("
                "SELECT 1 FROM customer_deliveries d JOIN customer_delivery_stock_items s ON s.id=v.id "
                "WHERE d.user_id=v.user_id AND d.connection_id=v.connection_id "
                "AND d.playerok_deal_id=s.deal_id AND d.secret_ref=s.secret_ref "
                "AND d.status='sent' AND d.sent_at=s.updated_at AND d.sent_at>=? AND d.sent_at<=? "
                "AND strftime('%Y-%m-%dT%H:%M:%SZ',d.sent_at)=d.sent_at "
                "AND d.attempts>0 AND d.playerok_deal_id<>''"
                ") THEN 1 ELSE 0 END) observed_sent "
                "FROM customer_delivery_items t LEFT JOIN customer_stock_eligibility v "
                "ON v.user_id=t.user_id AND v.connection_id=t.connection_id AND v.template_item_id=t.item_id "
                "WHERE t.user_id=? AND t.connection_id=? AND t.stock_mode='pool' "
                "GROUP BY t.item_id ORDER BY t.item_id",
                (start, end, self.user_id, self.connection_id),
            ).fetchall()
            expiry = c.execute("""
                SELECT template_item_id AS item_id, SUM(NOT eligible) AS held,
                       SUM(CASE WHEN expires_at<=? THEN 1 ELSE 0 END) AS expired,
                       SUM(CASE WHEN expires_at>? AND expires_at<=strftime('%Y-%m-%dT%H:%M:%SZ',?,'+1 day') THEN 1 ELSE 0 END) AS day,
                       SUM(CASE WHEN expires_at>? AND expires_at<=strftime('%Y-%m-%dT%H:%M:%SZ',?,'+7 days') THEN 1 ELSE 0 END) AS week,
                       SUM(CASE WHEN expires_at>? AND expires_at<=strftime('%Y-%m-%dT%H:%M:%SZ',?,'+30 days') THEN 1 ELSE 0 END) AS month,
                       SUM(expiry_kind IS 'never') AS never, SUM(COALESCE(expiry_kind,'unknown')='unknown') AS unknown
                FROM customer_stock_eligibility WHERE user_id=? AND connection_id=? AND account_id=?
                AND policy_version=1 AND status='available' GROUP BY template_item_id ORDER BY template_item_id
            """, (end,) * 7 + (self.user_id, self.connection_id, account_id))
            return {"expiry": [dict(row) for row in expiry], "pools": [dict(row) for row in rows], "unverified": self._stock_unverified(c),
                    "stock_costs": self._stock_costs(c, account_id),
                    "stock_consumption": self._stock_consumption(c, account_id, start, end)}

    def _stock_consumption(self, c, account_id: str, start: str, end: str) -> list[dict]:
        """Durable new local sent receipts for the verified account; not settlement."""
        rows = c.execute("""
            SELECT item_id, COUNT(*) AS receipts, COUNT(unit_cost_minor) AS known,
                   COUNT(*)-COUNT(unit_cost_minor) AS unknown, SUM(unit_cost_minor) AS known_minor
            FROM customer_stock_consumption_receipts
            WHERE user_id=? AND account_id=? AND sent_at>=? AND sent_at<=?
            GROUP BY item_id ORDER BY item_id
        """, (self.user_id, account_id, start, end))
        return [{**dict(row), "currency": "RUB",
                 "known_minor": None if row["known_minor"] is None else str(row["known_minor"])}
                for row in rows]


    def _stock_costs(self, c, account_id: str) -> list[dict]:
        """Current positions not marked sent. Unknown may already have been sent; never infer consumption."""
        rows = c.execute("""
            SELECT v.template_item_id AS item_id,
                   CASE WHEN NOT v.verified THEN 'unverified'
                        WHEN v.status='available' AND NOT v.eligible THEN 'held'
                        ELSE v.status END AS state,
                   COUNT(l.unit_cost_minor) AS known, COUNT(*)-COUNT(l.unit_cost_minor) AS unknown,
                   SUM(l.unit_cost_minor) AS known_minor
            FROM customer_stock_eligibility v
            JOIN customer_delivery_stock_items s ON s.id=v.id
            LEFT JOIN customer_stock_lot_units u ON u.history_id=s.history_id
            LEFT JOIN customer_stock_lots l ON l.id=u.lot_id AND v.verified
                AND l.user_id=v.user_id AND l.account_id=v.account_id
                AND l.template_item_id=v.template_item_id AND l.version=1 AND l.currency='RUB'
            WHERE v.user_id=? AND v.connection_id=? AND v.account_id=? AND v.status<>'sent'
            GROUP BY v.template_item_id,state ORDER BY v.template_item_id,state
        """, (self.user_id, self.connection_id, account_id))
        # Decimal strings preserve exact totals across the JavaScript safe integer boundary.
        return [{**dict(row), "currency": "RUB",
                 "known_minor": None if row["known_minor"] is None else str(row["known_minor"])}
                for row in rows]

    def business_risk_paid_pools(self, account_id: str) -> dict:
        """Exact enabled pool + observed PAID without local delivery row; no quantities inferred."""
        if self.connection_id is None or not account_id or account_id != account_id.strip():
            raise PermissionError()
        with self._db.tx(write=False) as c:
            c.create_function("stock_utc", 0, self._now)
            shop = c.execute(
                "SELECT 1 FROM playerok_connections WHERE user_id=? AND id=? "
                "AND connection_status='active' AND playerok_account_id=?",
                (self.user_id, self.connection_id, account_id),
            ).fetchone()
            if shop is None:
                raise PermissionError()
            # Unattributed or otherwise unverified stock history cannot prove
            # a zero verified inventory observation. Do not expose its count.
            if self._stock_unverified(c):
                return {"status": "unverified_history", "groups": [], "truncated": False}
            rows = c.execute(
                "SELECT d.item_id,COUNT(*) AS observed_paid "
                "FROM deals d JOIN customer_delivery_items t "
                "ON t.user_id=d.user_id AND t.connection_id=d.connection_id AND t.item_id=d.item_id "
                "WHERE d.user_id=? AND d.connection_id=? AND d.category='active' AND d.status='PAID' "
                "AND length(d.item_id) BETWEEN 1 AND 128 AND d.item_id=trim(d.item_id) AND d.playerok_deal_id<>'' "
                "AND d.playerok_deal_id=trim(d.playerok_deal_id) "
                "AND t.enabled=1 AND t.stock_mode='pool' AND t.item_id<>'*' AND substr(t.item_id,1,5)<>'name:' "
                "AND NOT EXISTS (SELECT 1 FROM customer_deliveries r WHERE r.user_id=d.user_id "
                "AND (r.connection_id=d.connection_id OR r.connection_id IS NULL) "
                "AND r.playerok_deal_id=d.playerok_deal_id) "
                "AND NOT EXISTS (SELECT 1 FROM customer_stock_eligibility v WHERE v.user_id=t.user_id "
                "AND v.connection_id=t.connection_id AND v.template_item_id=t.item_id "
                "AND v.account_id=? AND v.eligible AND v.status='available') "
                "GROUP BY d.item_id ORDER BY observed_paid DESC,d.item_id LIMIT 21",
                (self.user_id, self.connection_id, account_id),
            ).fetchall()
        return {"status": "observed", "groups": [
                    {"item_id": row["item_id"], "observed_paid": int(row["observed_paid"]), "verified_available": 0}
                    for row in rows[:20]], "truncated": len(rows) > 20}

    def delivery_stock_preview(self) -> dict[str, list[dict]]:
        """Newest 50 available IDs per template, using the scoped stock index."""
        grouped: dict[str, list[dict]] = {}
        if self.connection_id is None:
            return grouped
        with self._db.tx(write=False) as c:
            c.create_function("stock_utc", 0, self._now)
            # Drive the lookup from templates, so the limit applies before
            # reading timestamps, even for a very large or mostly used pool.
            for row in c.execute(
                "SELECT t.item_id,s.id,s.created_at FROM customer_delivery_items t "
                "CROSS JOIN customer_delivery_stock_items s "
                "WHERE t.user_id=? AND t.connection_id=? AND s.id IN ("
                "SELECT id FROM customer_stock_eligibility WHERE eligible AND "
                "user_id=t.user_id AND connection_id=t.connection_id "
                "AND template_item_id=t.item_id AND status='available' ORDER BY id DESC LIMIT 50) "
                "ORDER BY s.id DESC", (self.user_id, self.connection_id),
            ):
                grouped.setdefault(row["item_id"], []).append({"id": row["id"], "created_at": row["created_at"]})
        return grouped

    def customer_delivery_stock_available_ids(self, item_id: str, limit: int = 100) -> list[dict]:
        """IDs and timestamps for unused inventory only; never returns encrypted refs or payloads."""
        bounded = max(1, min(int(limit), 200))
        with self._db.tx(write=False) as c:
            c.create_function("stock_utc", 0, self._now)
            return [dict(row) for row in c.execute(
                "SELECT id,status,created_at,updated_at FROM customer_stock_eligibility "
                "WHERE user_id=? AND template_item_id=? AND (? IS NULL OR connection_id=?) "
                "AND eligible AND status='available' ORDER BY id DESC LIMIT ?",
                (self.user_id, str(item_id), *self._cxp, bounded),
            )]

    def customer_delivery_stock_remove(self, stock_id: int) -> str | None:
        """Only unused stock can be removed. Reserved/unknown/sent entries are immutable."""
        with self._db.tx() as c:
            now = self._now()
            c.create_function("stock_utc", 0, lambda: now)
            row = c.execute(
                "SELECT secret_ref FROM customer_delivery_stock_items WHERE id=? AND user_id=? "
                "AND connection_id=? AND status='available' "
                "AND EXISTS (SELECT 1 FROM customer_stock_eligibility v WHERE v.id=customer_delivery_stock_items.id AND v.eligible)",
                (int(stock_id), self.user_id, self.connection_id),
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "DELETE FROM customer_delivery_stock_items WHERE id=? AND user_id=? "
                "AND connection_id=? AND status='available' "
                "AND EXISTS (SELECT 1 FROM customer_stock_eligibility v WHERE v.id=customer_delivery_stock_items.id AND v.eligible)",
                (int(stock_id), self.user_id, self.connection_id),
            )
            return str(row["secret_ref"])

    def customer_delivery_stock_clear_available(self, item_id: str) -> list[str]:
        """Deletes only unused encrypted stock; in-flight entries remain bound to their deals."""
        with self._db.tx() as c:
            now = self._now()
            c.create_function("stock_utc", 0, lambda: now)
            rows = c.execute(
                "SELECT id,secret_ref FROM customer_delivery_stock_items WHERE user_id=? AND template_item_id=? "
                "AND connection_id=? AND status='available' "
                "AND EXISTS (SELECT 1 FROM customer_stock_eligibility v WHERE v.id=customer_delivery_stock_items.id AND v.eligible)",
                (self.user_id, str(item_id), self.connection_id),
            ).fetchall()
            if rows:
                c.execute(
                    "DELETE FROM customer_delivery_stock_items WHERE user_id=? AND template_item_id=? "
                    "AND connection_id=? AND status='available' "
                    "AND EXISTS (SELECT 1 FROM customer_stock_eligibility v WHERE v.id=customer_delivery_stock_items.id AND v.eligible)",
                    (self.user_id, str(item_id), self.connection_id),
                )
            return [str(row["secret_ref"]) for row in rows]

    def set_customer_delivery_stock(self, item_id: str, left: int | None) -> bool:
        """Лимит выдач по шаблону: None — без лимита. Не меняет секрет и признак enabled."""
        if left is not None and (not isinstance(left, int) or left < 0):
            raise ValueError("Лимит должен быть целым числом не меньше 0.")
        with self._db.tx() as c:
            row = c.execute("SELECT stock_mode FROM customer_delivery_items WHERE user_id=? AND item_id=? "
                            "AND (? IS NULL OR connection_id=?)",
                            (self.user_id, str(item_id), *self._cxp)).fetchone()
            if row is None:
                return False
            if row["stock_mode"] == "pool" and left is not None:
                raise ValueError("Для одноразового склада используйте импорт позиций, а не лимит выдач.")
            return c.execute("UPDATE customer_delivery_items SET stock_left=?,updated_at=? WHERE user_id=? AND item_id=? "
                             "AND (? IS NULL OR connection_id=?)",
                             (left, self._now(), self.user_id, str(item_id), *self._cxp)).rowcount == 1

    def delete_customer_delivery_item(self, item_id: str) -> str | None:
        with self._db.tx() as c:
            row = c.execute("SELECT secret_ref FROM customer_delivery_items WHERE user_id=? AND item_id=? "
                            "AND (? IS NULL OR connection_id=?)",
                            (self.user_id, str(item_id), *self._cxp)).fetchone()
            if row is None:
                return None
            c.execute("DELETE FROM customer_delivery_items WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                      (self.user_id, str(item_id), *self._cxp))
            return str(row["secret_ref"])

    def pause_exhausted_pool(self, item_id: str, template_ref: str) -> bool:
        # Keep the template enabled while a guarded reservation still needs its proof.
        with self._db.tx() as c:
            c.create_function("stock_utc", 0, self._now)
            return c.execute("""
                UPDATE customer_delivery_items AS t SET enabled=0,updated_at=?
                WHERE user_id=? AND connection_id=? AND item_id=? AND secret_ref=?
                    AND enabled=1 AND stock_mode='pool' AND NOT EXISTS (
                        SELECT 1 FROM customer_stock_eligibility v
                        WHERE v.user_id=t.user_id AND v.connection_id=t.connection_id
                        AND v.template_item_id=t.item_id AND (
                            (v.status='available' AND v.eligible)
                            OR (v.status='reserved' AND v.policy_version IS NOT NULL)))
            """, (self._now(), self.user_id, self.connection_id, item_id, template_ref)).rowcount == 1

    def pause_exhausted_static_template(self, item_id: str, secret_ref: str) -> bool:
        """A prior concurrent reservation may still need the enabled template."""
        with self._db.tx() as c:
            return c.execute(
                "UPDATE customer_delivery_items SET enabled=0,updated_at=? "
                "WHERE user_id=? AND connection_id=? AND item_id=? AND secret_ref=? "
                "AND enabled=1 AND stock_mode='static' AND stock_left=0 "
                "AND NOT EXISTS (SELECT 1 FROM customer_deliveries d WHERE d.user_id=? "
                "AND d.connection_id=? AND d.secret_ref=? AND d.status IN ('pending','sending','failed'))",
                (self._now(), self.user_id, self.connection_id, item_id, secret_ref,
                 self.user_id, self.connection_id, secret_ref),
            ).rowcount == 1

    def toggle_customer_delivery_item(self, item_id: str, enabled: bool) -> bool:
        with self._db.tx() as c:
            return c.execute("UPDATE customer_delivery_items SET enabled=?,updated_at=? "
                             "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                             (int(bool(enabled)), self._now(), self.user_id, str(item_id), *self._cxp)).rowcount == 1
