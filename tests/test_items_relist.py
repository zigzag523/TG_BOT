import asyncio
import sys
import types
import unittest
from datetime import timedelta

from bot.service import BotService
from core.connections import ClientAuthError, ClientRateLimited, ClientTransientError, ConnectionManager
from database.models import Plan
from modules.relist import RelistService

from tests.base import A, B
from tests.test_bot_service import ServiceBase


class World:
    def __init__(self):
        self.items = {}            # creds -> {item_id: {...}}
        self.free = {}             # creds -> id бесплатного тарифа или None
        self.publish_calls, self.publish_mode, self.get_error = [], "ok", None

    def add(self, creds, n, status="EXPIRED", prefix="i"):
        d = self.items.setdefault(creds, {})
        for k in range(n):
            d[f"{prefix}{k}"] = {"id": f"{prefix}{k}", "name": f"Товар {prefix}{k}", "price": 100.0, "status": status}


class ItemsClient:
    def __init__(self, creds, world):
        self.creds, self.w, self.list_calls = creds, world, []

    async def whoami(self):
        return "acc-" + self.creds

    async def close(self):
        pass

    def _mine(self, status):
        return [dict(i) for i in self.w.items.get(self.creds, {}).values() if status is None or i["status"] == status]

    async def list_my_items(self, status, cursor, first=20):
        self.list_calls.append((status, cursor))
        rows, start = self._mine(status), int(cursor[1:]) if cursor else 0
        chunk = rows[start:start + first]
        more = start + first < len(rows)
        return {"items": chunk, "has_next": more, "end_cursor": f"c{start + first}" if more else None, "total": len(rows)}

    async def get_item(self, item_id):
        if self.w.get_error:
            raise self.w.get_error
        i = self.w.items[self.creds][item_id]
        return {k: i[k] for k in ("id", "name", "price", "status", "quantity") if k in i}

    async def free_priority_status(self, item_id, price):
        return self.w.free.get(self.creds, "free-1")

    async def edit_item(self, item_id, changes):
        item = self.w.items[self.creds][item_id]
        item.update(changes)
        return dict(item)

    async def publish_item(self, item_id, sid):
        self.w.publish_calls.append((self.creds, item_id, sid))
        mode = self.w.publish_mode
        if mode == "ok":
            self.w.items[self.creds][item_id]["status"] = "APPROVED"
        elif isinstance(mode, Exception):
            raise mode


class ItemsFactory:
    def __init__(self, world):
        self.world = world

    async def create(self, creds):
        return ItemsClient(creds, self.world)


class ItemsBase(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.world = World()
        self.mgr = ConnectionManager(self.repo, self.secrets, ItemsFactory(self.world), self.config)
        self.sleeps = []

        async def fake_sleep(d):
            self.sleeps.append(d)

        self.relist = RelistService(self.repo, sleep=fake_sleep)
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.mgr, self.config, relist=self.relist)
        self.svc.api_pause = 0
        self.ctx = {t: self.perms.authorize_basic(t) for t in (A, B)}
        for t, n in ((A, "A"), (B, "B")):
            self.mgr.add_connection(self.ctx[t], f"tok{n}")
        # После подключения контекст надо перечитать: теперь он закреплён за connection_id.
        self.ctx = {t: self.perms.authorize_basic(t) for t in (A, B)}


