"""Stricter local settlement evidence around the unchanged v2 adapter and journal."""
from contextlib import contextmanager
import json

import httpx

from .order_contracts import require
from .order_journal import OrderJournal, digest
from .verified_orders import _unique
from .yupay_v2 import _pin, _proof


def exact_price(line, order):
    # New fields could change the effective price. Review schema changes before accepting them.
    return (line.keys() <= {"sku_id", "name", "in_stock", "stock", "price_usd", "currency", "fields"}
            and line.get("currency") == "USD" and line.get("price_usd") == order.unit_cap)


def binding(entry, stage):
    return digest([entry.scope, entry.order_id, entry.fingerprint, entry.price_cap,
                   entry.remote_ref, entry.evidence, stage, entry.artifact_digest if stage == "delivered" else None])


def matches(c, entry, stage):
    return c.execute(
        "SELECT 1 FROM yupay_order_receipts WHERE order_id=? AND stage=? AND binding=? AND remote_ref IS ?",
        (entry.order_id, stage, binding(entry, stage), entry.remote_ref)).fetchone() is not None


class ReceiptJournal(OrderJournal):
    """One instance per execution. Bind the observed HTTP response to the journal CAS."""

    def __init__(self, path, scope, order, fingerprint, transport, guard):
        super().__init__(path, tenant_id=scope[0], seller_id=scope[1], connection_id=scope[2], provider=scope[3])
        self.order, self.fingerprint = order, fingerprint
        self.transport, self.guard = transport, guard
        self.observation = None

    def send(self, req):
        require(type(self.transport) is httpx.MockTransport and req.url.host == "mock.invalid")
        self.observation = None
        section = "topups" if self.order.fields else "vouchers"
        create = req.url.path == f"/merchant/v2/{section}/orders" and req.method == "POST"
        read = req.url.path == "/merchant/v2/orders/" + self.order.operation_id and req.method == "GET"
        if create:
            body = dict(order_id=self.order.operation_id, sku_id=self.order.source_id, max_price=self.order.unit_cap)
            if self.order.fields:
                body["fields"] = self.order.fields
            require(json.loads(req.content, object_pairs_hook=_unique) == body)
        response = self.transport.handle_request(req)
        if not (create or read):
            if req.method == "GET" and response.status_code == 200:
                detail = response.json(object_pairs_hook=_unique)
                require(type(detail) is dict and type(detail.get("skus")) is list)
                lines = [line for line in detail["skus"] if type(line) is dict
                         and line.get("sku_id") == self.order.source_id]
                require(len(lines) == 1 and exact_price(lines[0], self.order), "quote_changed")
            return response
        row = response.json(object_pairs_hook=_unique)
        if create and response.status_code == 422:
            require(row == {"code": "price_changed", "status": 422} and type(row["status"]) is int)
            self.observation = ("declined", None, None)
        elif response.status_code == (201 if create else 200):
            # Only the reviewed fixture schema. Extra cost fields require separate review.
            common = {"currency", "price_usd", "sku_id", "fields", "order_id", "yupay_order_id",
                      "status", "created_at", "quantity"}
            extra = {"balance_usd"} if create else {
                "paid_at", "delivered_at", "timeline", "failure_reason", "refunded_usd", "delivery"}
            require(type(row) is dict and row.keys() <= common | extra and row.get("currency") == "USD"
                    and row.get("price_usd") == self.order.unit_cap
                    and row.get("fields", {}) == self.order.fields
                    and row.get("order_id") == self.order.operation_id
                    and row.get("sku_id") == self.order.source_id)
            pin = _pin(row)
            self.observation = ("pin" if create else "read", pin[0], _proof(pin))
        return response

    @contextmanager
    def _tx(self, *, write=False):
        with super()._tx(write=write) as c:
            before = self._get(c, self.order.operation_id) if write else None
            if write and before is None:
                self.guard(c)
            yield c
            if not write:
                return
            after = self._get(c, self.order.operation_id)
            require(after and after.fingerprint == self.fingerprint and after.price_cap == self.order.unit_cap)
            if not before or before.revision == after.revision:
                return
            if self.observation is None:
                require(not after.final and after.remote_ref == before.remote_ref)
                return
            stage, remote, evidence = self.observation
            require((after.remote_ref, after.evidence) == (remote, evidence))
            if stage == "read":
                require(matches(c, after, "pin"))
                if not after.final:
                    return
                require(after.state in ("delivered", "refunded"))
                stage = after.state
            elif stage == "declined":
                require(after.state == "declined" and before.revision == 0)
            else:
                require(not after.final and before.revision == 0)
            c.execute("INSERT INTO yupay_order_receipts(order_id,stage,binding,remote_ref) VALUES(?,?,?,?)",
                      (after.order_id, stage, binding(after, stage), remote))
