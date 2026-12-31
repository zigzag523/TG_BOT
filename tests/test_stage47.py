import asyncio
from datetime import timedelta
from pathlib import Path

from cryptography.fernet import Fernet

from core.permissions import Feature
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from modules.automation import describe_task
from modules.customer_delivery import CustomerDelivery
from modules.item_sync import ItemSync
from modules.recreate import RecreateService
from modules.recreate_schedule import limits_for
from tests.base import A
from tests.test_bot_service import ServiceBase
from tests.test_priority1 import OldCardClient, nosleep


def run(coro):
    return asyncio.run(coro)


class PagedClient(OldCardClient):
    """Две страницы APPROVED; у второй карточки даты нет — запрашивается ровно один раз."""
    date_calls = 0
    gone = False

    async def list_my_items(self, status, cursor, first=20):
        if status != "APPROVED":
            return {"items": [], "has_next": False, "end_cursor": None}
        if cursor is None:
            return {"items": [{"id": "old", "name": "Old", "status": "APPROVED", "approval_date": "2026-11-10T00:00:00Z"}],
                    "has_next": True, "end_cursor": "c1"}
        items = [] if self.gone else [{"id": "nodate", "name": "N", "status": "APPROVED", "approval_date": None}]
        return {"items": items, "has_next": False, "end_cursor": None}

    async def get_item_approval_date(self, item_id):
        PagedClient.date_calls += 1
        return "2026-11-01T00:00:00Z"


class TestItemCache(ServiceBase):
    def test_cache_dates_fetched_once_and_pruned(self):
        self.give(A, Plan.ULTRA)
        ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)
        svc, client = RecreateService(nosleep, clock=lambda: self.now), PagedClient()
        found, checked, _ = run(svc.find_older_than(client, 5, None, 15, ctx=ctx))
        self.assertEqual([c["id"] for c in found], ["nodate", "old"])        # старые первыми
        run(svc.find_older_than(client, 5, None, 15, ctx=ctx))
        self.assertEqual(PagedClient.date_calls, 1)                          # повторный скан без запросов дат
        client.gone = True
        self.now += timedelta(minutes=5)                                      # время идёт между проходами
        found, _, _ = run(svc.find_older_than(client, 5, None, 15, ctx=ctx))
        self.assertEqual([c["id"] for c in found], ["old"])                  # исчезнувшая карточка убрана из кэша

    def test_item_sync_uses_total_count_when_page_flag_is_false(self):
        self.give(A, Plan.ULTRA)
        ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)
        pages = {
            None: (0, 24, "c1"), "c1": (24, 24, "c2"),
            "c2": (48, 24, "c3"), "c3": (72, 8, None),
        }
        calls = []

        class FullCatalogClient(OldCardClient):
            async def list_my_items(self, status, cursor, first=24):
                calls.append((status, cursor))
                start, count, next_cursor = pages[cursor]
                rows = [{"id": f"item-{i}", "name": f"Item {i}", "status": status,
                         "approval_date": "2026-11-01T00:00:00Z"}
                        for i in range(start, start + count)]
                return {"items": rows, "has_next": False, "end_cursor": next_cursor, "total": 80}

        run(ItemSync(nosleep).run(ctx, FullCatalogClient(), ("APPROVED",)))
        self.assertEqual(len(calls), 4)
        self.assertEqual(ctx.scope.items_cache_count("APPROVED"), 80)

    def test_item_sync_follows_full_page_cursor_when_total_count_is_missing(self):
        self.give(A, Plan.ULTRA)
        ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)
        calls = []

        class FullPageClient(OldCardClient):
            async def list_my_items(self, status, cursor, first=24):
                calls.append(cursor)
                if cursor is None:
                    rows = [{"id": f"item-{i}", "name": f"Item {i}",
                             "status": status, "approval_date": "2026-11-01T00:00:00Z"}
                            for i in range(24)]
                    return {"items": rows, "has_next": False, "end_cursor": "c1"}
                rows = [{"id": f"item-{i}", "name": f"Item {i}",
                         "status": status, "approval_date": "2026-11-01T00:00:00Z"}
                        for i in range(24, 27)]
                return {"items": rows, "has_next": False, "end_cursor": None}

        run(ItemSync(nosleep).run(ctx, FullPageClient(), ("APPROVED",)))
        self.assertEqual(calls, [None, "c1"])
        self.assertEqual(ctx.scope.items_cache_count("APPROVED"), 27)

    def test_item_sync_marks_full_catalog_only_after_all_statuses_complete(self):
        self.give(A, Plan.ULTRA)
        ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)

        class EmptyCatalogClient(OldCardClient):
            async def list_my_items(self, status, cursor, first=24):
                return {"items": [], "has_next": False, "end_cursor": None, "total": 0}

        run(ItemSync(nosleep).run(ctx, EmptyCatalogClient()))
        self.assertTrue(ctx.scope.get_settings().get("own_items_catalog_synced_at"))

    def test_full_item_sync_warms_metrics_snapshot_for_miniapp_analytics(self):
        self.give(A, Plan.ULTRA)
        ctx = self.perms.authorize(A, Feature.RECREATE_ITEMS)

        class MetricsCatalogClient(OldCardClient):
            async def list_my_items(self, status, cursor, first=24):
                return {"items": [{"id": f"item-{status.lower()}", "name": f"Товар {status}",
                                   "price": 100, "status": status, "views_counter": 50,
                                   "deals_counter": 2, "approval_date": "2026-11-01T00:00:00Z"}],
                        "has_next": False, "end_cursor": None, "total": 1}

        run(ItemSync(nosleep).run(ctx, MetricsCatalogClient()))
        snapshot = ctx.scope.latest_item_metric_snapshot()
        self.assertEqual(len(snapshot["items"]), 4)
        self.assertTrue(all(row["views_counter"] == 50 for row in snapshot["items"]))
        self.assertTrue(ctx.scope.get_settings().get("own_items_catalog_synced_at"))

    def test_cache_is_scoped_per_user(self):
        self.give(A, Plan.ULTRA)
        self.give(B := 1002, Plan.ULTRA)
        ctx_a = self.perms.authorize(A, Feature.RECREATE_ITEMS)
        run(ItemSync(nosleep).run(ctx_a, PagedClient(), ("APPROVED",)))
        self.assertEqual(self.scope(B).items_cache_count(), 0)