class TestItems(ItemsBase):
    async def test_pagination_large_list_and_buttons(self):
        self.world.add("tokA", 45, "APPROVED")
        p1 = await self.svc.items_list(A, "ALL", 1)
        self.assertIn("стр. 1, всего 45", p1.text)
        self.assertEqual(p1.text.count("• "), 20)
        self.assertEqual([k for _, k in p1.menu][:1], ["items_ALL_2"])
        p3 = await self.svc.items_list(A, "ALL", 3)
        self.assertEqual(p3.text.count("• "), 5)
        self.assertEqual([k for _, k in p3.menu][0], "items_ALL_2")             # «назад», вперёд нет
        self.assertNotIn("Вперёд", " ".join(t for t, _ in p3.menu))
        self.assertIn("Страниц меньше", (await self.svc.items_list(A, "ALL", 4)).text)

    async def test_status_filter_and_input_validation(self):
        self.world.add("tokA", 3, "APPROVED", "ok")
        self.world.add("tokA", 2, "EXPIRED", "ex")
        r = await self.svc.items_list(A, "expired")
        self.assertEqual(r.text.count("• "), 2)
        self.assertIn("[EXPIRED]", r.text)
        self.assertEqual((await self.svc.items_list(A, "ALL")).text.count("• "), 5)
        for bad in ("x; DROP", "", "12"):
            if bad:
                self.assertIn("Формат", (await self.svc.items_list(A, bad)).text)
        self.assertIn("стр. 1", (await self.svc.items_list(A, "ALL", "abc")).text)     # мусор вместо страницы -> 1

    async def test_each_user_sees_only_own_items(self):
        self.world.add("tokA", 2, "APPROVED", "a")
        self.world.add("tokB", 1, "APPROVED", "b")
        ra, rb = await self.svc.items_list(A), await self.svc.items_list(B)
        self.assertIn("Товар a0", ra.text)
        self.assertNotIn("Товар b0", ra.text)
        self.assertIn("Товар b0", rb.text)
        self.assertNotIn("Товар a0", rb.text)

    async def test_errors_are_explained(self):
        self.assertIn("🚫", (await self.svc.items_list(5555)).text)
        self.give(5002, Plan.START)
        self.assertIn("/connect", (await self.svc.items_list(5002)).text)
        self.world.get_error = None

        client = await self.mgr.get_client(self.ctx[A])
        async def unbound(*a, **k):
            raise ClientAuthError()
        client.list_my_items = unbound
        self.assertIn("Проверьте нужное подключение", (await self.svc.items_list(A)).text)
        self.assertEqual(self.ctx[A].scope.list_connections()[0].status, "active")
        async def boom(*a, **k):
            error = ClientAuthError()
            error.source_client = client  # real Playerok adapter supplies this provenance
            raise error
        client.list_my_items = boom
        self.assertIn("/reauth", (await self.svc.items_list(A)).text)
        self.assertEqual(self.ctx[A].scope.list_connections()[0].status, "auth_failed")


class TestEditItems(ItemsBase):
    async def test_quantity_keeps_text_edit_but_blocks_price_and_relist(self):
        self.now += timedelta(minutes=1)
        self.give(B, Plan.PRO)
        self.world.add("tokB", 1)
        item = self.world.items["tokB"]["i0"]
        item["quantity"] = 0
        self.assertIn("Количественный", (await self.svc.edit_item(B, "i0", "price", "90")).text)
        self.assertEqual(item["price"], 100)
        self.assertIn("Карточка обновлена", (await self.svc.edit_item(B, "i0", "name", "Updated")).text)
        self.world.add("tokA", 1)
        self.world.items["tokA"]["i0"]["quantity"] = {}
        await self.svc.relist_run(A)
        self.assertFalse(self.world.publish_calls)

    async def test_edit_one_owned_item_for_pro(self):
        self.now += timedelta(minutes=1)
        self.give(B, Plan.PRO)  # более высокий тариф включается сразу, остаток START продолжится после него
        self.world.add("tokB", 1, "APPROVED", "b")
        result = await self.svc.edit_item(B, "b0", "price", "249.50")
        self.assertIn("Карточка обновлена", result.text)
        self.assertEqual(self.world.items["tokB"]["b0"]["price"], 249.5)
        self.assertNotIn("b0", self.world.items.get("tokA", {}))

    async def test_start_cannot_edit_even_with_valid_item_id(self):
        self.world.add("tokA", 1, "APPROVED", "a")
        result = await self.svc.edit_item(A, "a0", "name", "Новое название")
        self.assertIn("доступна с тарифа PRO", result.text)
        self.assertEqual(self.world.items["tokA"]["a0"]["name"], "Товар a0")

    async def test_edit_validation_prevents_api_call(self):
        self.now += timedelta(minutes=1)
        self.give(B, Plan.PRO)
        self.now += timedelta(days=31)
        self.world.add("tokB", 1, "APPROVED", "b")
        for field, value in (("price", "-1"), ("price", "nan"), ("status", "APPROVED"), ("name", "")):
            result = await self.svc.edit_item(B, "b0", field, value)
            self.assertTrue(result.text)
        self.assertEqual(self.world.items["tokB"]["b0"]["name"], "Товар b0")
        self.assertEqual(self.world.items["tokB"]["b0"]["price"], 100.0)


