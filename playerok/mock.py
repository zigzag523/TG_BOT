"""Изолированная локальная имитация Playerok для разработки и демонстраций.

Данные хранятся в отдельных mock_* таблицах и не попадают в реальные сделки.
Каждая операция ограничена user_id из проверенного UserContext.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
import uuid

from database.engine import Database
from core.connections import ClientValidationError
from core.listing_safety import PROMOTION_NOTICE
from core.permissions import UserContext
from playerok.ports import PlayerokReadPort


class MockModeDisabled(RuntimeError):
    pass


@dataclass(frozen=True)
class MockDashboard:
    account_name: str
    items_total: int
    items_active: int
    deals_total: int
    deals_completed: int
    messages_unread: int
    revenue: float


class MockPlayerokStore:
    def __init__(self, db: Database):
        self.db = db

    def seed(self, user_id: int, created_at: str) -> bool:
        """Создаёт комплект фиктивных данных один раз для конкретного пользователя."""
        with self.db.tx() as c:
            exists = c.execute(
                "SELECT 1 FROM mock_playerok_items WHERE user_id = ? LIMIT 1", (user_id,)
            ).fetchone()
            if exists:
                return False
            items = [
                ("item-001", "Демо-товар: Starter Pack", 199.0, "APPROVED"),
                ("item-002", "Демо-товар: Premium Account", 450.0, "APPROVED"),
                ("item-003", "Демо-товар: Old Listing", 120.0, "EXPIRED"),
            ]
            deals = [
                ("deal-001", "Starter Pack", "CONFIRMED", 199.0),
                ("deal-002", "Premium Account", "PAID", 450.0),
                ("deal-003", "Starter Pack", "ROLLED_BACK", 199.0),
                ("deal-004", "Old Listing", "FAILED", 120.0),
            ]
            messages = [
                ("message-001", "Покупатель 1", "Здравствуйте! Товар ещё доступен?", 0),
                ("message-002", "Покупатель 2", "Как быстро происходит выдача?", 0),
                ("message-003", "Покупатель 3", "Спасибо, всё получил!", 1),
            ]
            c.executemany(
                "INSERT INTO mock_playerok_items(user_id,mock_item_id,title,price,status,created_at) VALUES (?,?,?,?,?,?)",
                [(user_id, *x, created_at) for x in items],
            )
            c.executemany(
                "INSERT INTO mock_playerok_deals(user_id,mock_deal_id,item_name,status,price,created_at) VALUES (?,?,?,?,?,?)",
                [(user_id, *x, created_at) for x in deals],
            )
            c.executemany(
                "INSERT INTO mock_playerok_messages(user_id,mock_message_id,sender_name,text,is_read,created_at) VALUES (?,?,?,?,?,?)",
                [(user_id, *x, created_at) for x in messages],
            )
        return True

    @staticmethod
    def _item_status(status: Any) -> str:
        # Демо-данные могут быть созданы старой версией с ACTIVE; наружу отдаём
        # тот же статус, что ожидает клиент (APPROVED).
        value = str(status or "").upper()
        return "APPROVED" if value == "ACTIVE" else value

    def list_items(self, user_id: int) -> list[dict[str, Any]]:
        with self.db.tx(write=False) as c:
            rows = c.execute(
                "SELECT mock_item_id AS id,title AS name,price,status,created_at FROM mock_playerok_items WHERE user_id=? ORDER BY id",
                (user_id,),
            ).fetchall()
            return [{**dict(row), "status": self._item_status(row["status"])} for row in rows]

    def list_deals(self, user_id: int) -> list[dict[str, Any]]:
        with self.db.tx(write=False) as c:
            rows = c.execute(
                "SELECT mock_deal_id AS id,item_name,status,price,created_at FROM mock_playerok_deals WHERE user_id=? ORDER BY id",
                (user_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_item(self, user_id: int, item_id: str) -> dict[str, Any] | None:
        with self.db.tx(write=False) as c:
            row = c.execute(
                "SELECT mock_item_id AS id,title AS name,price,status,created_at,description FROM mock_playerok_items "
                "WHERE user_id=? AND mock_item_id=?", (user_id, str(item_id)),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["status"] = self._item_status(item["status"])
            return item

    def get_deal(self, user_id: int, deal_id: str) -> dict[str, Any] | None:
        with self.db.tx(write=False) as c:
            row = c.execute(
                "SELECT mock_deal_id AS id,item_name,status,price,created_at,exact_item_id,paid_at,fee_minor,currency "
                "FROM mock_playerok_deals WHERE user_id=? AND mock_deal_id=?", (user_id, str(deal_id)),
            ).fetchone()
            if row is None:
                return None
            deal = dict(row)
            exact = deal.pop("exact_item_id")
            if exact is not None:
                return {**deal, "direction": "OUT", "item_id": exact, "chat_id": f"mock-chat-{deal['id']}"}
            for key in ("paid_at", "fee_minor", "currency"):
                deal.pop(key)
            item = c.execute(
                "SELECT mock_item_id FROM mock_playerok_items WHERE user_id=? AND title=? LIMIT 1",
                (user_id, deal["item_name"]),
            ).fetchone()
            deal.update({"direction": "OUT", "item_id": item["mock_item_id"] if item else "",
                         "chat_id": f"mock-chat-{deal['id']}"})
            return deal

    def create_item(self, user_id: int, payload: dict[str, Any], created_at: str) -> dict[str, Any]:
        item_id = f"mock-{uuid.uuid4().hex[:16]}"
        title = str(payload.get("name") or "Новый демо-товар")[:140]
        price = float(payload.get("price") or 0)
        description = str(payload.get("description") or "")[:10000]
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO mock_playerok_items(user_id,mock_item_id,title,price,status,created_at,description) "
                "VALUES (?,?,?,?,?,?,?)", (user_id, item_id, title, price, "DRAFT", created_at, description),
            )
        return {"id": item_id, "name": title, "price": price, "status": "DRAFT", "description": description}

    def edit_item(self, user_id: int, item_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {"name", "price", "description"}
        if not changes or set(changes) - allowed:
            raise ValueError("Недопустимые поля демо-карточки.")
        values: dict[str, Any] = {}
        if "name" in changes:
            name = str(changes["name"]).strip()
            if not name or len(name) > 140:
                raise ValueError("Некорректное название демо-карточки.")
            values["title"] = name
        if "price" in changes:
            price = float(changes["price"])
            if price < 0:
                raise ValueError("Некорректная цена демо-карточки.")
            values["price"] = price
        if "description" in changes:
            description = str(changes["description"])
            if len(description) > 10000:
                raise ValueError("Описание демо-карточки слишком длинное.")
            values["description"] = description
        if not values:
            return self.get_item(user_id, item_id)
        with self.db.tx() as c:
            changed = c.execute(
                "UPDATE mock_playerok_items SET "
                "title = CASE WHEN ? THEN ? ELSE title END, "
                "price = CASE WHEN ? THEN ? ELSE price END, "
                "description = CASE WHEN ? THEN ? ELSE description END "
                "WHERE user_id = ? AND mock_item_id = ?",
                ("title" in values, values.get("title"),
                 "price" in values, values.get("price"),
                 "description" in values, values.get("description"),
                 int(user_id), str(item_id)),
            ).rowcount
        return self.get_item(user_id, item_id) if changed else None

    def remove_item(self, user_id: int, item_id: str) -> bool:
        with self.db.tx() as c:
            return c.execute(
                "DELETE FROM mock_playerok_items WHERE user_id=? AND mock_item_id=?",
                (user_id, str(item_id)),
            ).rowcount == 1

    def publish_item(self, user_id: int, item_id: str) -> bool:
        with self.db.tx() as c:
            return c.execute(
                "UPDATE mock_playerok_items SET status='APPROVED' WHERE user_id=? AND mock_item_id=? AND status='EXPIRED'",
                (user_id, str(item_id))).rowcount == 1

    def confirm_deal(self, user_id: int, deal_id: str) -> dict[str, Any] | None:
        with self.db.tx() as c:
            changed = c.execute(
                "UPDATE mock_playerok_deals SET status='CONFIRMED' WHERE user_id=? AND mock_deal_id=? AND status='SENT'",
                (user_id, str(deal_id)),
            ).rowcount
        return self.get_deal(user_id, deal_id) if changed else None

    def mark_deal_sent(self, user_id: int, deal_id: str) -> dict[str, Any] | None:
        with self.db.tx() as c:
            changed = c.execute(
                "UPDATE mock_playerok_deals SET status='SENT' "
                "WHERE user_id=? AND mock_deal_id=? AND status='PAID'",
                (int(user_id), str(deal_id)),
            ).rowcount
        return self.get_deal(user_id, deal_id) if changed else None

    def rollback_deal(self, user_id: int, deal_id: str) -> dict[str, Any] | None:
        with self.db.tx() as c:
            changed = c.execute(
                "UPDATE mock_playerok_deals SET status='ROLLED_BACK' WHERE user_id=? AND mock_deal_id=? AND status IN ('PAID','PENDING','SENT')",
                (user_id, str(deal_id)),
            ).rowcount
        return self.get_deal(user_id, deal_id) if changed else None

    def send_message(self, user_id: int, chat_id: str, text: str, created_at: str) -> bool:
        with self.db.tx() as c:
            self.insert_message(c, user_id, chat_id, text, created_at)
        return True

    @staticmethod
    def insert_message(c, user_id: int, chat_id: str, text: str, created_at: str) -> None:
        """Sandbox delivery may commit the message and its receipt in the same transaction."""
        message_id = f"mock-message-{uuid.uuid4().hex[:16]}"
        c.execute(
            "INSERT INTO mock_playerok_messages(user_id,mock_message_id,sender_name,text,is_read,created_at) "
            "VALUES (?,?,?,?,1,?)", (user_id, message_id, f"Чат {str(chat_id)[:80]}", str(text)[:2000], created_at),
        )

    def list_messages(self, user_id: int) -> list[dict[str, Any]]:
        with self.db.tx(write=False) as c:
            rows = c.execute(
                "SELECT mock_message_id AS id,sender_name,text,is_read,created_at FROM mock_playerok_messages WHERE user_id=? ORDER BY id",
                (user_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def dashboard(self, user_id: int) -> MockDashboard:
        with self.db.tx(write=False) as c:
            items = c.execute(
                "SELECT COUNT(*) total, SUM(CASE WHEN status IN ('APPROVED','ACTIVE') THEN 1 ELSE 0 END) active FROM mock_playerok_items WHERE user_id=?",
                (user_id,),
            ).fetchone()
            deals = c.execute(
                "SELECT COUNT(*) total, SUM(CASE WHEN status='CONFIRMED' THEN 1 ELSE 0 END) completed, SUM(CASE WHEN status='CONFIRMED' THEN price ELSE 0 END) revenue FROM mock_playerok_deals WHERE user_id=?",
                (user_id,),
            ).fetchone()
            unread = c.execute(
                "SELECT COUNT(*) n FROM mock_playerok_messages WHERE user_id=? AND is_read=0", (user_id,)
            ).fetchone()["n"]
            return MockDashboard(
                account_name=f"Демо-магазин #{user_id}",
                items_total=items["total"] or 0,
                items_active=items["active"] or 0,
                deals_total=deals["total"] or 0,
                deals_completed=deals["completed"] or 0,
                messages_unread=unread,
                revenue=float(deals["revenue"] or 0),
            )

    def mark_message_read(self, user_id: int, message_id: str) -> bool:
        with self.db.tx() as c:
            return c.execute(
                "UPDATE mock_playerok_messages SET is_read=1 WHERE user_id=? AND mock_message_id=?",
                (user_id, message_id),
            ).rowcount == 1

    def mark_all_read(self, user_id: int) -> int:
        with self.db.tx() as c:
            return c.execute("UPDATE mock_playerok_messages SET is_read=1 WHERE user_id=? AND is_read=0", (user_id,)).rowcount

    def reset(self, user_id: int) -> None:
        with self.db.tx() as c:
            c.execute("DELETE FROM mock_playerok_messages WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM mock_playerok_deals WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM mock_playerok_items WHERE user_id=?", (user_id,))


class MockPlayerokClient(PlayerokReadPort):
    """Клиент с интерфейсом, похожим на минимальный слой Playerok."""
    def __init__(self, store: MockPlayerokStore, user_id: int):
        self.store = store
        self.user_id = int(user_id)
        self.closed = False

    def _check(self) -> None:
        if self.closed:
            raise RuntimeError("Демо-клиент уже закрыт.")

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def whoami(self) -> str:
        self._check()
        return f"mock-account-{self.user_id}"

    def verified_account_id(self) -> str | None:
        return None if self.closed else f"mock-account-{self.user_id}"

    async def list_items(self) -> list[dict[str, Any]]:
        self._check()
        return self.store.list_items(self.user_id)

    async def get_item(self, item_id: str) -> dict[str, Any]:
        self._check()
        item = self.store.get_item(self.user_id, item_id)
        if item is None:
            raise ValueError("Демо-товар не найден.")
        return {**item, "is_mine": True}

    async def get_item_testimonial_stats(self, item_id: str) -> dict[str, Any]:
        self._check()
        item = self.store.get_item(self.user_id, item_id)
        if item is None:
            raise ValueError("Демо-товар не найден.")
        return {"reviews_count": 0, "rating": None}

    async def list_deals(self) -> list[dict[str, Any]]:
        self._check()
        return self.store.list_deals(self.user_id)

    async def list_my_deals(self, cursor: str | None = None, first: int = 24) -> dict[str, Any]:
        """Страница исходящих демо-сделок в той же форме, что отдаёт реальный адаптер."""
        self._check()
        rows = self.store.list_deals(self.user_id)
        offset = max(0, int(cursor or 0))
        bounded = max(1, min(int(first), 100))
        selected = rows[offset:offset + bounded]
        next_offset = offset + len(selected)
        items = [{
            "id": row["id"],
            "status": row["status"],
            "direction": "OUT",
            "item_name": row["item_name"],
            "item_price": row["price"],
            "price": row["price"],
            "created_at": row["created_at"],
            "completed_at": row["created_at"] if row["status"] == "CONFIRMED" else None,
            "refund_at": None,
            "chat_id": f"mock-chat-{row['id']}",
        } for row in selected]
        has_next = next_offset < len(rows)
        return {"items": items, "has_next": has_next,
                "end_cursor": str(next_offset) if has_next else None, "total": len(rows)}

    async def get_balance(self) -> dict[str, Any]:
        """Баланс демо-аккаунта: только подтверждённые демо-сделки, значения строками.

        В демо-режиме нет замороженных средств, поэтому `frozen` — реальный ноль
        демо-реестра, а не отсутствующее поле реального API.
        """
        self._check()
        dashboard = self.store.dashboard(self.user_id)
        revenue = f"{dashboard.revenue:.2f}"
        return {"value": revenue, "available": revenue, "frozen": "0.00", "withdrawable": revenue}

    async def list_my_items(self, status: str | None, cursor: str | None, first: int = 24) -> dict[str, Any]:
        self._check()
        rows = self.store.list_items(self.user_id)
        if status is not None:
            wanted = "APPROVED" if str(status).upper() == "ACTIVE" else str(status).upper()
            rows = [x for x in rows if str(x.get("status") or "").upper() == wanted]
        offset = int(cursor or 0)
        selected = rows[offset:offset + first]
        next_offset = offset + len(selected)
        return {"items": [{**{k: x[k] for k in ("id", "name", "price", "status")},
                          "created_at": x.get("created_at"), "approval_date": x.get("created_at"),
                          "views_counter": int(x.get("views_counter") or 0),
                          "deals_counter": int(x.get("deals_counter") or 0)} for x in selected],
                "has_next": next_offset < len(rows), "end_cursor": str(next_offset) if next_offset < len(rows) else None,
                "total": len(rows)}

    async def get_public_item_summary(self, item_id: str, *, require_competitor: bool = False) -> dict[str, Any]:
        self._check()
        if require_competitor:
            raise ValueError("invalid_competitor")  # demo inventory is own-only
        item = await self.get_item(item_id)
        return {**item, "views_counter": item.get("views_counter", 0), "deals_counter": item.get("deals_counter", 0)}

    async def get_item_approval_date(self, item_id: str) -> str | None:
        self._check()
        return (await self.get_item(item_id)).get("created_at")

    async def get_recreate_snapshot(self, item_id: str) -> dict[str, Any]:
        self._check()
        item = await self.get_item(item_id)
        return {**item, "approval_date": item.get("created_at"), "category_id": "mock-category",
                "obtaining_id": "mock-obtaining", "attributes": {"mock": True}, "fields": [],
                "photo_urls": ["mock-photo"], "masked": False, "blockers": []}

    async def search_catalog_games(self, query: str | None = None, cursor: str | None = None,
                                   first: int = 24) -> dict[str, Any]:
        games = [
            {"id": "mock-game-steam", "name": "Steam", "slug": "steam", "type": "GAME"},
            {"id": "mock-game-telegram", "name": "Telegram", "slug": "telegram", "type": "APPLICATION"},
            {"id": "mock-game-valorant", "name": "Valorant", "slug": "valorant", "type": "GAME"},
        ]
        if query:
            games = [row for row in games if str(query).casefold() in row["name"].casefold()]
        return {"games": games[:max(1, min(int(first), 24))], "has_next": False, "end_cursor": None, "total": len(games)}

    async def get_catalog_game(self, game_id: str) -> dict[str, Any]:
        title = {"mock-game-steam": "Steam", "mock-game-telegram": "Telegram",
                 "mock-game-valorant": "Valorant"}.get(str(game_id))
        if not title:
            raise ValueError("Демо-игра не найдена.")
        return {"id": str(game_id), "name": title, "type": "GAME",
                "categories": [{"id": f"{game_id}-category", "name": "Пополнение", "parent_id": None}]}

    async def get_catalog_category(self, category_id: str) -> dict[str, Any]:
        return {"id": str(category_id), "name": "Пополнение", "options": []}

    async def get_catalog_obtaining_types(self, category_id: str) -> list[dict[str, Any]]:
        return [{"id": f"{category_id}-direct", "name": "Прямое пополнение",
                 "description": "Демо-способ получения"}]

    async def get_catalog_data_fields(self, category_id: str, obtaining_type_id: str) -> list[dict[str, Any]]:
        return [{"id": "mock-account", "label": "ID аккаунта", "type": "ITEM_DATA",
                 "input_type": "INPUT", "copyable": True, "hidden": False, "required": True}]

    async def get_procurement_listing_observation(self, item_id: str, *, expected_account: str):
        # Demo data can never create authenticated production listing evidence.
        self._check()
        raise ValueError("listing_connection_unverified")

    async def get_item_structure(self, item_id: str) -> dict[str, Any]:
        self._check()
        return {"category_id": "mock-category", "obtaining_id": "mock-obtaining", "attributes": {"options": []}}

    async def create_recreated_item(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        self._check()
        return self.store.create_item(self.user_id, snapshot, self._now())

    async def get_procurement_paid_evidence_availability(self, deal_id: str, *, expected_item: str | None, expected_account: str, before_read: Callable[[], None] | None = None):
        self._check()
        raise ValueError("paid_evidence_scope")

    async def get_deal(self, deal_id: str) -> dict[str, Any]:
        self._check()
        deal = self.store.get_deal(self.user_id, deal_id)
        if deal is None:
            raise ValueError("Демо-сделка не найдена.")
        return deal

    async def send_message(self, chat_id: str, text: str, *, before_send: Callable[[], None] | None = None) -> dict[str, Any]:
        self._check()
        if before_send is not None:
            before_send()
        self.store.send_message(self.user_id, chat_id, text, self._now())
        return {"chat_id": str(chat_id), "status": "SENT"}

    async def edit_item(self, item_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        self._check()
        current = await self.get_item(item_id)
        if "price" in changes and str(current.get("status") or "").upper() == "APPROVED":
            try:
                if float(changes["price"]) > float(current.get("price")):
                    raise ValueError("Повышение цены опубликованной карточки доступно только вручную в Playerok.")
            except (TypeError, ValueError) as error:
                if "доступно только вручную" in str(error):
                    raise
        item = self.store.edit_item(self.user_id, item_id, changes)
        if item is None:
            raise ValueError("Демо-товар не найден.")
        return item

    async def create_item(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._check()
        return self.store.create_item(self.user_id, payload, self._now())

    async def remove_item(self, item_id: str, expected_status: str | None = None) -> bool:
        self._check()
        item = await self.get_item(item_id)
        if expected_status and item.get("status") != str(expected_status).upper():
            return False
        return self.store.remove_item(self.user_id, item_id)

    async def free_priority_status(self, item_id: str, price: Any) -> str | None:
        self._check()
        item = await self.get_item(item_id)
        return "mock-free" if item.get("status") == "EXPIRED" else None

    async def publish_item(self, item_id: str, priority_status_id: str, *, keep_in_sale: bool = False) -> None:
        self._check()
        if keep_in_sale is not False or priority_status_id != "mock-free":
            raise ClientValidationError("Доступна только бесплатная публикация без keepInSale.")
        if not self.store.publish_item(self.user_id, item_id):
            raise ClientValidationError("Бесплатно перевыставляется только собственная истёкшая демо-карточка.")

    async def confirm_deal(self, deal_id: str, *, manual: bool = False) -> dict[str, Any]:
        self._check()
        deal = self.store.confirm_deal(self.user_id, deal_id)
        if deal is None:
            raise ValueError("Подтвердить можно только демо-сделку в статусе SENT.")
        return deal

    async def mark_deal_sent(self, deal_id: str) -> dict[str, Any]:
        self._check()
        current = await self.get_deal(deal_id)
        if current.get("direction") != "OUT":
            raise ValueError("Отправить можно только исходящую демо-сделку.")
        if current.get("status") == "SENT":
            return current
        deal = self.store.mark_deal_sent(self.user_id, deal_id)
        if deal is None:
            raise ValueError("Отправить можно только оплаченную демо-сделку PAID.")
        return deal

    async def rollback_deal(self, deal_id: str) -> dict[str, Any]:
        self._check()
        deal = self.store.rollback_deal(self.user_id, deal_id)
        if deal is None:
            raise ValueError("Вернуть можно только незавершённую исходящую демо-сделку.")
        return deal

    async def get_user_profile(self, user_id: str) -> dict[str, Any]:
        self._check()
        value = str(user_id or "").strip()
        return {"id": value, "username": None, "display_name": None}

    async def list_deal_problem_templates(self, deal_id: str) -> dict[str, Any]:
        self._check()
        deal = await self.get_deal(deal_id)
        if deal.get("direction") != "OUT":
            raise ValueError("Обращение доступно только по собственной продаже.")
        finished = deal.get("status") in {"CONFIRMED", "CONFIRMED_AUTOMATICALLY", "ROLLED_BACK"}
        return {"deal_id": deal_id, "deal_status": deal.get("status"),
                "template_group": "finished" if finished else "active",
                "items": [{"id": "demo-problem", "title": "Проблема с выполнением сделки",
                           "text": "Опишите ситуацию"}], "has_next": False, "end_cursor": None}

    async def report_deal_problem(self, deal_id: str, description: str, problem_type_id: str) -> dict[str, Any]:
        self._check()
        templates = await self.list_deal_problem_templates(deal_id)
        if not description.strip() or not any(row["id"] == problem_type_id for row in templates["items"]):
            raise ValueError("Неизвестный тип обращения или пустое описание.")
        return {"status": "submitted", "deal_id": deal_id, "deal_status": templates["deal_status"], "demo": True}

    async def get_chat(self, chat_id: str) -> dict[str, Any]:
        self._check()
        prefix = "mock-chat-"
        if not str(chat_id).startswith(prefix):
            raise ValueError("Демо-чат не найден.")
        deal_id = str(chat_id)[len(prefix):]
        deal = self.store.get_deal(self.user_id, deal_id)
        if deal is None:
            raise ValueError("Демо-чат не найден.")
        return {"id": str(chat_id), "user_ids": [], "deal_ids": [deal_id], "messages": []}

    async def list_chat_observation_page(self, first: int = 20) -> dict[str, Any]:
        self._check()
        return {"items":[],"loaded_count":0,"excluded_count":0,"has_next":False,"coverage":"first_page_only"}

    async def list_chats(self, cursor: str | None = None, first: int = 24) -> dict[str, Any]:
        self._check()
        return {"items": [], "has_next": False, "end_cursor": None}

    async def get_account_snapshot(self) -> dict[str, Any]:
        self._check()
        dashboard = self.store.dashboard(self.user_id)
        return {"id": f"mock-account-{self.user_id}", "username": dashboard.account_name,
                "role": "SELLER", "is_online": True, "is_blocked": False,
                "is_verified": True, "rating": 5.0, "reviews_count": 0,
                "has_frozen_balance": False, "can_publish_items": True,
                "unread_chats_counter": dashboard.messages_unread, "demo": True}

    async def list_my_reviews(self, cursor: str | None = None, first: int = 24) -> dict[str, Any]:
        self._check()
        return {"items": [], "has_next": False, "end_cursor": None, "total": 0}

    async def list_transactions(self, cursor: str | None = None, first: int = 24) -> dict[str, Any]:
        self._check()
        return {"items": [], "has_next": False, "end_cursor": None, "total": 0}

    async def get_promotion_options(self, item_id: str) -> dict[str, Any]:
        self._check()
        item = await self.get_item(item_id)
        return {"item_id": item_id, "item_name": item.get("name"), "item_price": str(item.get("price") or ""),
                "options": [{"id": "mock-free", "name": "Базовый", "type": "DEFAULT", "price": "0",
                             "period_days": 0, "is_free": True}], "purchase_available": False,
                "note": "Демо-режим: пример доступного тарифа. Покупка не выполняется."}

    async def purchase_promotion(self, item_id: str, priority_status_id: str) -> dict[str, Any]:
        self._check()
        raise ClientValidationError(PROMOTION_NOTICE)

    async def send_message_with_image(self, chat_id: str, image_bytes: bytes, text: str | None = None) -> None:
        self._check()
        if not isinstance(image_bytes, bytes) or not image_bytes or len(image_bytes) > 4 * 1024 * 1024:
            raise ValueError("invalid_image")
        content = str(text or "").strip() or "[Изображение отправлено в демо-режиме]"
        self.store.send_message(self.user_id, chat_id, content, self._now())

    async def count_unread_chats(self) -> int:
        self._check()
        return self.store.dashboard(self.user_id).messages_unread

    async def mark_chat_read(self, chat_id: str) -> bool:
        self._check()
        return self.store.mark_message_read(self.user_id, str(chat_id)) or True   # демо-чат один: считаем идемпотентно

    async def mark_all_chats_read(self, limit: int = 50) -> dict[str, Any]:
        self._check()
        n = self.store.mark_all_read(self.user_id)
        return {"marked": n, "failed": 0, "unread_left": 0}

    async def list_messages(self) -> list[dict[str, Any]]:
        self._check()
        return self.store.list_messages(self.user_id)

    async def close(self) -> None:
        self.closed = True


class MockPlayerokService:
    def __init__(self, db: Database, enabled: bool, clock):
        self.store = MockPlayerokStore(db)
        self.enabled = bool(enabled)
        self.clock = clock

    def _ensure_enabled(self) -> None:
        if not self.enabled:
            raise MockModeDisabled("Демо-режим отключён администратором.")

    def seed_demo(self, ctx: UserContext) -> bool:
        self._ensure_enabled()
        return self.store.seed(ctx.user_id, self.clock())

    def client_for(self, ctx: UserContext) -> MockPlayerokClient:
        self._ensure_enabled()
        return MockPlayerokClient(self.store, ctx.user_id)

    def dashboard(self, ctx: UserContext) -> MockDashboard:
        self._ensure_enabled()
        return self.store.dashboard(ctx.user_id)

    def reset(self, ctx: UserContext) -> None:
        self._ensure_enabled()
        self.store.reset(ctx.user_id)
