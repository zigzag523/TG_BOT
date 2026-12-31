"""Offline SDK integration. No live credentials or requests."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from PlayerokAPI import Account
from PlayerokAPI.types import Chat, Deal

from core.connections import ClientAuthError, ClientForbidden, ClientRateLimited, ClientTransientError
from core.permissions import Feature
from database.models import Plan
from modules.recreate import RecreateService
from playerok.client import PlayerokClientFactory, _deal_dict
from tests.base import A
from tests.test_bot_service import ServiceBase
from tests.test_connect_flow import KEY
from tests.test_priority1 import nosleep


class TestSdkKey(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch("PlayerokAPI.Account", Account):
            self.client = await PlayerokClientFactory().create(KEY)
        self.addAsyncCleanup(self.client.close)
        self.sdk = self.client._account

    async def test_v2_account_items_deals_chats_and_history(self):
        calls = []

        async def send(request, **kwargs):
            self.assertEqual(str(request.url), "https://public-api.playerok.com/v2/graphql")
            self.assertEqual(request.headers["Authorization"], "Bearer " + KEY)
            op = json.loads(request.content)["operationName"]
            calls.append(op)
            page = {"edges": [], "pageInfo": {"hasNextPage": False}, "totalCount": 0}
            viewer = {"id": "seller", "username": "shop", "balance": {"value": 10, "available": 10, "frozen": 0}}
            return httpx.Response(200, request=request, json={"data": {
                "viewer": viewer, "items": page, "deals": page, "chats": page, "transactions": page,
                "chat": {"id": "chat"}, "chatMessages": page,
            }})

        self.assertFalse(self.sdk.http.client.follow_redirects)
        with patch.object(self.sdk.http.client, "send", send):
            self.assertEqual(await self.client.whoami(), "seller")
            self.assertEqual((await self.client.get_account_snapshot())["username"], "shop")
            self.assertEqual(float((await self.client.get_balance())["available"]), 10)
            await self.client.list_my_items(None, None)
            await self.client.list_my_deals()
            await self.client.list_chats()
            self.assertEqual((await self.client.get_chat("chat"))["messages"], [])
            await self.client.list_transactions()
            self.assertEqual(self.sdk.ws.url, "wss://public-api.playerok.com/v2/graphql")
            self.assertEqual(self.sdk.ws._init_params()["Authorization"], "Bearer " + KEY)
        self.assertTrue({"viewer", "viewerBalance", "MyItemsWithMetrics", "DealsWithUpdatedAt", "Chats"} <= set(calls))

    async def test_item_photos_are_owned_and_from_playerok(self):
        from PlayerokAPI.types import ItemProfile
        from playerok.client import _item_dict

        url = "https://cdn.playerok.com/items/1.jpg?size=small&v=1"
        own = {"id": "i", "user": {"id": "seller"}, "attachment": {"url": url}}
        self.assertEqual(_item_dict(ItemProfile.from_dict(own))["photo_url"], url)
        for bad in ("http://playerok.com/i", "https://playerok.com.evil.org/i", "https://playerok.com@evil.org/i",
                    "javascript:alert(1)", "https://127.0.0.1/i", 'https://playerok.com/i" onclick="x'):
            self.assertIsNone(_item_dict({"attachment": {"url": bad}}).get("photo_url"))

        async def send(request, **kwargs):
            other = {**own, "id": "other", "user": {"id": "stranger"}}
            page = {"edges": [{"node": own}, {"node": other}], "pageInfo": {"hasNextPage": False}}
            return httpx.Response(200, request=request, json={"data": {
                "viewer": {"id": "seller"}, "items": page,
                "item": {"id": "i", "user": {"id": "seller"}, "attachments": [{"url": url}]}}})

        with patch.object(self.sdk.http.client, "send", send):
            rows = (await self.client.list_my_items(None, None))["items"]
            self.assertEqual([(r["id"], r["photo_url"]) for r in rows], [("i", url)])
            self.assertEqual((await self.client.get_item("i"))["photo_url"], url)

    async def test_detail_preserves_own_counters(self):
        async def send(request, **kwargs):
            return httpx.Response(200, request=request, json={"data": {
                "viewer": {"id": "seller"}, "item": {"id": "i", "user": {"id": "seller"},
                "viewsCounter": 400, "dealsCounter": 1}}})

        with patch.object(self.sdk.http.client, "send", send):
            item = await self.client.get_item("i")
            self.assertEqual((item["views_counter"], item["deals_counter"]), (400, 1))

    async def test_listing_create_copy_delete_policy_denies_before_any_io(self):
        from core.connections import ClientValidationError

        # The SDK exposes these methods, but Playerok sale terms forbid software
        # creating/deleting new listings. Even remote drafts are new listings.
        valid = {"game_category_id": "cat", "obtaining_type_id": "obt",
                 "name": "Draft", "price": 10, "description": "", "attachments": [b"fixture"]}
        snapshot = {"id": "i", "category_id": "cat", "obtaining_id": "obt",
                    "name": "Copy", "price": 10, "description": "", "attributes": {},
                    "fields": [], "photo_urls": ["https://cdn.playerok.com/photo.jpg"]}
        with (patch.object(self.sdk.http.client, "send", new_callable=AsyncMock) as send,
              patch("httpx.AsyncClient.get", new_callable=AsyncMock) as download,
              patch.object(self.client, "_api_call", new_callable=AsyncMock,
                           side_effect=AssertionError("policy denied before API")) as api,
              patch.object(self.client, "get_item", new_callable=AsyncMock,
                           side_effect=AssertionError("policy denied before read")) as read):
            calls = [(self.client.create_item, (payload,))
                     for payload in (valid, {}, None, {"quantity": False})]
            calls += [(self.client.create_recreated_item, (payload,))
                      for payload in (snapshot, {}, None, {"quantity": False},
                                      {"id": "old", "blockers": ["legacy"]})]
            calls += [(self.client.remove_item, ("i", status))
                      for status in (None, "APPROVED", "DRAFT", "PENDING", "SOLD", "REMOVED", "")]
            for method, args in calls:
                with self.subTest(method=method.__name__, args=args):
                    with self.assertRaisesRegex(ClientValidationError, "правила"):
                        await method(*args)
            send.assert_not_called()
            download.assert_not_called()
            api.assert_not_called()
            read.assert_not_called()

    async def test_quantity_listing_readable_but_never_copied_or_repriced(self):
        from PlayerokAPI.types import Item, ItemProfile
        from core.connections import ClientValidationError
        from core.listing_safety import QuantityItemError
        from playerok.client import _item_dict

        marker = {"minOrder": 5, "step": "ONE", "stepPriceMinor": 100, "stock": 0, "unitName": "pcs"}
        row = {"id": "i", "user": {"id": "seller"}, "price": 5, "name": "pack",
               "status": "APPROVED", "quantity": marker}
        for factory in (Item.from_dict, ItemProfile.from_dict, dict):
            self.assertEqual(_item_dict(factory(row))["quantity"], marker)
            self.assertIsNone(_item_dict(factory(dict(row, quantity=None))).get("quantity"))
            for value in ({}, 0, False, {"minOrder": 0}):
                self.assertIsNotNone(_item_dict(factory(dict(row, quantity=value))).get("quantity"))
        calls = []

        async def send(request, **kwargs):
            body = json.loads(request.content)
            calls.append(body["operationName"])
            page = {"edges": [{"node": row}], "pageInfo": {"hasNextPage": False}}
            if calls[-1] != "viewer":
                self.assertIn("minOrder step stepPriceMinor stock unitName", body["query"])
            return httpx.Response(200, request=request, json={"data": {
                "viewer": {"id": "seller"}, "items": page, "item": row}})

        with (patch.object(self.sdk.http.client, "send", send),
              patch("httpx.AsyncClient.get") as download):
            page = await self.client.list_my_items(None, None)
            self.assertEqual(page["items"][0]["quantity"], marker)
            self.assertEqual((await self.client.get_item("i"))["quantity"], marker)
            self.assertEqual((await self.client.get_public_item_summary("i"))["quantity"], marker)
            snapshot = await self.client.get_recreate_snapshot("i")
            self.assertIn("Playerok", snapshot["blockers"][0])
            # The policy denial is now unconditional, also covering legacy quantity drafts.
            for source in (snapshot, {"quantity": False}, {"id": "i", "photo_urls": ["fixture"]}):
                with self.assertRaisesRegex(ClientValidationError, "правила"):
                    await self.client.create_recreated_item(source)
            with self.assertRaises(QuantityItemError):
                await self.client.edit_item("i", {"price": 4, "name": "changed"})
            with self.assertRaises(QuantityItemError):
                await self.client.free_priority_status("i", 5)
            with self.assertRaises(QuantityItemError):
                await self.client.publish_item("i", "free")
            with self.assertRaisesRegex(ClientValidationError, "правила"):
                await self.client.remove_item("i", expected_status="APPROVED")
            download.assert_not_called()
        self.assertEqual(set(calls), {"viewer", "MyItemsWithMetrics", "Item"})

    async def test_relist_requires_raw_keep_in_sale_and_explicit_zero_default_wire(self):
        from core.connections import ClientValidationError
        item = {"id": "i", "name": "Existing", "status": "EXPIRED", "price": 10,
                "user": {"id": "seller"}}
        option = {"id": "free", "type": "DEFAULT"}
        writes = []

        async def send(request, **kwargs):
            body = json.loads(request.content)
            op = body["operationName"]
            if op == "viewer":
                data = {"viewer": {"id": "seller"}}
            elif op == "Item":
                data = {"item": item}
            elif op == "ItemPriorityStatuses":
                self.assertEqual(body["variables"], {"itemId": "i", "price": 10.0})
                data = {"itemPriorityStatuses": [option]}
            elif op == "PublishItem":
                writes.append(body["variables"]["input"])
                data = {"publishItem": {**item, "status": "APPROVED"}}
            else:
                self.fail(f"Unexpected SDK operation {op}")
            return httpx.Response(200, request=request, json={"data": data})

        with patch.object(self.sdk.http.client, "send", send):
            # SDK-derived defaults are not evidence when the server omits either field.
            with self.assertRaises(ClientValidationError):
                await self.client.publish_item("i", "free")
            item["keepInSale"] = False
            with self.assertRaises(ClientValidationError):
                await self.client.publish_item("i", "free")
            option["price"] = 0
            with self.assertRaises(ClientValidationError):
                await self.client.publish_item("i", "free", keep_in_sale=True)
            self.assertEqual(writes, [])
            await self.client.publish_item("i", "free")
        self.assertEqual(writes, [{"itemId": "i", "priorityStatuses": ["free"],
                                   "transactionProviderId": "LOCAL"}])

    async def test_quantity_scoped_history_and_detail(self):
        marker = {"quantity": 2, "step": "ONE", "stepPriceMinor": 100, "totalMinor": 200, "unitName": "pcs"}
        row = {"id": "d", "status": "PAID", "direction": "OUT", "quantity": marker,
               "item": {"id": "i", "name": "pack"}, "transaction": {"value": 2}}
        self.assertEqual(_deal_dict(Deal.from_dict(row))["quantity"], marker)
        for malformed in ({}, 0, False, {"quantity": 0}):
            self.assertIsNotNone(_deal_dict(Deal.from_dict(dict(row, quantity=malformed))).get("quantity"))
        self.assertIsNone(_deal_dict(Deal.from_dict(dict(row, quantity=None))).get("quantity"))
        pages = []

        async def send(request, **kwargs):
            body = json.loads(request.content)
            op = body["operationName"]
            data = {"viewer": {"id": "seller"}}
            if op != "viewer":
                self.assertIn("quantity { quantity step stepPriceMinor totalMinor unitName }", body["query"])
                if op == "DealsWithUpdatedAt":
                    variables = body["variables"]
                    if variables["filter"] != {"userId": "seller", "direction": "OUT"}:
                        return httpx.Response(403, request=request)
                    pages.append(variables["pagination"])
                    data = {"deals": {"edges": [{"node": row}], "pageInfo": {
                        "hasNextPage": len(pages) == 1, "endCursor": "next"}}}
                else:
                    self.assertEqual(op, "DealWithUpdatedAt")
                    data = {"deal": row}
            return httpx.Response(200, request=request, json={"data": data})

        with (patch.object(self.sdk.http.client, "send", send),
              patch.object(self.client, "_deals_from_chats") as fallback):
            page = await self.client.list_my_deals(first=100)
            self.assertEqual(page["items"][0]["quantity"], marker)
            self.assertTrue(page["has_next"])
            self.assertFalse((await self.client.list_my_deals(page["end_cursor"], 50))["has_next"])
            self.assertEqual((await self.client.get_deal("d"))["quantity"], marker)
            for method in (self.client.mark_deal_sent, self.client.confirm_deal):
                with self.assertRaises(ClientTransientError):
                    await method("d")
            fallback.assert_not_called()
        self.assertEqual(pages, [{"first": 24, "after": None}, {"first": 24, "after": "next"}])

    async def test_history_requires_identity(self):
        with (patch.object(self.sdk, "get_me", return_value=SimpleNamespace(id=None)),
              patch.object(self.sdk.http.client, "send") as send):
            with self.assertRaises(ClientTransientError):
                await self.client.list_my_deals()
            send.assert_not_called()

    async def test_public_competitor_requires_other_owner_and_exact_slug(self):
        slug = "abcdef123456-offer"
        row = {"id": "item", "slug": slug, "name": "Product", "price": 100,
               "status": "APPROVED", "user": {"id": "other"}, "description": "PRIVATE"}
        calls = []

        async def send(request, **kwargs):
            self.assertEqual(str(request.url), "https://public-api.playerok.com/v2/graphql")
            body = json.loads(request.content)
            calls.append(body["operationName"])
            if calls[-1] == "Item":
                self.assertEqual(body["variables"]["slug"], slug)
            return httpx.Response(200, request=request, json={"data": {"viewer": {"id": "seller"}, "item": row}})

        with patch.object(self.sdk.http.client, "send", send):
            summary = await self.client.get_public_item_summary(slug, require_competitor=True)
            self.assertNotIn("PRIVATE", repr(summary))
            self.assertNotIn("other", repr(summary))
            for change in ({"user": {"id": "seller"}}, {"user": None}, {"status": "SOLD"}, {"slug": "wrong"}):
                before = row.copy()
                row.update(change)
                with self.assertRaises(ValueError):
                    await self.client.get_public_item_summary(slug, require_competitor=True)
                row.update(before)
        self.assertEqual(set(calls), {"viewer", "Item"})

    async def test_seller_pages_and_short_profile_use_only_returned_fields(self):
        calls = []

        async def send(request, **kwargs):
            body = json.loads(request.content)
            op = body["operationName"]
            calls.append(op)
            self.assertNotIn("mutation", body["query"])
            viewer = {"id": "seller", "username": "shop", "email": "PRIVATE",
                      "identities": [{"provider": "PHONE", "remoteId": "PRIVATE", "displayName": "PRIVATE"}]}
            if op == "viewer":
                data = {"viewer": viewer}
            elif op == "viewerBalance":
                data = {"viewer": {"balance": {"available": 0, "frozen": 1}}}
            else:
                self.assertIn(op, ("Testimonials", "Transactions"))
                variables = body["variables"]
                self.assertEqual(variables["filter"], {"userId": "seller"})
                self.assertEqual(variables["pagination"], {"first": 3 if op == "Testimonials" else 2, "after": "start"})
                nodes = ([{"id": "r", "user": {"id": "seller"}, "rating": 5, "status": "APPROVED",
                           "deal": {"id": "deal", "direction": "OUT", "status": "CONFIRMED"}},
                          {"id": "removed", "text": "PRIVATE", "rating": 3, "status": "REMOVED"},
                          {"id": "wrong", "user": {"id": "other"}, "status": "APPROVED", "text": "PRIVATE"}]
                         if op == "Testimonials" else
                         [{"id": "t", "value": 0, "operation": "SELL", "direction": "IN", "status": "CONFIRMED"},
                          {"id": "missing", "fee": 0, "description": "PRIVATE"}])
                data = {op.lower(): {"edges": [{"node": n} for n in nodes], "totalCount": 10,
                                     "pageInfo": {"hasNextPage": True, "endCursor": "next"}}}
            return httpx.Response(200, request=request, json={"data": data})

        with patch.object(self.sdk.http.client, "send", send):
            account = await self.client.get_account_snapshot()
            self.assertEqual(account, {"id": "seller", "username": "shop", "phone_linked": True})
            self.assertEqual((await self.client.get_balance())["available"], "0")
            reviews = await self.client.list_my_reviews("start", first=3)
            wallet = await self.client.list_transactions("start", first=2)
        for page in (reviews, wallet):
            self.assertTrue(page["has_next"])
            self.assertEqual(page["end_cursor"], "next")
            self.assertNotIn("PRIVATE", repr(page))
        self.assertEqual(reviews["items"][0]["deal_id"], "deal")
        self.assertEqual([r["id"] for r in reviews["items"]], ["r", "removed"])
        self.assertEqual(wallet["items"][0]["value"], "0")
        self.assertEqual(wallet["items"][1]["value"], "")
        self.assertEqual(wallet["items"][1]["fee"], "0")
        self.assertEqual(calls.count("Transactions"), 1)

    async def test_seller_endpoint_permissions_are_not_replayed(self):
        # Advance through the adapter's shared post-429 cooldown without real sleeps.
        now = 0.0

        async def advance(seconds):
            nonlocal now
            now += seconds

        self.client._monotonic = lambda: now
        self.client._sleep = advance
        for code, kind in ((401, ClientAuthError), (403, ClientForbidden), (429, ClientRateLimited)):
            async def send(request, **kwargs):
                if json.loads(request.content)["operationName"] == "viewer":
                    return httpx.Response(200, request=request, json={"data": {"viewer": {"id": "seller"}}})
                return httpx.Response(code, request=request, json={"message": KEY})

            for read in (self.client.list_transactions, self.client.list_my_reviews, self.client.get_balance):
                with patch.object(self.sdk.http.client, "send", side_effect=send) as http:
                    with self.assertRaises(kind) as caught:
                        await read()
                    self.assertNotIn(KEY, str(caught.exception))
                    operations = [json.loads(call.args[0].content)["operationName"] for call in http.await_args_list]
                    expected = {self.client.get_balance: "viewerBalance", self.client.list_transactions: "Transactions",
                                self.client.list_my_reviews: "Testimonials"}[read]
                    first_lookup = code == 401 and read == self.client.list_transactions
                    self.assertEqual(operations, ["viewer", expected] if first_lookup else [expected])

    async def test_statuses_do_not_replay_or_leak(self):
        for status, kind in [(401, ClientAuthError), (403, ClientForbidden),
                             (503, ClientTransientError), (429, ClientRateLimited)]:
            async def send(request, **kwargs):
                return httpx.Response(status, request=request, json={"message": KEY})
            with patch.object(self.sdk.http.client, "send", side_effect=send) as transport:
                with self.assertRaises(kind) as result:
                    await self.client.whoami()
                self.assertEqual(transport.await_count, 2 if status == 503 else 1)  # SDK short viewer fallback
                self.assertNotIn(KEY, str(result.exception))

    async def test_foreign_socket_gets_no_init_frame(self):
        socket = AsyncMock()
        socket.request = SimpleNamespace(headers={"Host": "example.org"}, path="/v2/graphql")
        with patch("websockets.asyncio.client.connect.__await__", lambda _: self._socket(socket).__await__()):
            with self.assertRaises(ClientAuthError):
                await self.sdk.ws._connect()
        socket.send.assert_not_awaited()
        socket.close.assert_awaited_once()

    async def _socket(self, value):
        return value

    async def test_listener_delivers_only_resolved_inbound_message(self):
        rows = [
            {"id": "unknown", "text": "lost", "user": {"id": "buyer"}},
            {"id": "system", "text": "{{ITEM_SENT}}", "user": {"id": "buyer"}, "deal": {"id": "deal"}},
            {"id": "notice", "text": "{{ITEM_SENT}}", "user": {"id": "buyer"}},
            {"id": "mine", "text": "outgoing", "user": {"id": "seller"}},
            {"id": "incoming", "text": "hello", "user": {"id": "buyer"}},
        ]

        async def subscribe(query, variables, *, operation_name):
            if operation_name == "chatMessageCreated":
                for row in rows:
                    yield {"chatMessageCreated": row}
            await asyncio.Event().wait()

        # Real SDK ChatLookup must match message IDs, never guess by sender.
        pages = [[]] + [[Chat.from_dict({"id": "chat-" + row["id"], "lastMessage": row})]
                        for row in rows[1:]]
        received = []
        delivered = asyncio.Event()

        async def on_message(message):
            received.append(message)
            if message["id"] == "incoming":
                delivered.set()

        with (patch.object(self.sdk.ws, "subscribe", subscribe),
              patch.object(self.sdk, "get_me", return_value=SimpleNamespace(id="seller")),
              patch("PlayerokAPI.updater.chat_lookup.RETRY_DELAYS", (0,)),
              patch.object(self.sdk.chats, "search", side_effect=pages) as search,
              patch.object(self.sdk.chats, "send") as send):
            task = asyncio.create_task(self.client.run_deal_events(AsyncMock(), on_message))
            try:
                await asyncio.wait_for(delivered.wait(), 3)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(search.await_count, len(rows))
            send.assert_not_called()
        self.assertEqual([(m["id"], m["chat_id"], m["author_id"], m["text"]) for m in received],
                         [("incoming", "chat-incoming", "buyer", "hello")])

    async def test_removed_item_rating_has_no_request_or_synthetic_value(self):
        with patch.object(self.sdk.http.client, "send") as send:
            stats = await self.client.get_item_testimonial_stats("item")
            send.assert_not_called()
        self.assertEqual(stats, {"available": False, "reviews_count": None, "rating": None})

    async def test_pinned_sdk_call_shapes(self):
        from inspect import signature
        from operator import attrgetter
        # Positional arguments are represented by underscores. No method is invoked.
        calls = {
            "get_me": "", "get_balance": "", "listener": "events",
            "graphql.execute": "_ _ operation_name auth", "viewer.get_user": "user_id",
            "games.search": "name first after", "games.get": "game_id", "games.get_category": "category_id",
            "games.obtaining_types": "_", "games.data_fields": "_ obtaining_type_id",
            "items.get": "item_id slug", "items.top": "category_id page_size",
            "items.official": "category_id page_size", "items.search": "user_id status first after category_id game_id",
            "items.create": "game_category_id name price description obtaining_type_id data_fields keep_in_sale fields attachments",
            "items.update": "_ _", "items.priority_statuses": "_ item_id", "items.remove": "_",
            "items.publish": "_ priority_statuses", "items.promote": "_ priority_statuses transaction_provider_id",
            "deals.search": "filter first after", "deals.get": "_", "deals.problem_types": "finished",
            "deals.report_problem": "_ _ _", "deals.update": "_ _",
            "chats.search": "first after", "chats.get": "_", "chats.messages": "_ limit",
            "chats.mark_read": "_", "chats.send": "_ text images",
            "testimonials.search": "filter first after", "transactions.search": "filter first after",
        }
        for path, shape in calls.items():
            with self.subTest(path=path):
                args = shape.split()
                signature(attrgetter(path)(self.sdk)).bind(*([None] * args.count("_")),
                                                           **dict.fromkeys(set(args) - {"_"}))

    async def test_mark_all_stops_at_rejected_write(self):
        for status, kind in ((401, ClientAuthError), (403, ClientForbidden), (429, ClientRateLimited)):
            ops = []

            async def send(request, **kwargs):
                op = json.loads(request.content)["operationName"]
                ops.append(op)
                if op == "Chats":
                    page = {"edges": [{"node": {"id": c, "unreadMessagesCounter": 1}} for c in ("a", "b")],
                            "pageInfo": {"hasNextPage": False}}
                    return httpx.Response(200, request=request, json={"data": {"chats": page}})
                return httpx.Response(status, request=request, json={"message": KEY})

            with patch.object(self.sdk.http.client, "send", send), self.assertRaises(kind):
                await self.client.mark_all_chats_read()
            self.assertEqual(ops, ["Chats", "MarkChatAsRead"])

    async def test_chat_restrictions_and_missing_counters(self):
        marked = {"id": "a"}

        async def send(request, **kwargs):
            return httpx.Response(200, request=request, json={"data": {
                "viewer": {"id": "seller"}, "markChatAsRead": marked,
                "chats": {"edges": [{"node": {"id": "a"}}], "pageInfo": {"hasNextPage": False}},
                "chat": {"id": "a", "isTextingAllowed": False},
                "chatMessages": {"edges": [], "pageInfo": {"hasNextPage": False}},
            }})

        with patch.object(self.sdk.http.client, "send", send):
            chat = await self.client.get_chat("a")
            self.assertIs(chat["texting_allowed"], False)
            self.assertTrue(chat["messages_available"])
            self.assertEqual(await self.client.count_unread_chats(), -1)
            self.assertIsNone((await self.client.list_chats())["items"][0]["unread"])
            self.assertFalse(await self.client.mark_chat_read("a"))
            marked["unreadMessagesCounter"] = 0
            self.assertFalse(await self.client.mark_chat_read("b"))
            self.assertTrue(await self.client.mark_chat_read("a"))

    async def test_repeated_cursor_does_not_repeat_writes(self):
        page = {"items": [{"id": "a", "unread": 1}], "has_next": True, "end_cursor": "same"}
        with patch.object(self.client, "list_chats", AsyncMock(side_effect=[page, page])), \
                patch.object(self.client, "mark_chat_read", AsyncMock(return_value=True)) as mark:
            with self.assertRaises(ClientTransientError):
                await self.client.mark_all_chats_read()
            mark.assert_awaited_once_with("a")

    async def test_webp_upload_denied_before_message_creation(self):
        bodies = []

        async def send(request, **kwargs):
            bodies.append(await request.aread())
            return httpx.Response(403, request=request, json={"message": KEY})

        with patch.object(self.sdk.http.client, "send", send), self.assertRaises(ClientForbidden):
            await self.client.send_message_with_image("chat", b"RIFF0000WEBPfixture")
        self.assertEqual(len(bodies), 1)
        for expected in (b"UploadChatImage", b"image.webp", b"image/webp"):
            self.assertIn(expected, bodies[0])


class TestMaskedOldItem(ServiceBase):
    def test_preview_recreate_explains_manual_replacement_without_marketplace_writes(self):
        self.give(A, Plan.ULTRA)
        item_id = "00000000-0000-4000-8000-000000000001"
        self.svc.recreate = RecreateService(nosleep, clock=lambda: self.now)
        item = {
            "id": item_id, "user": {"id": "seller"}, "name": "Example item",
            "description": "Example description", "price": 100, "status": "APPROVED",
            "approvalDate": "2026-11-01T00:00:00Z", "quantity": None,
            "category": {"id": "category"}, "obtainingType": {"id": "obtaining"},
            "attachments": [{"url": "https://example.invalid/image.jpg"}],
            "attributes": {"region": "eu"}, "dataMask": {"masked": True, "canReveal": True},
            "dataFields": [
                {"id": "other", "type": "ITEM_DATA", "label": "Сервер", "value": "EU"},
                {"id": "delivery-value", "type": "ITEM_DATA", "label": "Вход", "required": True,
                 "hidden": True, "copyable": True, "value": "••••"},
            ],
        }
        queries = []

        async def send(request, **kwargs):
            operation = json.loads(request.content)["operationName"]
            queries.append(operation)
            self.assertIn(operation, {"viewer", "Item"})
            return httpx.Response(200, request=request, json={"data": {
                "viewer": {"id": "seller"}, "item": item}})

        async def scenario():
            with patch("PlayerokAPI.Account", Account):
                client = await PlayerokClientFactory().create(KEY)
            try:
                ctx = self.svc.perms.authorize(A, Feature.RECREATE_ITEMS)
                with (patch.object(client._account.http.client, "send", send),
                      patch.object(self.svc, "_api", return_value=(ctx, 1, client)),
                      patch.object(self.svc.recreate, "find_older_than", return_value=(
                          [{"id": item_id, "name": item["name"], "remaining_days": 0,
                            "approval_date": item["approvalDate"]}], 1, False))):
                    snapshot = await client.get_recreate_snapshot(item_id)
                    self.assertEqual(snapshot["category_id"], "category")
                    self.assertEqual(snapshot["attributes"], {"region": "eu"})
                    self.assertEqual(snapshot["fields"], [{"fieldId": "other", "value": "EU"}])
                    preview = await self.svc.miniapp_recreate_preview(A)
                    self.assertFalse(preview["can_confirm"])
                    self.assertEqual(preview["confirmation_token"], "")
                    with self.assertRaisesRegex(ValueError, "recreate_preview_missing"):
                        await self.svc.miniapp_recreate_confirm(A, preview["confirmation_token"])
                self.assertIn("Playerok скрыл данные для выдачи", preview["message"])
                self.assertIn("Замена из Excel", preview["message"])
                self.assertIn("старая карточка сохранена", preview["message"])
                self.assertNotIn("••••", preview["message"])
                self.assertIsNone(ctx.scope.recreate_get(item_id))
                self.assertEqual(set(queries), {"viewer", "Item"})
            finally:
                await client.close()

        asyncio.run(scenario())