class TestRelist(ItemsBase):
    async def test_find_expired_marks_broken_pagination_as_truncated(self):
        client = await self.mgr.get_client(self.ctx[A])

        async def missing_cursor(status, cursor, first=20):
            return {"items": [], "has_next": True, "end_cursor": None, "total": 50}

        client.list_my_items = missing_cursor
        rows, truncated = await self.relist.find_expired(client)
        self.assertEqual(rows, [])
        self.assertTrue(truncated)

        calls = 0
        async def repeated_cursor(status, cursor, first=20):
            nonlocal calls
            calls += 1
            return {"items": [], "has_next": True, "end_cursor": "same", "total": 50}

        client.list_my_items = repeated_cursor
        rows, truncated = await self.relist.find_expired(client)
        self.assertEqual(rows, [])
        self.assertTrue(truncated)
        self.assertEqual(calls, 2)  # остановились на повторившемся курсоре, не ходим по кругу

    async def test_first_run_one_item_then_up_to_limit_same_cards_free_tariff(self):
        self.world.add("tokA", 8)
        self.assertIn("только 1 товар", (await self.svc.relist_preview(A)).text)
        r1 = await self.svc.relist_run(A)
        self.assertIn("подтверждено: 1", r1.text)
        self.assertEqual(len(self.world.publish_calls), 1)
        r2 = await self.svc.relist_run(A)                                        # после подтверждённого успеха — лимит 5
        self.assertIn("подтверждено: 5", r2.text)
        self.assertEqual(len(self.world.publish_calls), 6)
        self.assertEqual({c[2] for c in self.world.publish_calls}, {"free-1"})
        self.assertEqual(len({c[1] for c in self.world.publish_calls}), 6)       # одна карточка не публикуется дважды
        client = await self.mgr.get_client(self.ctx[A])
        self.assertFalse(any(hasattr(client, n) for n in ("create_item", "delete_item", "remove_item")))

    async def test_no_free_tariff_and_status_changed_are_skipped(self):
        self.world.add("tokA", 2)
        self.world.free["tokA"] = None
        r = await self.svc.relist_run(A)
        self.assertIn("платный не выбираю", r.text)
        self.assertEqual(self.world.publish_calls, [])
        self.assertIsNone(self.ctx[A].scope.relist_get("i0"))
        self.world.free["tokA"] = "free-1"
        client = await self.mgr.get_client(self.ctx[A])
        orig = client.get_item

        async def changed(item_id):
            self.world.items["tokA"][item_id]["status"] = "APPROVED"           # владелец уже перевыставил вручную
            return await orig(item_id)
        client.get_item = changed
        self.assertIn("уже не EXPIRED", (await self.svc.relist_run(A)).text)
        self.assertEqual(self.world.publish_calls, [])

    async def test_unknown_outcome_blocks_repeat_until_checked(self):
        self.world.add("tokA", 3)
        self.world.publish_mode = ClientTransientError()
        r = await self.svc.relist_run(A)
        self.assertIn("исход публикации неизвестен", r.text)
        self.assertIn("остальные товары не тронуты", r.text)
        self.assertEqual(len(self.world.publish_calls), 1)
        self.assertEqual(self.ctx[A].scope.relist_get("i0")["status"], "unknown")
        self.world.publish_mode = "ok"
        r2 = await self.svc.relist_run(A)                                        # меньше 30 минут: i0 заблокирован, идём дальше
        self.assertIn("ещё не подтверждена", r2.text)
        self.assertNotIn("i0", [c[1] for c in self.world.publish_calls[1:]])
        self.now += timedelta(minutes=31)
        self.world.items["tokA"]["i0"]["status"] = "EXPIRED"
        self.world.items["tokA"]["i1"]["status"] = "EXPIRED"
        await self.svc.relist_run(A)
        self.assertEqual(self.ctx[A].scope.relist_get("i0")["status"], "verified")      # проверено и повторено

    async def test_status_unchanged_after_publish_stops_whole_run(self):
        self.world.add("tokA", 3)
        self.world.publish_mode = "same"
        r = await self.svc.relist_run(A)
        self.assertIn("статус не изменился", r.text)
        self.assertEqual(len(self.world.publish_calls), 1)
        self.assertEqual(self.ctx[A].scope.relist_get("i0")["status"], "unknown")
        self.assertIsNone(self.ctx[A].scope.relist_get("i1"))

    async def test_rate_limit_and_auth_errors(self):
        self.world.add("tokA", 3)
        self.world.publish_mode = ClientRateLimited()
        r = await self.svc.relist_run(A)
        self.assertIn("лимит запросов", r.text)
        self.assertEqual(len(self.world.publish_calls), 1)
        self.world.publish_mode = ClientAuthError()
        self.world.publish_mode.source_client = await self.mgr.get_client(self.ctx[A])
        self.assertIn("/reauth", (await self.svc.relist_run(A)).text)
        self.assertEqual(self.ctx[A].scope.list_connections()[0].status, "auth_failed")

    async def test_stop_requires_access_and_only_marks_an_active_run(self):
        idle = self.svc.relist_stop(A)
        self.assertIn("не выполняется", idle.text.lower())
        self.assertNotIn(A, self.svc._relist_stop)
        denied = self.svc.relist_stop(5555)
        self.assertIn("🚫", denied.text)

    async def test_stop_and_double_run(self):
        self.world.add("tokA", 3)
        self.ctx[A].scope.relist_begin("seed")
        self.ctx[A].scope.relist_finish("seed", "verified")                      # снять лимит первого запуска
        client = await self.mgr.get_client(self.ctx[A])
        orig = client.publish_item

        async def slow(item_id, sid):
            await orig(item_id, sid)
            self.svc.relist_stop(A)                                              # владелец нажал стоп во время работы
            await asyncio.sleep(0.05)
        client.publish_item = slow
        task = asyncio.create_task(self.svc.relist_run(A))
        await asyncio.sleep(0.01)
        self.assertIn("уже выполняется", (await self.svc.relist_run(A)).text)
        r = await task
        self.assertIn("Остановлено по вашей команде", r.text)
        self.assertEqual(len(self.world.publish_calls), 1)

    async def test_relist_state_is_per_user_and_checked_later_does_not_lift_limit(self):
        self.world.add("tokA", 2, prefix="s")
        self.world.add("tokB", 2, prefix="s")
        self.ctx[A].scope.relist_begin("s0")
        self.ctx[A].scope.relist_finish("s0", "unknown", "x")
        self.assertIsNone(self.ctx[B].scope.relist_get("s0"))                    # одинаковый ID у другого пользователя
        self.assertTrue(self.ctx[B].scope.relist_begin("s0"))
        self.assertFalse(self.ctx[A].scope.relist_begin("s0"))                   # у A он занят, у B свой
        self.ctx[A].scope.relist_finish("s1", "verified", "checked_later")
        self.assertEqual(self.ctx[A].scope.relist_verified_count(), 0)           # не наш успех — лимит не снимаем

    async def test_tariff_and_connection_required(self):
        self.assertIn("🚫", (await self.svc.relist_preview(5555)).text)
        self.assertIn("🚫", (await self.svc.relist_run(5555)).text)
        self.assertIn("нет", (await self.svc.relist_preview(A)).text.lower())


