import json
from decimal import Decimal
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3

import httpx
import pytest

from plugins.bulkepin import bind_existing, reconcile
from plugins.secondary_contracts import create, poll, quote
from plugins.secondary_models import Item, Order
from plugins.secondary_port import SecondarySupplier


class Fixture:
    def __init__(self, kind="topups", count=1):
        parent, child = {"topups": ("category_id", "offer_id"), "giftcards": ("category_id", "card_id"),
                         "gamekeys": ("game_id", "key_id"), "steam-gift": ("app_id", "sub_id")}[kind]
        params = {parent: "cat", child: "choice"}
        fields = {}
        self.offer = dict(params, region="US", price_usd=2.25)
        if kind == "topups":
            fields = {"player_id": "00003"}
            self.offer["ui"] = dict(fields=[dict(key="player_id", required=True, type="text", label="ID")])
            params.update(fields=fields)
        if kind == "steam-gift":
            fields = {"invite_url": "https://s.team/p/test-example"}
            params.update(region="US", **fields)
        self.item = Item("bulkepin", "cat:choice", "2.25", "USD", tuple(fields), kind,
                         {parent: "cat", child: "choice", "region": "US"})
        self.order = Order("bulkepin", "cat:choice", "operation1", "2.50", "USD", fields, count)
        common = dict(kind=kind, product_key="cat", quantity=count)
        self.request = dict(common, params=params)
        self.price = dict(common, total_usd=2.25*count, unit_price_usd=2.25, balance=50, can_pay=True)
        codes = ["FIXTURE-" + str(i) for i in range(count)] if kind in ("giftcards", "gamekeys") else []
        self.remote = dict(self.request, id="remote", status="completed", total_usd=2.25*count,
                           provider_order_id="supplier", codes=codes, delivery=None, error=None)
        self.rows = [dict(id="p", order_id="remote", kind="purchase", amount_usd=-2.25*count)]
        self.calls = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, req):
        assert req.url.host == "mock.invalid" and "authorization" not in req.headers
        path = req.url.path.removeprefix("/api/public/v1/")
        self.calls.append(path)
        if path == "quote":
            assert req.method == "POST" and json.loads(req.content) == self.request
            return httpx.Response(200, json=dict(ok=True, quote=self.price))
        assert req.method == "GET"
        if path == "offers":
            assert dict(req.url.params) == dict(kind=self.item.kind, id="cat")
            data = dict(kind=self.item.kind, offers=[self.offer])
        elif path == "orders/remote":
            data = dict(order=self.remote)
        else:
            assert path == "transactions"
            data = dict(transactions=self.rows, total=len(self.rows), offset=0)
        return httpx.Response(200, json=dict(data, ok=True))

    def bind(self, journal, status=201):
        return bind_existing(self.item, self.order, journal, http_status=status,
                             archived_body=dict(self.request, idempotency_key=self.order.operation_id),
                             receipt=dict(ok=True, duplicate=status == 200,
                                          order=json.loads(json.dumps(dict(self.remote, status="pending", codes=[])),
                                                           parse_float=Decimal)))

    def read(self, journal, release=False):
        return reconcile(self.item, self.order, self.transport, journal, reference="remote", release=release)


@pytest.mark.parametrize("kind,count", [("topups", 1), ("giftcards", 10), ("gamekeys", 2), ("steam-gift", 1)])
def test_preview_only(kind, count):
    f = Fixture(kind, count)
    q = quote(f.item, f.order, f.transport)
    assert q.total == 2.25*count and not (q.auto_allowed or q.supplier_cap_proven or q.funds_reserved)
    assert "00003" not in q.request
    with pytest.raises(ValueError, match="supplier_cap_unproven"):
        create(f.item, f.order, f.transport, reviewed=q, manual_confirmation=True)
    assert poll(f.order, f.transport, reference="remote").state == "unknown"
    assert f.calls == ["offers", "quote"]


@pytest.mark.parametrize("bad", [dict(total_usd=2.51), dict(total_usd="2.25"), dict(unit_price_usd=2),
                                 dict(currency="RUB"), dict(quantity=True), dict(balance=2), dict(can_pay=1),
                                 dict(kind="giftcards"), dict(product_key="other"), dict(partial=True)])
def test_quote_mismatch(bad):
    f = Fixture()
    f.price.update(bad)
    with pytest.raises(ValueError):
        quote(f.item, f.order, f.transport)


@pytest.mark.parametrize("bad", [dict(region="EU"), dict(category_id="x"), dict(offer_id="x"),
                                 dict(ui={"fields": []}), dict(ui={"fields": [dict(
                                     key="password", required=True, type="text")]})])
