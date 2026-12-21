import asyncio
import types
import unittest
from datetime import timedelta

from core.connections import ClientAuthError, ClientRateLimited, ClientTransientError
from modules.statistics import build_report

from tests.test_listener import EvClient, EvFactory, ListenerBase, deal, until


class BalClient(EvClient):
    balances, errors = {}, {}

    async def get_balance(self):
        if self.errors.get(self.creds):
            raise self.errors[self.creds]
        return self.balances[self.creds] if isinstance(self.balances[self.creds], dict) else {"available": self.balances[self.creds]}


class BalFactory(EvFactory):
    async def create(self, creds):
        self.calls.append(creds)
        return BalClient(creds, self.runs.setdefault(creds, []), self.history)


class TestBalance(ListenerBase):
    def setUp(self):
        super().setUp()
        BalClient.balances, BalClient.errors = {"tokA": {"value": "1500", "available": "1234.5", "frozen": "265.5", "withdrawable": "1200", "pending_income": "0"}, "tokB": {"available": "77", "frozen": "0"}}, {}
        self.t = [1000.0]
        self.lm._clock = lambda: self.t[0]
        self.mgr.factory = self.factory = BalFactory()

    def snap(self, tid):
        return self.ctx[tid].scope.get_settings().get("balance")

    async def test_snapshot_saved_shown_and_isolated(self):
        from tests.base import A, B
        await self.lm.start(self.ctx[A], self.cid[A])
        await self.lm.start(self.ctx[B], self.cid[B])
        self.assertTrue(await until(lambda: self.snap(A) and self.snap(B)))
        self.assertEqual((self.snap(A)["available"], self.snap(B)["available"]), ("1234.5", "77"))
        ra, rb = self.report(A), self.report(B)
        self.assertIn("Можно вывести сейчас: 1200 ₽", ra)
        self.assertIn("Заморожено: 265.5 ₽", ra)
        self.assertIn("Доступно: 77 ₽", rb)
        self.assertNotIn("1234.5", rb)

    async def test_report_without_balance(self):
        from tests.base import A
        self.assertIn("Баланс: ещё не получен", self.report(A))

    async def test_ttl_limits_api_calls_and_force_bypasses(self):
        from tests.base import A
        calls = []
        orig = BalClient.get_balance

        async def counting(self_):
            calls.append(1)
            return await orig(self_)
        BalClient.get_balance = counting
        try:
            self.assertTrue(await self.lm.refresh_balance(self.ctx[A], self.cid[A]))
            self.assertFalse(await self.lm.refresh_balance(self.ctx[A], self.cid[A]))      # меньше минуты
            self.t[0] += 61
            self.assertTrue(await self.lm.refresh_balance(self.ctx[A], self.cid[A]))
            self.assertTrue(await self.lm.refresh_balance(self.ctx[A], self.cid[A], force=True))
            self.assertEqual(len(calls), 3)
        finally:
            BalClient.get_balance = orig

    async def test_errors_keep_previous_snapshot(self):
        from tests.base import A
        await self.lm.refresh_balance(self.ctx[A], self.cid[A], force=True)
        first = self.snap(A)
        for err, value in ((ClientRateLimited(), "5"), (ClientTransientError(), "5"), (None, "abc"), (None, "nan")):
            BalClient.errors["tokA"] = err
            BalClient.balances["tokA"] = value
            self.now += timedelta(minutes=1)
            self.assertFalse(await self.lm.refresh_balance(self.ctx[A], self.cid[A], force=True))
            self.assertEqual(self.snap(A), first)


    async def test_incomplete_balance_does_not_replace_frozen_snapshot(self):
        from tests.base import A
        await self.lm.refresh_balance(self.ctx[A], self.cid[A], force=True)
        previous = self.snap(A)
        BalClient.balances["tokA"] = {"available": "1000"}
        self.assertFalse(await self.lm.refresh_balance(self.ctx[A], self.cid[A], force=True))
        self.assertEqual(self.snap(A), previous)

    async def test_auth_error_on_balance_marks_connection(self):
        from tests.base import A, B
        BalClient.errors["tokA"] = ClientAuthError()
        await self.lm.refresh_balance(self.ctx[A], self.cid[A], force=True)
        self.assertEqual(self.ctx[A].scope.get_connection(self.cid[A]).status, "auth_failed")
        self.assertEqual(self.notified[0][0], A)
        await self.lm.refresh_balance(self.ctx[B], self.cid[B], force=True)
        self.assertEqual(self.ctx[B].scope.get_connection(self.cid[B]).status, "active")

    async def test_confirmed_deal_refreshes_balance_and_refresh_all(self):
        from tests.base import A, B
        self.factory.runs["tokA"] = [[deal("d", "PAID"), deal("d", "CONFIRMED")]]
        await self.lm.start(self.ctx[A], self.cid[A])
        await self.lm.start(self.ctx[B], self.cid[B])
        self.assertTrue(await until(lambda: self.snap(A) and self.snap(B)))
        self.assertTrue(await until(lambda: (d := self.ctx[A].scope.get_deal_by_playerok_id("d")) is not None
                                    and d.category == "success"))
        await asyncio.sleep(0.1)                                   # дать обработчику CONFIRMED завершиться
        BalClient.balances.update({"tokA": {"available": "1700", "frozen": "300"},
                                   "tokB": {"available": "80", "frozen": "8"}})
        self.t[0] += 61
        self.assertEqual(await self.lm.refresh_all(), 2)
        self.assertEqual((self.snap(A)["available"], self.snap(B)["available"]), ("1700", "80"))
        self.assertEqual((self.snap(A)["frozen"], self.snap(B)["frozen"]), ("300", "8"))

    async def test_adapter_get_balance(self):
        from playerok.client import PlayerokClient
        mk = lambda me: types.SimpleNamespace(get_me=_async(me))
        c = PlayerokClient(mk(types.SimpleNamespace(balance=types.SimpleNamespace(available=12.5))), None)
        self.assertEqual(await c.get_balance(), {"available": "12.5"})
        full = types.SimpleNamespace(balance=types.SimpleNamespace(
            value=1500, available=1200, frozen=300, withdrawable=1000, pending_income=25))
        self.assertEqual(await PlayerokClient(mk(full), None).get_balance(), {
            "available": "1200", "value": "1500", "frozen": "300", "withdrawable": "1000", "pending_income": "25"
        })

        async def fresh_balance():
            return types.SimpleNamespace(value=244.6, available=5.4, frozen=239.2,
                                         withdrawable=5.4, pending_income=0)
        account = types.SimpleNamespace(get_balance=fresh_balance,
                                        get_me=lambda: (_ for _ in ()).throw(AssertionError("profile fallback used")))
        self.assertEqual(await PlayerokClient(account, None).get_balance(), {
            "value": "244.6", "available": "5.4", "frozen": "239.2",
            "withdrawable": "5.4", "pending_income": "0"
        })

        async def wrapped_balance():
            return {"balance": {"totalBalance": "244.6", "available": "5.4",
                                 "lockedBalance": "239.2"}}
        wrapped = types.SimpleNamespace(get_balance=wrapped_balance)
        self.assertEqual(await PlayerokClient(wrapped, None).get_balance(), {
            "value": "244.6", "available": "5.4", "frozen": "239.2"
        })
        with self.assertRaises(ClientTransientError):
            await PlayerokClient(mk(types.SimpleNamespace(balance=None)), None).get_balance()


    async def test_sdk_balance_missing_frozen_key_is_not_reported_as_zero(self):
        from playerok.client import PlayerokClient

        # PlayerokAPI 0.3.0 sets UserBalance.frozen=0.0 even when the JSON omits it.
        # The retained raw payload must decide whether zero was really returned.
        sdk_balance = types.SimpleNamespace(
            value=1500, available=1200, frozen=0.0, withdrawable=1000, pending_income=0,
            raw={"value": 1500, "available": 1200, "withdrawable": 1000, "pendingIncome": 0},
        )

        async def get_balance():
            return sdk_balance

        async def get_me():
            return types.SimpleNamespace(id="seller", raw={"id": "seller"}, balance=sdk_balance)

        client = PlayerokClient(types.SimpleNamespace(get_balance=get_balance, get_me=get_me), None)
        result = await client.get_balance()
        self.assertEqual(result["available"], "1200")
        self.assertNotIn("frozen", result)

        snapshot = await client.get_account_snapshot()
        self.assertNotIn("frozen", snapshot.get("balance", {}))

        actual_zero = types.SimpleNamespace(
            value=1200, available=1200, frozen=0.0,
            raw={"value": 1200, "available": 1200, "frozen": 0},
        )
        async def get_balance_with_real_zero():
            return actual_zero

        zero_client = PlayerokClient(
            types.SimpleNamespace(get_balance=get_balance_with_real_zero), None,
        )
        self.assertEqual((await zero_client.get_balance())["frozen"], "0")


def _async(value):
    async def fn():
        return value
    return fn


if __name__ == "__main__":
    unittest.main()