class TestAdapterItems(unittest.IsolatedAsyncioTestCase):
    async def test_search_owner_filter_priority_and_publish_arguments(self):
        from playerok.client import PlayerokClient
        M = types.SimpleNamespace
        calls = {}

        class Items:
            async def search(self, **kw):
                calls["search"] = kw
                mine = M(id="1", name="Мой", price=10, status=M(value="EXPIRED"), user=M(id="me"), is_mine=None)
                mine2 = M(id="2", name="Мой2", price=20, status="APPROVED", user=None, is_mine=True)
                foreign = M(id="3", name="Чужой", price=1, status="EXPIRED", user=M(id="other"), is_mine=False)
                return M(items=[mine, mine2, foreign], has_next_page=True, end_cursor="cur", total_count=3)

            async def priority_statuses(self, price, item_id):
                calls["prio"] = (price, item_id)
                return [M(id="paid", is_free=False, type=M(value="PREMIUM")), M(id="vip", is_free=True, type=M(value="VIP")),
                        M(id="free", is_free=True, type=M(value="DEFAULT"), raw={"price": 0})]

            async def update(self, item_id, changes):
                calls.setdefault("updates", []).append((item_id, dict(changes)))

            async def publish(self, item_id, **kw):
                calls["publish"] = (item_id, kw)

            async def get(self, **kw):
                calls["get"] = kw
                return M(id="1", name="Мой", price=10, status=M(value="EXPIRED"), user=M(id="me"),
                         raw={"keepInSale": False}, is_mine=None)

        class Account:
            items = Items()

            async def get_me(self):
                return M(id="me")

        c = PlayerokClient(Account(), None)
        page = await c.list_my_items("EXPIRED", "c0", 20)
        self.assertEqual(calls["search"], {"user_id": "me", "status": "EXPIRED", "first": 20, "after": "c0"})
        self.assertEqual([i["id"] for i in page["items"]], ["1", "2"])           # чужой отброшен
        self.assertEqual((page["has_next"], page["end_cursor"], page["total"]), (True, "cur", 3))
        self.assertEqual(await c.free_priority_status("1", 10), "free")           # платный и VIP не выбираются
        self.assertEqual(calls["prio"], (10.0, "1"))
        await c.publish_item("1", "free")
        self.assertEqual(calls["publish"], ("1", {"priority_statuses": ["free"]}))
        self.assertNotIn("updates", calls)
        self.assertEqual(calls["get"], {"item_id": "1"})

    async def test_publish_rechecks_free_status_and_never_updates_keep_in_sale(self):
        from core.connections import ClientValidationError
        from playerok.client import PlayerokClient
        from unittest.mock import AsyncMock

        M = types.SimpleNamespace
        item = M(id="1", name="Item", price=10, status="EXPIRED", user=M(id="me"),
                 keep_in_sale=False, raw={"keepInSale": False})
        free = M(id="free", type="DEFAULT", price=0, is_free=True, raw={"price": 0})
        paid = M(id="paid", type="PREMIUM", price=50, is_free=False, raw={"price": 50})
        items = M(get=AsyncMock(return_value=item), priority_statuses=AsyncMock(return_value=[free, paid]),
                  update=AsyncMock(), publish=AsyncMock())
        client = PlayerokClient(M(items=items, get_me=AsyncMock(return_value=M(id="me"))), None)
        self.assertEqual(await client.free_priority_status("1", 99), "free")
        items.priority_statuses.assert_awaited_once_with(10.0, item_id="1")
        for keep in (True, False):
            with self.assertRaises(ClientValidationError):
                await client.publish_item("1", "paid", keep_in_sale=keep)
        # SDK can return is_free=True even for missing, malformed or rounded prices.
        for price in (None, False, "bad", 0.01, 50):
            free.raw = {} if price is None else {"price": price}
            with self.subTest(price=price), self.assertRaises(ClientValidationError):
                await client.publish_item("1", "free")
        free.raw = {"price": 0}
        for statuses in ([], [paid], [free, free], [free, M(id="free", type="VIP")]):
            items.priority_statuses.return_value = statuses
            with self.assertRaises(ClientValidationError):
                await client.publish_item("1", "free")
        items.priority_statuses.return_value = [free]
        for raw in ({}, {"keepInSale": True}, {"keepInSale": 0}):
            item.raw = raw
            with self.assertRaises(ClientValidationError):
                await client.publish_item("1", "free")
        item.raw = {"keepInSale": False}
        for field, value in (("id", "other"), ("price", None), ("status", "DRAFT"), ("status", "APPROVED")):
            previous = getattr(item, field)
            setattr(item, field, value)
            with self.assertRaises(ClientValidationError):
                await client.publish_item("1", "free")
            setattr(item, field, previous)
        items.update.assert_not_awaited()
        items.publish.assert_not_awaited()
        await client.publish_item("1", "free")
        items.publish.assert_awaited_once_with("1", priority_statuses=["free"])
        items.update.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