class TestDefaultTemplate(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "s47", Fernet.generate_key().decode())

    def test_default_fallback_own_priority_and_stock(self):
        self.connect_test_account(A)
        cd, ctx = CustomerDelivery(self.secrets, self.repo, perms=self.perms, manager=self.delivery_manager()), self.perms.authorize(A, Feature.AUTO_DELIVERY)

        class C:
            sent = []

            async def get_item(self, i): return {"id": i}
            async def get_deal(self, d): return DEALS[d]
            async def send_message(self, chat, text): C.sent.append(text)
        deal = lambda n, item: {"direction": "OUT", "status": "PAID", "id": n, "item_id": item, "chat_id": "c"}
        DEALS = {"d1": deal("d1", "x"), "d2": deal("d2", "own"), "d3": deal("d3", "x"), "d4": deal("d4", "x")}

        async def go():
            await cd.add_item(ctx, C(), "*", "GENERAL")
            await cd.add_item(ctx, C(), "own", "OWN")
            await cd.set_limit(ctx, "*", 2)
            client = C()
            self.cache_delivery_client(cd.manager, ctx, client)
            res = [await cd.handle(ctx, client, DEALS[d]) for d in ("d1", "d2", "d3", "d4")]
            self.assertEqual(res, ["sent", "sent", "sent", "no_stock"])      # лимит общего шаблона списывается только им
        run(go())
        self.assertEqual(C.sent, ["GENERAL", "OWN", "GENERAL"])

    def test_template_add_caches_owned_item_name_for_miniapp(self):
        cd = CustomerDelivery(self.secrets, self.repo, perms=self.perms, manager=self.delivery_manager())
        ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY)

        class Client:
            async def get_item(self, item_id):
                return {"id": item_id, "name": "Мой PUBG аккаунт", "price": 1250,
                        "status": "APPROVED"}

        run(cd.add_item(ctx, Client(), "owned-item-1", "private-template-payload"))
        self.assertEqual(ctx.scope.items_cache_names(["owned-item-1"]),
                         {"owned-item-1": "Мой PUBG аккаунт"})
        cached = ctx.scope.items_cache_search("pubg", 10)
        self.assertEqual([row["id"] for row in cached], ["owned-item-1"])

    def test_add_many_dedup_and_bad_id(self):
        cd, ctx = CustomerDelivery(self.secrets, self.repo, perms=self.perms, manager=self.delivery_manager()), self.perms.authorize(A, Feature.AUTO_DELIVERY)

        class C:
            async def get_item(self, i):
                if i == "bad":
                    raise RuntimeError("x")
        rep = run(cd.add_many(ctx, C(), "a, b\nb bad", "TEXT"))
        self.assertEqual(rep["ok"], ["a", "b"])
        self.assertEqual([i for i, _ in rep["failed"]], ["bad"])