def test_wrong_offer(bad):
    f = Fixture()
    f.offer.update(bad)
    with pytest.raises(ValueError):
        quote(f.item, f.order, f.transport)
    assert f.calls == ["offers"]


def test_no_credentials_or_extra_fields():
    f = Fixture()
    for key in ["password", "fields.player_id", "cookie", "otp"]:
        with pytest.raises(ValueError):
            quote(replace(f.item, required=(key,)), replace(f.order, fields={key: "fixture"}), f.transport)
    assert not f.calls


@pytest.fixture
def journal(tmp_path):
    module = pytest.importorskip("plugins.order_journal")
    path = tmp_path / "test.sqlite"
    sql = Path(module.__file__).parents[1] / "database/migrations/077_provider_order_journal.sql"
    with sqlite3.connect(path) as db:
        db.executescript(sql.read_text())
    return lambda: module.OrderJournal(path, tenant_id="t", seller_id="s", connection_id="c", provider="bulkepin")


@pytest.mark.parametrize("status", [0, 200, 500])
def test_crash_or_duplicate(journal, status):
    f = Fixture()
    assert f.bind(journal(), status).state == "unknown"
    assert f.bind(journal()).remote_ref is None
    assert f.read(journal())[0].state == "unknown" and not f.calls
    f.order = replace(f.order, unit_cap="3")
    with pytest.raises(ValueError, match="conflict"):
        f.bind(journal())


@pytest.mark.parametrize("change", [dict(params={}), dict(total_usd=2.26), dict(id="other"), dict(partial=True),
                                   dict(status="failed"), dict(status="cancelled"), dict(provider_order_id=None),
                                   dict(codes=["unexpected"]), dict(delivery={"partial": True})])
def test_no_proof(journal, change):
    f = Fixture()
    assert f.bind(journal()).state == "accepted"
    f.remote.update(change)
    assert f.read(journal())[0].state == "unknown"


def test_refund_only_after_exact_credit(journal):
    f = Fixture()
    assert f.bind(journal()).state == "accepted"
    f.remote.update(status="refunded")
    assert f.read(journal())[0].state == "unknown"
    f.rows.append(dict(id="r", order_id="remote", kind="refund", amount_usd=2))
    assert f.read(journal())[0].state == "unknown"
    f.rows[-1]["amount_usd"] = 2.25
    assert f.read(journal())[0].state == "refunded"
    f.calls.clear()
    assert f.read(journal())[0].state == "refunded" and not f.calls


def test_once_only(journal):
    f = Fixture("giftcards", 2)
    assert f.bind(journal()).state == "accepted"
    f.remote["codes"] = ["a", "a"]
    assert f.read(journal(), True)[0].state == "unknown"
    f.remote["codes"] = ["a", "b"]
    assert f.read(journal())[1] == ()
    f.remote["codes"] = ["a", "c"]
    assert f.read(journal(), True)[1] == ()
    f.remote["codes"] = ["a", "b"]
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: f.read(journal(), True)[1], range(8)))
    assert results.count(("a", "b")) == 1 and results.count(()) == 7


def test_port(journal):
    import asyncio
    from modules.procurement_sandbox.contracts import Offer, Product
    f = Fixture()
    product = Product("game", "topups", 1, "pack", "US", "pc", "direct", "v", "terms")
    preview = Offer("bulkepin", "cat:choice", product, 100, 1, 2, "RUB", True, True, True, 1, 5000000000, "test")
    args = f.item, f.order, preview, f.transport
    port = SecondarySupplier(*args)
    assert not asyncio.run(port.quote("cat:choice")).orderable
    assert asyncio.run(port.submit("operation1", preview)).state == "UNKNOWN"
    assert f.bind(journal()).state == "accepted"
    port = SecondarySupplier(*args, reference="remote", journal=journal())
    assert asyncio.run(port.status("operation1")).state == "SUCCESS"


def test_pending_then_complete(journal):
    f = Fixture()
    assert f.bind(journal()).state == "accepted"
    f.remote.update(status="processing")
    assert f.read(journal())[0].state == "pending"
    f.remote.update(status="completed")
    f.rows[0]["order_id"] = "other"
    assert f.read(journal())[0].state == "unknown"
    f.rows[0]["order_id"] = "remote"
    assert f.read(journal())[0].state == "delivered"
    f.calls.clear()
    f.order.fields["player_id"] = "other"
    assert f.read(journal())[0].state == "unknown" and not f.calls


def test_timeout_does_not_dispatch(journal):
    f = Fixture()
    assert f.bind(journal()).state == "accepted"

    def timeout(req):
        f.calls.append(req.method)
        raise httpx.ReadTimeout("lost")

    f.transport = httpx.MockTransport(timeout)
    assert f.read(journal())[0].state == "unknown" and f.calls == ["GET"]
