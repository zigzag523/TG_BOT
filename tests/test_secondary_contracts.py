import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx

from plugins.secondary_contracts import create, poll, quote
from plugins.secondary_models import Item, Order


class Contracts(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.transport = httpx.MockTransport(self.handle)
        self.price = dict(quote="a" * 64, total="2.5000", currency="USDT",
                          cancellation_policy="Final sale", expires_at="2099-01-01T00:00:00Z")
        self.created = dict(order_id=7, reference="ord-7", status="processing", wallet_debited=True)
        self.status = dict(id=7, reference="ord-7", status="completed", wallet_debited=True,
                           total_label="2.5000 USDT", delivery_status="completed", can_reveal=True)
        self.bulk_code = 201
        self.select("gtd", "topups", {"product": "a" * 24, "variant": "b" * 24}, {"player_id": "00003"})

    def select(self, provider, kind, selection, fields, qty=1):
        currency = "USD" if provider == "bulkepin" else "USDT"
        self.item = Item(provider, "sku", "2.50", currency, tuple(fields), kind, selection)
        self.order = Order(provider, "sku", "store-1234", "2.50", currency, fields, qty)
        if provider == "bulkepin":
            self.price = dict(total=2.5 * qty, currency="USD")
            self.created = dict(id=7, status="pending", idempotency_key="store-1234")

    def handle(self, req):
        self.assertEqual(req.url.host, "mock.invalid")
        self.assertNotIn("authorization", req.headers)
        self.calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        route = req.url.path.split("/")[-1]
        data = self.price if route == "quote" else (
            self.created if route in ("orders", "order-create") else self.status)
        if self.item.provider == "gtd":
            data = data.copy()
            if route == "order-status" and json.loads(req.content).get("reveal"):
                data.setdefault("codes", [{"label": "Code", "value": "TEST-FIXTURE-NOT-REDEEMABLE"}])
            return httpx.Response(200, json={"success": True, "data": data})
        return httpx.Response(self.bulk_code if route == "orders" else 200, json=data)

    def confirm(self, q):
        return create(self.item, self.order, self.transport, reviewed=q, manual_confirmation=True)

    def flow(self):
        q = quote(self.item, self.order, self.transport)
        self.assertFalse(q.auto_allowed)
        self.assertNotIn("00003", repr(q))
        result = self.confirm(q)
        self.assertEqual((result.state, result.reference), ("pending", "7"))
        settled = poll(self.order, self.transport, reference=result.reference, kind=self.item.kind)
        self.assertEqual(settled.state, "delivered")
        self.assertNotIn("hidden", repr(settled))
        return q, result

    def test_gtd_pack_and_services(self):
        for kind, selection, fields in [
            ("topups", dict(product="a" * 24, variant="b" * 24), dict(player_id="00003")),
            ("giftcards", dict(product="a" * 24, variant="b" * 24), {}),
            ("steam-topup", dict(currency="USD", amount="5"), dict(steam_login="user")),
            ("steam-gifts", dict(app_id=1, sub_id=2, region="US"), dict(invite_url="https://example.invalid")),
            ("game-keys", dict(offer_id=2), {}),
            ("telegram-stars", dict(catalog_id=2, quantity=50), dict(telegram_username="example")),
            ("telegram-premium", dict(catalog_id=3, quantity=3), dict(telegram_username="example")),
        ]:
            with self.subTest(kind=kind):
                self.select("gtd", kind, selection, fields)
                q, result = self.flow()
                self.assertEqual((q.token, q.client_ref, q.cancellation_policy),
                                 ("a" * 64, "store-1234", "Final sale"))
                self.assertNotIn(q.token, repr(q))
                self.assertEqual(q.expires_at.year, 2099)
                self.assertEqual((result.supplier_reference, result.wallet_debited), ("ord-7", True))
                root = "/api/v1"
                body = dict(fields=fields, client_ref=q.client_ref)
                if "product" in selection:
                    body.update(selection)
                else:
                    root += "/services/" + kind
                    body["selection"] = selection
                expected = [
                    ("POST", root + "/quote", body),
                    ("POST", root + "/order-create", dict(quote=q.token, confirmed=True)),
                    ("POST", root + "/order-status", dict(order_id=7, reveal=False))]
                if kind in ("giftcards", "game-keys"):
                    expected.append(("POST", root + "/order-status", dict(order_id=7, reveal=True)))
                self.assertEqual(self.calls[-len(expected):], expected)

    def test_bulk_manual_only(self):
        for kind, selection, fields, qty in [
            ("topups", dict(category_id="sku", offer_id="12"), dict(player_id="00003"), 1),
            ("giftcards", dict(offer_id="12"), {}, 1),
            ("game_keys", dict(game_id=3, offer_id=12), {}, 1),
            ("steam_topup", dict(amount="1"), dict(steam_login="example"), 1),
            ("steam_gifts", dict(app_id=3), dict(invite_url="https://example.invalid"), 1),
            ("telegram_stars", dict(quantity=50), dict(username="example"), 1),
            ("telegram_premium", dict(months=3), dict(username="example"), 1),
            ("manual", dict(offer_id=3), dict(recipient="example"), 1),
        ]:
            with self.subTest(kind=kind):
                self.select("bulkepin", kind, selection, fields, qty)
                q, _ = self.flow()
                self.assertFalse(q.funds_reserved or q.supplier_cap_proven)
                params = dict(selection, fields=fields) if kind == "topups" else dict(selection, **fields)
                body = dict(kind=kind, product_key="sku", quantity=qty, params=params)
                self.assertEqual(self.calls[-3:], [
                    ("POST", "/api/public/v1/quote", body),
                    ("POST", "/api/public/v1/orders", dict(body, idempotency_key=q.client_ref)),
                    ("GET", "/api/public/v1/orders/7", None)])
                with self.assertRaisesRegex(ValueError, "manual_only"):
                    create(self.item, self.order, self.transport, reviewed=q)

    def test_bulk_duplicates_and_price_drift(self):
        self.select("bulkepin", "giftcards", dict(offer_id=1), {}, 1)
        q = quote(self.item, self.order, self.transport)
        self.bulk_code = 200
        self.assertEqual(self.confirm(q).state, "unknown")
        self.created.update(duplicate=True)
        self.assertEqual(self.confirm(q).state, "pending")
        self.created.update(total=2.51, status="completed")
        self.assertEqual(self.confirm(q).state, "unknown")
        self.created.update(total=2.5, idempotency_key="different")
        self.assertEqual(self.confirm(q).state, "unknown")

    def test_reject_before_create(self):
        q = quote(self.item, self.order, self.transport)
        for bad in (replace(q, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)),
                    replace(q, client_ref="wrong-ref"), replace(q, cancellation_policy="")):
            with self.assertRaises(ValueError):
                self.confirm(bad)
        self.order.fields["player_id"] = "changed"
        with self.assertRaises(ValueError):
            self.confirm(q)
        self.assertEqual(len(self.calls), 1)

    def test_invalid_quotes(self):
        for key, value in [("total", "2.5001"), ("currency", "USD"), ("quote", ""),
                           ("expires_at", "2099-01-01"), ("client_ref", "wrong-ref"),
                           ("total", True), ("available", False), ("cancellation_policy", None)]:
            original = self.price.copy()
            self.price[key] = value
            with self.assertRaises(ValueError):
                quote(self.item, self.order, self.transport)
            self.price = original

    def test_bad_input_never_dispatched(self):
        with self.assertRaisesRegex(ValueError, "mock_only"):
            quote(self.item, self.order, object())
        for change in [dict(operation_id="short"), dict(fields={}), dict(source_id="other"),
                       dict(quantity=True), dict(quantity=2), dict(unit_cap="2.49")]:
            with self.assertRaises(ValueError):
                quote(self.item, replace(self.order, **change), self.transport)
        self.select("bulkepin", "telegram_stars", dict(quantity=49), dict(username="example"))
        with self.assertRaises(ValueError):
            quote(self.item, self.order, self.transport)
        with self.assertRaises(ValueError):
            poll(self.order, self.transport, reference="../orders")
        self.assertEqual(self.calls, [])

    def test_unknown_and_refund(self):
        for status, state in [("refund_pending", "pending"), ("under_review", "unknown"),
                              ("failed", "unknown"), ("cancelled", "unknown"), ("new", "unknown"),
                              ("refunded", "refunded")]:
            self.status.update(status=status, delivery_status="processing")
            self.assertEqual(poll(self.order, self.transport, reference="7").state, state)
        self.assertEqual(poll(self.order, self.transport, reference="8").state, "unknown")

    def test_partial_never_delivered(self):
        for provider in ("gtd", "bulkepin"):
            self.select(provider, "giftcards", dict(product="a" * 24, variant="b" * 24), {})
            self.status.update(partial=True)
            self.assertEqual(poll(self.order, self.transport, reference="7").state, "unknown")

    def test_gtd_requires_documented_ids_and_currency(self):
        for selection in (dict(product="p", variant="v"), dict(product="A" * 24, variant="b" * 24)):
            with self.assertRaises(ValueError):
                quote(replace(self.item, selection=selection), self.order, self.transport)
        with self.assertRaises(ValueError):
            quote(replace(self.item, currency="USD"), replace(self.order, currency="USD"), self.transport)
        self.assertFalse(self.calls)

    def test_gtd_completion_and_price_evidence(self):
        q = quote(self.item, self.order, self.transport)
        self.created.update(status="completed")
        self.assertEqual(self.confirm(q).state, "pending")
        original = self.status.copy()
        for changes in (dict(total_label="2.5001 USDT"), dict(total_label="2.50 USD"),
                        dict(total_label=None), dict(delivery_status=None),
                        dict(wallet_debited=False), dict(total="2.49"), dict(reference=None)):
            self.status = {**original, **changes}
            self.assertEqual(poll(self.order, self.transport, reference="7", kind="topups").state, "unknown")
        self.status = original
        self.assertEqual(poll(self.order, self.transport, reference="7", kind="topups").state, "delivered")
        self.assertEqual(poll(self.order, self.transport, reference="7").state, "unknown")

    def test_gtd_code_receipt_not_inferred(self):
        self.select("gtd", "giftcards", dict(product="a" * 24, variant="b" * 24), {})
        for fields in (dict(can_reveal=False), dict(codes=[]), dict(codes=[{}]), dict(codes=["fake"])):
            with self.subTest(fields=fields):
                self.status = dict(id=7, reference="ord-7", status="completed", wallet_debited=True,
                                   total_label="2.5000 USDT", delivery_status="completed", can_reveal=True)
                self.status.update(fields)
                self.assertEqual(poll(self.order, self.transport, reference="7", kind="giftcards").state, "unknown")
        self.status.pop("codes")
        result = poll(self.order, self.transport, reference="7", kind="giftcards")
        self.assertEqual(result.state, "delivered")
        self.assertNotIn("TEST-FIXTURE", repr(result))

    def test_gtd_reveal_must_match_reference_and_price(self):
        self.select("gtd", "giftcards", dict(product="a" * 24, variant="b" * 24), {})
        for updates in (dict(reference="ord-8"), dict(id=8), dict(total_label="3.0000 USDT"),
                        dict(total_label="2.4000 USDT"),
                        dict(status="refunded", delivery_status="processing", codes=[])):
            def changed(request):
                result = self.handle(request)
                if json.loads(request.content).get("reveal"):
                    envelope = result.json()
                    envelope["data"].update(updates)
                    return httpx.Response(200, json=envelope)
                return result
            self.assertEqual(poll(self.order, httpx.MockTransport(changed), reference="7",
                                  kind="giftcards").state, "unknown")

    def test_gtd_same_decimal_receipt_is_accepted(self):
        self.select("gtd", "giftcards", dict(product="a" * 24, variant="b" * 24), {})
        def same_value(request):
            result = self.handle(request)
            if json.loads(request.content).get("reveal"):
                envelope = result.json()
                envelope["data"]["total_label"] = "2.50 USDT"
                return httpx.Response(200, json=envelope)
            return result
        self.assertEqual(poll(self.order, httpx.MockTransport(same_value), reference="7",
                              kind="giftcards").state, "delivered")

    def test_gtd_duplicate_json_fields_are_ambiguous(self):
        response = httpx.Response(200, content=b'{"success":true,"success":false,"data":{}}')
        transport = httpx.MockTransport(lambda request: response)
        self.assertEqual(poll(self.order, transport, reference="7", kind="topups").state, "unknown")

    def test_gtd_refund_cannot_overrule_completed_delivery(self):
        self.status.update(status="refunded", delivery_status="completed")
        self.assertEqual(poll(self.order, self.transport, reference="7", kind="topups").state, "unknown")

    def test_lost_confirmation_never_retries(self):
        q = quote(self.item, self.order, self.transport)
        attempts = []

        def timeout(request):
            attempts.append(request.url.path)
            raise httpx.ReadTimeout("lost")

        result = create(self.item, self.order, httpx.MockTransport(timeout),
                        reviewed=q, manual_confirmation=True)
        self.assertEqual(result.state, "unknown")
        self.assertEqual(attempts, ["/api/v1/order-create"])