class TestLimitsAndTasks(ServiceBase):
    def test_plan_limits(self):
        self.give(A, Plan.START)
        self.assertEqual(limits_for(self.perms.authorize_basic(A)), (5, 15))
        self.assertEqual(limits_for(self.perms.authorize_basic(1)), (30, 500))   # владелец

    def test_describe_task(self):
        class T: id, task_type, enabled, settings = 3, "relist_expired", True, {"interval_minutes": 120, "limit": 5}
        self.assertIn("каждые 2 ч, до 5 шт.", describe_task(T))


class TestDefaultCost(ServiceBase):

    def test_default_cost_priority_and_override(self):
        self.give(A, Plan.PRO)
        scope = self.scope(A)
        with self.db.tx() as c:
            uid = scope.user_id
            for i, (item, price) in enumerate((("x", 100.0), ("y", 200.0)), start=1):
                c.execute("INSERT INTO deals(user_id,playerok_deal_id,item_id,item_name,status,category,price,success_at,"
                          "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (uid, f"d{i}", item, "n", "CONFIRMED", "success", price, "2026-11-30T10:00:00Z",
                           "2026-11-30T10:00:00Z", "2026-11-30T10:00:00Z"))
        self.assertEqual(scope.apply_item_costs({}, 30.0), 2)
        rows = {r["deal_id"]: r for r in scope.list_profit()}
        self.assertEqual(sorted(r["profit"] for r in rows.values()), [70.0, 170.0])
        self.assertEqual(scope.apply_item_costs({"y": 50.0}, 30.0), 1)          # товар важнее общей
        self.assertEqual(sorted(r["profit"] for r in scope.list_profit()), [70.0, 150.0])
        self.assertEqual(scope.apply_item_costs({"y": 50.0}, 40.0), 0)          # история не переоценивается
        self.assertEqual(sorted(r["profit"] for r in scope.list_profit()), [70.0, 150.0])
        self.assertEqual(scope.clear_default_costs(), 0)
        self.assertEqual(len(scope.list_profit()), 2)

    def test_clear_default_costs_is_scoped_to_selected_account(self):
        self.give(A, Plan.PRO)
        base_scope = self.scope(A)
        first = base_scope.add_connection("stage47-acc-1", 3).id
        second = base_scope.add_connection("stage47-acc-2", 3).id
        uid = self.repo.find_user_by_telegram_id(A).id
        first_scope = self.repo.scope(uid, first)
        second_scope = self.repo.scope(uid, second)
        first_scope.record_deal("stage47-deal-1", "CONFIRMED", "Item 1", 100, success_at="2026-11-30T10:00:00Z")
        second_scope.record_deal("stage47-deal-2", "CONFIRMED", "Item 2", 200, success_at="2026-11-30T10:00:00Z")
        self.assertEqual(first_scope.apply_item_costs({}, 20), 1)
        self.assertEqual(second_scope.apply_item_costs({}, 30), 1)
        self.assertEqual(first_scope.clear_default_costs(), 0)
        self.assertEqual(first_scope.list_profit()[0]["cost_price"], 20)
        self.assertEqual(second_scope.list_profit()[0]["cost_price"], 30)

    def test_service_command(self):
        self.give(A, Plan.PRO)
        self.assertIn("✅", self.svc.set_default_cost(A, "150").text)
        self.assertIn("неотрицательное", self.svc.set_default_cost(A, "abc").text)
        self.assertEqual(self.scope(A).get_settings()["cost_default"], 150.0)
        self.assertIn("убрана", self.svc.set_default_cost(A, "off").text)

    def test_balance_shows_total_and_available(self):
        self.give(A, Plan.START)
        scope = self.scope(A)
        scope.update_settings({"balance": {"value": "1500", "available": "1200", "withdrawable": "0",
                                           "frozen": "300", "at": "2026-12-01T11:00:00Z"}})
        from modules.statistics import _balance_line, _timezone_for
        tz, name = _timezone_for(scope)
        text = _balance_line(scope, tz, name)
        self.assertIn("Всего на балансе: 1500", text)
        self.assertIn("Доступно: 1200", text)
