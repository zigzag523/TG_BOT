"""Only synthetic variable items and transient mock delivery data."""
from dataclasses import replace
from decimal import Decimal
import json

import httpx
import pytest

from database.engine import Database
from plugins.order_journal import OrderJournal
from modules.provider_comparison import _g2bulk_topup_id
from plugins.g2bulk_orders import G2BulkOfflineOrders, Route
from plugins.order_contracts import Order

OP = "b59687fc-5bee-47d9-a054-605ee0b1d608"
STAMP = "2026-10-19T05:30:00Z"


class Shop:
    def __init__(self, tmp_path, gift=False):
        self.path = tmp_path / "journal.db"
        Database(self.path).migrate()
        self.scope = dict(tenant_id="tenant", seller_id="seller", connection_id="account", provider="g2bulk_public")
        self.requests = []
        self.timeout = False
        self.http_status = 200
        self.quote = dict(type="variable", currency="USD", quantity=2, price=1.2, unit_price=0.6)
        uid = ("ORD" if gift else "TOP") + "261019123456789ABC"
        self.created = dict(order_id=1, order_uid=uid, quantity=2, status="PENDING", unit_price=0.6)
        self.row = dict(status="COMPLETED", quantity=2, is_refunded=False, created_at=STAMP)
        if gift:
            self.route = Route(product_id="14", card_value="5", value_currency="EUR")
            sku = dict(product_id=14, card_value=5, value_currency="EUR")
            self.quote.update(sku)
            self.created.update(sku, total_price=1.2, poll_url="https://untrusted.invalid")
            self.row.update(sku, id=1, uid=uid, total_price="1.20", delivered_at=STAMP, description=OP)
            self.delivery = dict(order_uid=uid, order_id=1, product_id=14, status="COMPLETED",
                                 quantity=2, delivery_items=["sample1", "sample2"])
            source, fields = "14", {}
        else:
            self.route = Route("demo-a", "Full Pack", ("userid", "serverid"))
            source = _g2bulk_topup_id("demo-a", "Full Pack")
            fields = dict(player_id="001", server_id="003")
            self.quote.update(game_code="demo-a", catalogue_name="Full Pack", min_qty=2, max_qty=10, qty_step=2)
            self.created.update(fields, remark=OP, price=1.2, catalogue="Full Pack")
            self.row.update(fields, order_id=1, order_uid=uid, game_code="demo-a", denom_id="Full Pack",
                            remark=OP, price=1.2, unit_price=0.6, completed_at=STAMP)
        self.order = Order("g2bulk_public", source, OP, "0.65", "USD", fields, 2)

    def handle(self, req):
        self.requests.append(req)
        assert req.url.host == "mock.invalid"
        path = req.url.path
        if path.endswith("/quote"):
            return httpx.Response(200, json=dict(success=True, quote=self.quote))
        if req.method == "POST":
            assert self.journal.get(self.order.operation_id).state == "unknown"
            if self.timeout:
                raise httpx.ReadTimeout("synthetic")
            data = dict(order=self.created) if self.route.game_code else self.created
            return httpx.Response(self.http_status, json=dict(success=True, **data))
        data = self.delivery if path.endswith("/delivery") else dict(order=self.row)
        return httpx.Response(200, json=dict(success=True, **data))

    @property
    def journal(self):
        return OrderJournal(self.path, **self.scope)

    def backend(self):
        return G2BulkOfflineOrders(self.journal, httpx.MockTransport(self.handle))

    def submit(self):
        return self.backend().submit(self.route, self.order)

    def status(self):
        return self.backend().status(self.route, self.order)


@pytest.mark.parametrize("gift", [False, True])
def test_restart_and_proof(tmp_path, gift):
    s = Shop(tmp_path, gift)
    assert s.submit().state == "pending"
    q, p = s.requests
    assert q.method == "GET" and p.headers["X-Idempotency-Key"] == OP
    assert p.url.path == ("/v1/products/14/purchase" if gift else "/v1/games/demo-a/order")
    expected = dict(description=OP, card_value=5) if gift else dict(
        remark=OP, catalogue_name="Full Pack", player_id="001", server_id="003")
    assert json.loads(p.content) == dict(expected, quantity=2, max_price=1.20)
    result = s.status()
    assert result.state == "delivered" and result.charged_usd == Decimal("1.2")
    assert result.code_count == (2 if gift else 0)
    assert "sample1" not in repr((result, s.journal.get(OP)))
    assert s.submit() == result
    base = ("/v1/orders/" if gift else "/v1/games/orders/") + s.created["order_uid"]
    assert [r.url.path for r in s.requests[2:]] == [base] + ([base + "/delivery"] if gift else [])
    assert all(r.method == "GET" for r in s.requests[2:])


def test_timeout_once(tmp_path):
    s = Shop(tmp_path)
    s.timeout = True
    assert s.submit().state == "unknown"
    s.timeout = False
    assert s.journal.get(OP).state == "unknown"
    assert s.submit().state == s.status().state == "unknown"
    assert len(s.requests) == 2