class SharedPort(unittest.IsolatedAsyncioTestCase):
    async def test_shared_types_when_installed(self):
        try:
            from modules.procurement_sandbox.contracts import Offer, Product, Result, Rule, eligible
        except ModuleNotFoundError as exc:
            if exc.name not in ("modules.procurement_sandbox", "modules.procurement_sandbox.contracts"):
                raise
            self.skipTest("shared contracts from #43 not installed")

        from plugins.secondary_port import SecondarySupplier

        product = Product("game", "giftcards", 1, "code", "US", "pc", "code", "v", "terms")
        for provider in ("bulkepin", "gtd"):
            mock = Contracts()
            mock.setUp()
            mock.select(provider, "giftcards", dict(product="a" * 24, variant="b" * 24), {})
            offer = Offer(provider, "sku", product, 100, 1, 2, "RUB", True, True, True,
                          1, 5000000000, "fixture")
            args = (mock.item, mock.order, offer, mock.transport)
            port = SecondarySupplier(*args)
            preview = await port.quote("sku")
            self.assertIsInstance(preview, Offer)
            self.assertFalse(preview.confirmed or preview.orderable)
            route = (provider, "sku")
            rule = Rule(product, (route,), 200, 1000, 5)
            self.assertTrue(eligible(rule, route, offer, 2))
            self.assertFalse(eligible(rule, route, preview, 2))
            self.assertEqual(await port.submit("store-1234", offer), Result("UNKNOWN"))
            self.assertEqual(len(mock.calls), 1)
            port = SecondarySupplier(*args, reference="7")
            self.assertEqual(await port.status("other"), Result("UNKNOWN"))
            for status, expected in [("completed", "SUCCESS"), ("processing", "UNKNOWN"),
                                     ("partial", "UNKNOWN"), ("refunded", "REFUNDED")]:
                mock.status.update(status=status, delivery_status="completed" if status == "completed" else "processing")
                self.assertEqual(await port.status("store-1234"), Result(expected))
