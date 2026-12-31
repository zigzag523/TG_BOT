"""Offline ProviderPlugin for #161. Requires tests/yupay_mock.sql. No live client or registration."""
import hashlib
import json
import re
from decimal import Decimal
from uuid import UUID, uuid4

import httpx

from core.deal_safety import explicit_payment_time, requires_manual_delivery
from core.permissions import Feature, UserContext
from core.stock_identity import StockBatch, StockImportError
from modules.customer_delivery import MAX_PAYLOAD


def check(ok):
    if not ok:
        raise ValueError("voucher_check_failed")


def money(value):
    check(isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", value))
    return Decimal(value)


def token(value):
    check(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value))
    return value


def public(row):
    return dict(json.loads(row["preview"]), order_id=row["order_id"], state=row["state"],
                actual_usd=row["actual_usd"], lot_id=row["lot_id"])


class MockYuPayVouchers:
    key = "yupay_v2_mock"
    title = "YuPay v2 · локальная проверка"

    def __init__(self, delivery, transport, read_deal):
        check(type(transport) is httpx.MockTransport)
        self.delivery = delivery
        self.repo = delivery.repo
        self.transport = transport
        self.read_deal = read_deal  # synchronous local Playerok fixture, never supplied by the buyer

    async def _request(self, method, path, body=None):
        # Dispatch directly to the fake. No AsyncClient, sockets, credentials or redirect handling.
        req = httpx.Request(method, "https://mock.invalid/merchant/v2/" + path, json=body)
        return await self.transport.handle_async_request(req)

    def _scope(self, ctx):
        check(ctx.team_role is None and ctx.scope.user_id == ctx.user_id and ctx.scope.connection_id)
        for feature in (Feature.PLUGINS, Feature.AUTO_DELIVERY):
            current = self.delivery.perms.authorize(ctx.telegram_id, feature, audit=False)
            check(current.team_role is None and current.user_id == ctx.user_id
                  and current.scope.connection_id == ctx.scope.connection_id)
        shop = current.scope.get_connection(ctx.scope.connection_id)
        check(shop and shop.status == "active" and shop.credentials_ref and shop.playerok_account_id)
        return current, shop

    async def health(self, ctx: UserContext):
        self._scope(ctx)
        return {"mock": True, "live": False}

    def _binding(self, c, ctx, shop, data):
        item, deal = data["item_id"], data.get("deal_id")
        template = ctx.scope.get_customer_delivery_item(item)
        check(template and template["stock_left"] is None)
        account = shop.playerok_account_id
        scope = (ctx.user_id, shop.id, deal)
        paid = None
        if deal is not None:
            row = c.execute(
                "SELECT paid_at FROM deals WHERE user_id=? AND connection_id=? AND playerok_deal_id=? "
                "AND item_id=? AND status='PAID' AND category='active' AND paid_at_verified=1 "
                "AND paid_at_source='explicit_paid_at' AND refund_at IS NULL AND cancel_at IS NULL "
                "AND success_at IS NULL", (*scope, item)).fetchone()
            check(row)
            paid = row["paid_at"]
            moment = explicit_payment_time(dict(row))
            check(moment and moment <= self.repo.clock())
            snapshot = self.read_deal(account, deal)
            check(snapshot and snapshot.get("id") == deal and snapshot.get("seller_id") == account
                  and snapshot.get("item_id") == item and snapshot.get("status") == "PAID"
                  and not requires_manual_delivery(snapshot)
                  and explicit_payment_time(snapshot) == moment)
            # A reconnect can move a delivery to another connection.
            check(not c.execute("SELECT 1 FROM customer_deliveries WHERE user_id=? AND playerok_deal_id=?",
                                (ctx.user_id, deal)).fetchone())
            check(not c.execute("SELECT 1 FROM customer_delivery_stock_items WHERE user_id=? AND deal_id=?",
                                (ctx.user_id, deal)).fetchone())
        refs = [ctx.telegram_id, account, shop.id, shop.credentials_ref, template["secret_ref"], paid]
        return hashlib.sha256(json.dumps(refs).encode()).hexdigest()

    async def _quote(self, data):
        reply = await self._request("GET", "vouchers/" + data["brand"])
        check(reply.status_code == 200)
        catalog = reply.json()
        brand = catalog["brand"]
        check(brand["slug"] == data["brand"] and brand["region"] == data["region"])
        matches = [s for s in catalog["skus"] if s["sku_id"] == data["sku_id"]]
        check(len(matches) == 1)
        sku = matches[0]
        check(sku["in_stock"] is True and type(sku.get("stock")) is int and sku["stock"] > 0
              and not sku.get("fields") and 0 < money(sku["price_usd"]) <= money(data["max_price"]))
        return sku

    async def _preview(self, ctx, operation, data):
        required = {"item_id", "brand", "sku_id", "region", "max_price"}
        check(required <= data.keys() <= required | {"deal_id", "planned_net_usd"})
        for field in (required - {"max_price"}) | ({"deal_id"} & data.keys()):
            token(data[field])
        check(str(UUID(data["sku_id"])) == data["sku_id"])
        ctx, shop = self._scope(ctx)
        with self.repo.db.tx(write=False) as c:
            c.execute("SELECT 1 FROM mock_vouchers LIMIT 0")  # offline fixture gate
            binding = self._binding(c, ctx, shop, data)
        sku = await self._quote(data)
        margin = None
        if "planned_net_usd" in data:
            margin = str(money(data["planned_net_usd"]) - money(sku["price_usd"]))
        view = dict(data, provider=self.key, quantity=1, currency="USD", stock=sku["stock"],
                    price_usd=sku["price_usd"], denomination=sku["name"], planned_margin_usd=margin)
        with self.repo.db.tx() as c:
            ctx, shop = self._scope(ctx)
            check(binding == self._binding(c, ctx, shop, data))
            args = ctx.user_id, shop.playerok_account_id, operation
            c.execute("INSERT INTO mock_vouchers(order_id,user_id,account,operation,connection_id,sku,deal,"
                      "preview,binding) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,account,operation) DO NOTHING",
                      (uuid4().hex, *args, shop.id, data["sku_id"], data.get("deal_id"),
                       json.dumps(view), binding))
            row = c.execute("SELECT * FROM mock_vouchers WHERE user_id=? AND account=? AND operation=?",
                            args).fetchone()
            check(row["binding"] == binding and json.loads(row["preview"]) == view)
            return public(row)

    def _read(self, c, ctx, operation, oid):
        ctx, shop = self._scope(ctx)
        row = c.execute("SELECT * FROM mock_vouchers WHERE user_id=? AND account=? AND connection_id=? "
                        "AND operation=? AND order_id=?",
                        (ctx.user_id, shop.playerok_account_id, shop.id, operation, oid)).fetchone()
        check(row)
        if row["state"] in ("preview", "uncertain"):
            check(row["binding"] == self._binding(c, ctx, shop, json.loads(row["preview"])))
        return row

    async def execute(self, ctx: UserContext, action: str, payload: dict, operation_key: str):
        token(operation_key)
        ctx, _ = self._scope(ctx)
        if action == "preview":
            return await self._preview(ctx, operation_key, dict(payload))
        check(action in ("approve_mock", "poll") and set(payload) == {"order_id"})
        oid = token(payload["order_id"])
        with self.repo.db.tx(write=False) as c:
            view = public(self._read(c, ctx, operation_key, oid))
        if view["state"] == "preview":
            check(action == "approve_mock")
            sku = await self._quote(view)
            check(sku["price_usd"] == view["price_usd"] and sku["name"] == view["denomination"])
            with self.repo.db.tx() as c:
                row = self._read(c, ctx, operation_key, oid)
                if row["state"] != "preview":
                    return public(row)
                # Commit before dispatch. Even a crash before POST allows only reconciliation.
                claimed = c.execute("UPDATE OR IGNORE mock_vouchers SET state='uncertain' "
                                    "WHERE order_id=? AND user_id=? AND state='preview'", (oid, ctx.user_id))
                if claimed.rowcount != 1:
                    raise ValueError("unresolved_purchase")
            body = {k: view[k] for k in ("order_id", "sku_id", "max_price")}
            try:
                reply = await self._request("POST", "vouchers/orders", body)
                if reply.status_code in (409, 422):
                    code = reply.json()["code"]
                    if (reply.status_code, code) in ((409, "insufficient_deposit"), (422, "price_changed")):
                        return self._finish(ctx, operation_key, oid, code)
                check(200 <= reply.status_code < 300)
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                return dict(view, state="uncertain")
        elif view["state"] != "uncertain":
            return view
        return await self._poll(ctx, operation_key, oid)

    def _finish(self, ctx, operation, oid, state, actual=None):
        with self.repo.db.tx() as c:
            row = self._read(c, ctx, operation, oid)
            if row["state"] == "uncertain":
                c.execute("UPDATE mock_vouchers SET state=?,actual_usd=? WHERE order_id=?", (state, actual, oid))
            return public(self._read(c, ctx, operation, oid))

    async def _poll(self, ctx, operation, oid):
        with self.repo.db.tx(write=False) as c:
            row = self._read(c, ctx, operation, oid)
            if row["state"] != "uncertain":
                return public(row)
        view = public(row)
        try:
            reply = await self._request("GET", "orders/" + oid)
            check(reply.status_code == 200)
            result = reply.json()
            check(result["order_id"] == oid and result["sku_id"] == row["sku"])
            actual = result["price_usd"]
            check(0 < money(actual) <= money(view["max_price"]))
            refund = money(result["refunded_usd"])
            if result["status"] == "failed" and refund == money(actual):
                return self._finish(ctx, operation, oid, "refunded", actual)
            check(result["status"] == "delivered" and result["failure_reason"] is None
                  and refund == 0 and result["paid_at"] and result["delivered_at"])
            delivery = result["delivery"]
            check(delivery["artifact_kind"] == "voucher_code" and delivery["delivered_at"])
            artifact = delivery["artifact"]
            check(isinstance(artifact, dict) and ("code" in artifact) != ("codes" in artifact))
            codes = [artifact["code"]] if "code" in artifact else artifact["codes"]
            check(type(codes) is list and len(codes) == 1)
            code = codes[0]
            check(isinstance(code, str) and 0 < len(code) <= MAX_PAYLOAD
                  and code.strip() == code and code.isprintable())
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return view
        try:
            self._publish(ctx, row, view, actual, code)
        except StockImportError:
            # Another poll may have won. A duplicate from a different purchase
            # leaves this receipt unresolved and never creates a second unit.
            pass
        with self.repo.db.tx(write=False) as c:
            return public(self._read(c, ctx, operation, oid))

    def _publish(self, ctx, row, view, actual, code):
        def link(c, lot_id):
            current = self._read(c, ctx, row["operation"], row["order_id"])
            if current["state"] != "uncertain":
                raise StockImportError("already_reconciled")
            state = "stocked"
            if row["deal"]:
                updated = c.execute(
                    "UPDATE customer_delivery_stock_items SET status='reserved',deal_id=?,"
                    "variant_writer=1,expiry_writer=1 WHERE user_id=? AND connection_id=? "
                    "AND template_item_id=? AND secret_ref=? AND status='available'",
                    (row["deal"], ctx.user_id, row["connection_id"], view["item_id"], batch.refs[0]))
                check(updated.rowcount == 1)
                state = "reserved"
            c.execute("UPDATE mock_vouchers SET state=?,actual_usd=?,lot_id=? WHERE order_id=?",
                      (state, actual, lot_id, row["order_id"]))

        template = ctx.scope.get_customer_delivery_item(view["item_id"])
        batch = StockBatch(ctx.user_id, row["account"], template["secret_ref"], True,
                           self.delivery.secrets, [code], reauthorize=lambda: self._scope(ctx))
        try:
            batch.encrypt()
            ctx.scope.customer_delivery_stock_add(view["item_id"], batch, on_publish=link)
        finally:
            if not batch.committing:
                batch.discard()
