"""Регрессии надёжности Playerok- адаптера: слоты, ретраи, fairness, N+1."""
from __future__ import annotations

import asyncio
import contextlib
import unittest
from types import SimpleNamespace as NS

from core.connections import ClientTransientError
from playerok.client import ApiGate, MAX_DEAL_DETAIL_ENRICH_PER_PAGE, PlayerokClient


class _NetworkError(Exception):
    pass


class ClientReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_write_does_not_wait_while_reads_sleep_between_retries(self):
        release = asyncio.Event()

        async def blocking_sleep(_delay):
            await release.wait()

        client = PlayerokClient(object(), contextlib.AsyncExitStack(), min_request_interval=0,
                                read_retry_attempts=4, sleep=blocking_sleep)

        async def failing_read():
            raise _NetworkError("temporary")

        async def write():
            return "written"

        readers = [asyncio.create_task(client._api_call(failing_read)) for _ in range(3)]
        await asyncio.sleep(0.02)   # читатели заняли первые попытки и ушли в backoff
        try:
            result = await asyncio.wait_for(
                client._api_call(write, retry_on_rate_limit=False), timeout=0.5,
            )
        finally:
            release.set()
            await asyncio.gather(*readers, return_exceptions=True)
        self.assertEqual(result, "written")

    async def test_safe_history_read_is_bounded_to_two_attempts(self):
        calls = {"n": 0}

        async def failing():
            calls["n"] += 1
            raise _NetworkError("temporary")

        client = PlayerokClient(object(), contextlib.AsyncExitStack(), min_request_interval=0,
                                read_retry_attempts=4, sleep=lambda _delay: asyncio.sleep(0))
        with self.assertRaises(ClientTransientError):
            await client._safe_history_read(failing)
        self.assertEqual(calls["n"], 2)

    async def test_api_gate_round_robins_between_lanes(self):
        clock = {"t": 0.0}

        async def fake_sleep(delay):
            clock["t"] += delay
            await asyncio.sleep(0)

        gate = ApiGate(0.5, sleep=fake_sleep, monotonic=lambda: clock["t"])
        order: list[str] = []

        async def call(name, priority, lane):
            await gate.acquire(priority, lane=lane)
            order.append(name)

        tasks = [asyncio.create_task(call(f"a{i}", 3, "A")) for i in range(10)]
        tasks.append(asyncio.create_task(call("b", 0, "B")))
        await asyncio.gather(*tasks)
        self.assertLessEqual(order.index("b"), 2)
        self.assertEqual(order.count("a0") + order.count("b"), 2)

    async def test_deal_enrichment_is_bounded_per_page_and_cached(self):
        class Account:
            def __init__(self):
                self.get_calls = 0
                self.deals = NS(search=self.search, get=self.get)

            async def search(self, **kwargs):
                rows = [NS(id=f"d{i}", status="PAID", direction="OUT",
                           item=NS(id=f"i{i}", name=f"Товар {i}", price=None),
                           created_at="2026-11-01T10:00:00Z") for i in range(20)]
                return NS(items=rows, has_next_page=False, end_cursor=None, total_count=20)

            async def get(self, deal_id):
                self.get_calls += 1
                return NS(id=deal_id, status="PAID", direction="OUT",
                          item=NS(id=f"i{deal_id[1:]}", name="Товар", price=100),
                          transaction=NS(value=100),
                          created_at="2026-11-01T10:00:00Z")

        async def scenario():
            account = Account()
            client = PlayerokClient(account, contextlib.AsyncExitStack(), min_request_interval=0)
            page = await client.list_my_deals()
            self.assertEqual(len(page["items"]), 20)
            self.assertEqual(account.get_calls, MAX_DEAL_DETAIL_ENRICH_PER_PAGE)
            # Повторное обогащение той же сделки берётся из кэша без нового deals.get.
            deal = {"id": "dfresh", "status": "PAID", "direction": "OUT", "item_price": None,
                    "item_name": "", "item_id": ""}
            before = account.get_calls
            await client._enrich_deal_details(deal)
            self.assertEqual(account.get_calls, before + 1)
            self.assertEqual(deal["item_price"], 100)
            again = {"id": "dfresh", "status": "PAID", "direction": "OUT", "item_price": None,
                     "item_name": "", "item_id": ""}
            await client._enrich_deal_details(again)
            self.assertEqual(account.get_calls, before + 1)
            self.assertEqual(again["item_price"], 100)

        await scenario()


if __name__ == "__main__":
    unittest.main()
