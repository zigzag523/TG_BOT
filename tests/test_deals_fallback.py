import asyncio
import contextlib
import unittest
from types import SimpleNamespace as NS

from core.connections import ClientForbidden
from playerok.client import PlayerokClient


class Forbidden(Exception):
    pass


class FakeAccount:
    def __init__(self, deals_error=None):
        item = NS(id="it1", name="Акк", price=1199.0)
        deal = NS(id="d1", status="CONFIRMED", direction="OUT", item=item, user=NS(id="b1"),
                  created_at="2026-12-01T10:00:00Z", updated_at="2026-12-02T10:00:00Z")
        chat = NS(id="c1", deals=[deal], participants=[NS(id="me"), NS(id="b1")])
        in_deal = NS(id="d2", status="CONFIRMED", direction="IN", item=item, user=NS(id="b1"))
        chat2 = NS(id="c2", deals=[in_deal], participants=[])
        self.chats = NS(search=self._search(chat, chat2))
        self.deals = NS(search=self._fail, get=self._fail)

    @staticmethod
    def _search(*chats):
        async def search(first, after):
            return NS(items=list(chats), has_next_page=False, end_cursor=None)
        return search

    @staticmethod
    async def _fail(*a, **k):
        raise Forbidden("403")


class FakeAccountWithFullDetails(FakeAccount):
    def __init__(self):
        super().__init__()
        self.full_deal = NS(
            id="d1", status="CONFIRMED", direction="OUT",
            item=NS(id="it1", name="Акк", price=1199.0, raw_price=1999.0),
            user=NS(id="b1"), transaction=NS(value=1199.0),
            completed_at="2026-12-02T12:15:30.468000+00:00",
            created_at="2026-12-01T10:00:00+00:00", chat_id="c1",
        )
        self.deals.get = self._get

    async def _get(self, deal_id):
        return self.full_deal


class FakeAccountMissingPrice(FakeAccountWithFullDetails):
    def __init__(self):
        super().__init__()
        self.calls = 0
        # Дата есть, но цена в краткой записи отсутствует: всё равно нужен deals.get.
        self.chats = NS(search=self._search(NS(
            id="c1", deals=[NS(id="d1", status="CONFIRMED", direction="OUT",
                               item=NS(id="it1", name="Акк", price=None),
                               created_at="2026-12-01T10:00:00Z",
                               completed_at="2026-12-02T12:15:30Z")],
        )))

    async def _get(self, deal_id):
        self.calls += 1
        return self.full_deal


