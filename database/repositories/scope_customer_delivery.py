"""Данные одного пользователя `UserScope`: автовыдача цифровых товаров пользователя.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations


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
            return [dict(row) for row in c.execute("SELECT item_id,enabled,stock_left,stock_mode,created_at,updated_at "
                    "FROM customer_delivery_items WHERE user_id=? AND (? IS NULL OR connection_id=?) ORDER BY item_id",
                    (self.user_id, *self._cxp))]

    def customer_delivery_stock_add(self, item_id: str, secret_refs: list[str]) -> int:
        """Adds encrypted one-time entries and switches a template to pool mode atomically."""
        refs = [str(ref) for ref in secret_refs if ref]
        if not refs:
            return 0
        now = self._now()
        with self._db.tx() as c:
            template = c.execute(
                "SELECT stock_left,stock_mode FROM customer_delivery_items WHERE user_id=? AND item_id=? "
                "AND (? IS NULL OR connection_id=?)",
                (self.user_id, str(item_id), *self._cxp),
            ).fetchone()
            if template is None:
                raise ValueError("Шаблон автовыдачи не найден.")
            if template["stock_left"] is not None:
                raise ValueError("Сначала снимите старый лимит выдач, затем используйте одноразовый склад.")
            c.execute(
                "UPDATE customer_delivery_items SET stock_mode='pool',updated_at=? WHERE user_id=? AND item_id=? "
                "AND (? IS NULL OR connection_id=?)",
                (now, self.user_id, str(item_id), *self._cxp),
            )
            c.executemany(
                "INSERT INTO customer_delivery_stock_items(user_id,connection_id,template_item_id,secret_ref,status,created_at,updated_at) "
                "VALUES (?,?,?,?,'available',?,?)",
                [(self.user_id, self.connection_id, str(item_id), ref, now, now) for ref in refs],
            )
        return len(refs)

    def customer_delivery_stock_summary(self) -> list[dict]:
        """Only counts and states; never returns SecretStore references or payloads."""
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT template_item_id, status, COUNT(*) AS amount FROM customer_delivery_stock_items "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) GROUP BY template_item_id,status",
                (self.user_id, *self._cxp),
            ).fetchall()
        grouped: dict[str, dict[str, int]] = {}
        for row in rows:
            grouped.setdefault(str(row["template_item_id"]), {})[str(row["status"])] = int(row["amount"])
        return [{"item_id": key, **{name: values.get(name, 0) for name in
                ("available", "reserved", "sent", "unknown", "abandoned")}}
                for key, values in sorted(grouped.items())]

    def delivery_stock_preview(self) -> dict[str, list[dict]]:
        """Newest 50 available IDs per template, using the scoped stock index."""
        grouped: dict[str, list[dict]] = {}
        if self.connection_id is None:
            return grouped
        with self._db.tx(write=False) as c:
            # Drive the lookup from templates, so the limit applies before
            # reading timestamps, even for a very large or mostly used pool.
            for row in c.execute(
                "SELECT t.item_id,s.id,s.created_at FROM customer_delivery_items t "
                "CROSS JOIN customer_delivery_stock_items s "
                "WHERE t.user_id=? AND t.connection_id=? AND s.id IN ("
                "SELECT id FROM customer_delivery_stock_items "
                "WHERE user_id=t.user_id AND connection_id=t.connection_id "
                "AND template_item_id=t.item_id AND status='available' ORDER BY id DESC LIMIT 50) "
                "ORDER BY s.id DESC", (self.user_id, self.connection_id),
            ):
                grouped.setdefault(row["item_id"], []).append({"id": row["id"], "created_at": row["created_at"]})
        return grouped

    def customer_delivery_stock_available_ids(self, item_id: str, limit: int = 100) -> list[dict]:
        """IDs and timestamps for unused inventory only; never returns encrypted refs or payloads."""
        bounded = max(1, min(int(limit), 200))
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT id,status,created_at,updated_at FROM customer_delivery_stock_items "
                "WHERE user_id=? AND template_item_id=? AND (? IS NULL OR connection_id=?) "
                "AND status='available' ORDER BY id DESC LIMIT ?",
                (self.user_id, str(item_id), *self._cxp, bounded),
            )]

    def customer_delivery_stock_remove(self, stock_id: int) -> str | None:
        """Only unused stock can be removed. Reserved/unknown/sent entries are immutable."""
        with self._db.tx() as c:
            row = c.execute(
                "SELECT secret_ref FROM customer_delivery_stock_items WHERE id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?) AND status='available'",
                (int(stock_id), self.user_id, *self._cxp),
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "DELETE FROM customer_delivery_stock_items WHERE id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?) AND status='available'",
                (int(stock_id), self.user_id, *self._cxp),
            )
            return str(row["secret_ref"])

    def customer_delivery_stock_clear_available(self, item_id: str) -> list[str]:
        """Deletes only unused encrypted stock; in-flight entries remain bound to their deals."""
        with self._db.tx() as c:
            rows = c.execute(
                "SELECT id,secret_ref FROM customer_delivery_stock_items WHERE user_id=? AND template_item_id=? "
                "AND (? IS NULL OR connection_id=?) AND status='available'",
                (self.user_id, str(item_id), *self._cxp),
            ).fetchall()
            if rows:
                c.execute(
                    "DELETE FROM customer_delivery_stock_items WHERE user_id=? AND template_item_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status='available'",
                    (self.user_id, str(item_id), *self._cxp),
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

    def toggle_customer_delivery_item(self, item_id: str, enabled: bool) -> bool:
        with self._db.tx() as c:
            return c.execute("UPDATE customer_delivery_items SET enabled=?,updated_at=? "
                             "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?)",
                             (int(bool(enabled)), self._now(), self.user_id, str(item_id), *self._cxp)).rowcount == 1