@pytest.mark.parametrize("change", [dict(type="fixed"), dict(price=2, unit_price=1), dict(min_qty=1),
                                    dict(game_code="demo-b"), dict(quantity=True), dict(currency="EUR")])
def test_quote(tmp_path, change):
    s = Shop(tmp_path)
    s.quote.update(change)
    assert s.submit().state == "unknown" and len(s.requests) == 1


@pytest.mark.parametrize("change", [dict(player_id="1"), dict(server_id="3"), dict(order_id=True),
                                    dict(order_uid="another"), dict(game_code="demo-b"), dict(price=1.21),
                                    dict(is_refunded=True), dict(denom_id="Pack"), dict(completed_at=None)])
def test_status_conflict(tmp_path, change):
    s = Shop(tmp_path)
    s.submit()
    s.row.update(change)
    assert s.status().state == "unknown"


@pytest.mark.parametrize("change", [dict(product_id=15), dict(quantity=1), dict(order_uid="another"),
                                    dict(delivery_items=["a", "a"]), dict(delivery_items=["a"]), dict(refunded=True)])
def test_codes(tmp_path, change):
    s = Shop(tmp_path, True)
    s.submit()
    s.delivery.update(change)
    assert s.status().state == "unknown"


def test_refund_flag_is_no_credit_amount(tmp_path):
    s = Shop(tmp_path, True)
    s.submit()
    s.row.update(status="REFUNDED", is_refunded=True, delivered_at=None)
    result = s.status()
    assert result.state == "unknown" and result.refund_reported and result.charged_usd is None
    assert len(s.requests) == 3


def test_conflict_and_refusal(tmp_path):
    s = Shop(tmp_path)
    s.http_status = 409
    assert s.submit().state == s.submit().state == "unknown"
    s.order.fields["player_id"] = "different"
    with pytest.raises(ValueError, match="operation_conflict"):
        s.submit()
    assert len(s.requests) == 2


def test_no_unverified_fields_or_transport(tmp_path):
    s = Shop(tmp_path)
    with pytest.raises(ValueError):
        G2BulkOfflineOrders(s.journal, None)
    s.order.fields["extra"] = "x"
    with pytest.raises(ValueError):
        s.submit()
    assert not s.requests


def test_racing_worker_cannot_claim_twice(tmp_path):
    s = Shop(tmp_path)
    handle = s.handle

    def interleave(req):
        s.handle = handle
        assert s.submit().state == "pending"
        return handle(req)

    s.handle = interleave
    assert s.submit().state == "unknown"
    assert sum(r.method == "POST" for r in s.requests) == 1


def test_immediate_codes_must_match_readback(tmp_path):
    s = Shop(tmp_path, True)
    s.created.update(status="COMPLETED", delivery_items=["sample1", "sample3"])
    assert s.submit().state == "pending"
    assert s.status().state == "unknown"


def test_charname_is_not_player_name(tmp_path):
    s = Shop(tmp_path)
    s.route = replace(s.route, fields=(*s.route.fields, "charname"))
    s.order.fields["charname"] = "Demo"
    s.created["player_name"] = "Demo"
    assert s.submit().state == "unknown"
    assert json.loads(s.requests[-1].content)["charname"] == "Demo"


@pytest.mark.parametrize("key", ["tenant_id", "seller_id", "connection_id"])
def test_scoped_restart(tmp_path, key):
    s = Shop(tmp_path, True)
    assert s.submit().state == "pending"
    original = s.journal
    s.scope[key] = "other"
    assert s.journal.get(OP) is None
    with pytest.raises(ValueError, match="operation_conflict"):
        s.status()
    assert len(s.requests) == 2
    assert s.submit().state == "pending"
    assert s.status().state == "delivered"
    assert original.get(OP).state == "accepted"
    entry = s.journal.get(OP)
    assert entry.artifact_digest and not entry.claimed
    assert s.journal.claim_artifact(entry, entry.artifact_digest)
    assert not s.journal.claim_artifact(entry, entry.artifact_digest)
    assert b"sample1" not in s.path.read_bytes()


def test_collision_keeps_other_operation_unknown(tmp_path):
    s = Shop(tmp_path, True)
    assert s.submit().state == "pending"
    s.order = replace(s.order, operation_id=OP[:-1] + "2")
    assert s.submit().state == s.submit().state == "unknown"
    assert s.journal.get(OP).state == "accepted"
    assert s.journal.get(s.order.operation_id).remote_ref is None
    assert len(s.requests) == 4


def test_crash_after_claim(tmp_path):
    s = Shop(tmp_path)
    handler = s.handle

    def crash(req):
        if req.method == "POST":
            raise SystemExit
        return handler(req)

    s.handle = crash
    with pytest.raises(SystemExit):
        s.submit()
    s.handle = handler
    assert s.submit().state == "unknown"
    assert len(s.requests) == 1


def test_provider_scope(tmp_path):
    s = Shop(tmp_path)
    s.scope["provider"] = "yupay_reseller"
    with pytest.raises(ValueError, match="journal"):
        s.submit()
    assert not s.requests