class DealsFallbackTests(unittest.TestCase):
    def test_chat_fallback_uses_actual_transaction_value_not_current_listing_price(self):
        import playerok.client as client_module
        original = client_module._translate
        client_module._translate = lambda e: ClientForbidden("x") if isinstance(e, Forbidden) else original(e)
        try:
            client = PlayerokClient(FakeAccountWithFullDetails(), contextlib.AsyncExitStack())
            page = asyncio.run(client.list_my_deals())
        finally:
            client_module._translate = original

        sale = page["items"][0]
        self.assertEqual(sale["completed_at"], "2026-12-02T12:15:30.468000+00:00")
        self.assertEqual(sale["item_price"], 1199.0)  # deal.transaction.value, не raw_price/item.price
        self.assertEqual(sale["item_name"], "Акк")
        self.assertEqual(sale["item_id"], "it1")

    def test_missing_price_triggers_full_detail_even_when_completed_at_exists(self):
        import playerok.client as client_module
        original = client_module._translate
        client_module._translate = lambda e: ClientForbidden("x") if isinstance(e, Forbidden) else original(e)
        try:
            account = FakeAccountMissingPrice()
            page = asyncio.run(PlayerokClient(account, contextlib.AsyncExitStack()).list_my_deals())
        finally:
            client_module._translate = original
        self.assertEqual(account.calls, 1)
        self.assertEqual(page["items"][0]["item_price"], 1199.0)

    def test_missing_deal_details_are_loaded_with_bounded_parallelism(self):
        class Account:
            def __init__(self):
                self.active = 0
                self.peak = 0
                self.deals = NS(search=self.search, get=self.get)

            async def search(self, **kwargs):
                rows = [NS(id=f"d{i}", status="PAID", direction="OUT",
                           item=NS(id=f"i{i}", name=f"Товар {i}", price=None),
                           created_at="2026-11-01T10:00:00Z") for i in range(6)]
                return NS(items=rows, has_next_page=False, end_cursor=None, total_count=6)

            async def get(self, deal_id):
                self.active += 1
                self.peak = max(self.peak, self.active)
                await asyncio.sleep(0.02)
                self.active -= 1
                return NS(id=deal_id, status="PAID", direction="OUT",
                          item=NS(id=f"i{deal_id[1:]}", name="Товар", price=100),
                          created_at="2026-11-01T10:00:00Z")

        account = Account()
        async def run():
            client = PlayerokClient(account, contextlib.AsyncExitStack(), min_request_interval=0)
            return await client.list_my_deals()

        page = asyncio.run(run())
        self.assertEqual(len(page["items"]), 6)
        self.assertEqual(account.peak, 3)

    def test_primary_deals_search_also_fills_missing_item_price(self):
        class Account:
            def __init__(self):
                self.deals = NS(search=self.search, get=self.get)
                self.full = NS(id="d9", status="CONFIRMED", direction="OUT",
                    item=NS(id="i9", name="Предмет", price=777), transaction=NS(value=777),
                    created_at="2026-11-01T10:00:00Z", completed_at="2026-11-02T10:00:00Z")
            async def search(self, **kwargs):
                raw = NS(id="d9", status="CONFIRMED", direction="OUT",
                    item=NS(id="i9", name="Предмет", price=None),
                    created_at="2026-11-01T10:00:00Z", completed_at="2026-11-02T10:00:00Z")
                return NS(items=[raw], has_next_page=False, end_cursor=None, total_count=1)
            async def get(self, deal_id):
                return self.full
        page = asyncio.run(PlayerokClient(Account(), contextlib.AsyncExitStack()).list_my_deals())
        self.assertEqual(page["items"][0]["item_price"], 777)

    def test_rolled_back_deal_uses_updated_at_when_sdk_search_omits_logs(self):
        from playerok.client import _deal_dict
        raw = NS(id="r2", status="ROLLED_BACK", direction="OUT",
                 item=NS(id="it2", name="Товар", price=80),
                 transaction=NS(value=75),
                 updated_at="2026-12-02T11:12:13+00:00")
        converted = _deal_dict(raw)
        self.assertEqual(converted["refund_at"], "2026-12-02T11:12:13Z")
        self.assertEqual(converted["item_price"], 75)

    def test_deals_query_selects_updated_at_for_rolled_back_history(self):
        calls = []
        raw_deal = {
            "id": "r3", "status": "ROLLED_BACK", "direction": "OUT",
            "updatedAt": "2026-12-03T09:10:11Z",
            "item": {"id": "it3", "name": "Товар", "price": 50},
            "user": {"id": "buyer-3", "username": "buyer"},
            "transaction": {"value": 50}, "chat": {"id": "chat-3"},
        }

        async def execute(query, variables, *, operation_name=None, auth=False):
            calls.append((query, variables, operation_name, auth))
            return {"deals": {"edges": [{"node": raw_deal}],
                              "pageInfo": {"hasNextPage": False, "endCursor": None},
                              "totalCount": 1}}

        async def get_me():
            return NS(id="seller")

        account = NS(deals=NS(), graphql=NS(execute=execute), get_me=get_me)
        page = asyncio.run(PlayerokClient(account, contextlib.AsyncExitStack()).list_my_deals(first=20))
        self.assertEqual(len(page["items"]), 1)
        self.assertEqual(page["items"][0]["refund_at"], "2026-12-03T09:10:11Z")
        self.assertEqual(page["items"][0]["chat_id"], "chat-3")
        self.assertIn("updatedAt", calls[0][0])
        self.assertEqual(calls[0][1]["filter"], {"direction": "OUT", "userId": "seller"})
        self.assertTrue(calls[0][3])

    def test_refund_timestamp_is_extracted_from_deal_event_log(self):
        from enum import IntEnum
        from playerok.client import _deal_dict
        class Events(IntEnum):
            DEAL_CREATED = 1
            DEAL_ROLLED_BACK = 3
        raw = NS(id="r1", status="ROLLED_BACK", direction="OUT", item=NS(id="it", name="Товар", price=12),
                 logs=[NS(event=Events.DEAL_CREATED, created_at="2026-11-01T10:00:00Z"),
                       NS(event=Events.DEAL_ROLLED_BACK, created_at="2026-11-02T11:12:13+00:00")])
        self.assertEqual(_deal_dict(raw)["refund_at"], "2026-11-02T11:12:13Z")

    def test_forbidden_deals_search_falls_back_to_chats(self):
        import playerok.client as client_module
        original = client_module._translate
        client_module._translate = lambda e: ClientForbidden("x") if isinstance(e, Forbidden) else original(e)
        try:
            client = PlayerokClient(FakeAccount(), contextlib.AsyncExitStack())
            page = asyncio.run(client.list_my_deals())
        finally:
            client_module._translate = original
        self.assertEqual([d["id"] for d in page["items"]], ["d1"])           # входящая d2 отброшена
        self.assertEqual(page["items"][0]["chat_id"], "c1")
        self.assertEqual(page["items"][0]["completed_at"], "2026-12-02T10:00:00Z")   # приближение из updated_at
        self.assertIsNone(page["items"][0]["item_price"])  # current listing price is not sale revenue


if __name__ == "__main__":
    unittest.main()
