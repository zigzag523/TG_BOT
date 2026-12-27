"""Тесты адаптера на ПОДСТАВНОЙ библиотеке PlayerokAPI (реальная не используется)."""
import asyncio
import contextlib
import sys
import types
import unittest


def install_fake_library(token_override=None):
    mod = types.ModuleType("PlayerokAPI")

    class UnauthorizedError(Exception): ...
    class RateLimitError(Exception): ...

    class Me:
        id = "acc-42"

    class Account:
        instances = []
        behavior = {}

        def __init__(self, token=None, headers=None, retries=3, rate_limit=None):
            self.token = token_override or token
            self.headers = headers
            self.retries = retries
            self.rate_limit = rate_limit
            self.closed = False
            from http.cookiejar import CookieJar
            self.http = types.SimpleNamespace(client=types.SimpleNamespace(cookies=types.SimpleNamespace(jar=CookieJar())))
            self.items = types.SimpleNamespace()
            self.items.current = types.SimpleNamespace(id="item-1", name="Old", price=10, status="APPROVED",
                                                       user=types.SimpleNamespace(id="acc-42"), is_mine=False)
            async def get(item_id=None, slug=None):
                reference = item_id or slug
                if reference not in (self.items.current.id, "item-1", "item-public", "item-delayed"):
                    raise RuntimeError("missing")
                return self.items.current
            async def update(item_id, changes):
                for key, value in changes.items():
                    setattr(self.items.current, key, value)
                return self.items.current
            self.items.get, self.items.update = get, update
            async def create_item(**payload):
                self.created_payload = payload
                item = types.SimpleNamespace(id="item-created", name=payload["name"], price=payload["price"],
                                             status="DRAFT", description=payload["description"],
                                             user=types.SimpleNamespace(id="acc-42"), is_mine=False)
                self.items.current = item
                return item
            async def remove_item(item_id):
                self.removed_item_id = item_id
                if getattr(self.items.current, "id", None) == item_id:
                    self.items.current.status = "REMOVED"
                return self.items.current
            async def publish_item(item_id, priority_statuses=None, transaction_provider_id="LOCAL"):
                self.published_payload = (item_id, priority_statuses, transaction_provider_id)
                self.items.current.status = "APPROVED"
                return self.items.current
            self.items.create, self.items.remove, self.items.publish = create_item, remove_item, publish_item
            self.deals = types.SimpleNamespace(current=types.SimpleNamespace(
                id="deal-1", status="SENT", direction="OUT", item=None, chat_id="chat-1"))
            self.deals.update = lambda deal_id, changes: None
            async def update_deal(deal_id, changes):
                if deal_id != self.deals.current.id:
                    raise RuntimeError("missing deal")
                for key, value in changes.items():
                    setattr(self.deals.current, key, value)
                return self.deals.current
            self.deals.update = update_deal
            async def get_deal(deal_id):
                if deal_id != self.deals.current.id:
                    raise RuntimeError("missing deal")
                return self.deals.current
            self.deals.get = get_deal
            async def get_message_templates(type, count=24, after_cursor=None):
                self.template_type = type
                return types.SimpleNamespace(
                    message_templates=[types.SimpleNamespace(id="problem-1", title="Не могу выполнить заказ",
                                                              text="Опишите проблему", sequence=1,
                                                              group="active", created_at="2026-12-11T10:00:00Z")],
                    page_info=types.SimpleNamespace(has_next_page=False, end_cursor=None),
                )
            async def report_deal_problem(deal_id, description, problem_type_id):
                self.reported_problem = (deal_id, description, problem_type_id)
                return self.deals.current
            self.get_message_templates = get_message_templates
            self.report_deal_problem = report_deal_problem
            async def send_message(chat_id, text):
                self.sent_message = (chat_id, text)
            async def mark_read(chat_id):
                return types.SimpleNamespace(unread_messages_counter=0)
            async def search_chats(first=20, after=None):
                return types.SimpleNamespace(items=[], has_next_page=False, end_cursor=None)
            async def get_chat(chat_id):
                if chat_id != "chat-1":
                    return None
                return types.SimpleNamespace(
                    id="chat-1", participants=[types.SimpleNamespace(id="buyer-1")],
                    deals=[types.SimpleNamespace(id="deal-1")],
                    messages=[types.SimpleNamespace(
                        id="message-1", text="Здравствуйте", user=types.SimpleNamespace(id="buyer-1"),
                        created_at="2026-12-11T10:00:00Z",
                    )],
                )
            self.chats = types.SimpleNamespace(send=send_message, mark_read=mark_read,
                                               search=search_chats, get=get_chat)
            Account.instances.append(self)

        async def __aenter__(self):
            if Account.behavior.get("enter"):
                raise Account.behavior["enter"]
            return self

        async def __aexit__(self, *exc):
            self.closed = True

        async def get_me(self):
            if Account.behavior.get("me"):
                raise Account.behavior["me"]
            return Me()

    async def deal_update(self, deal_id, changes):
        if deal_id != self.deals.current.id:
            raise RuntimeError("missing deal")
        for key, value in changes.items():
            setattr(self.deals.current, key, value)
        return self.deals.current

    mod.Account, mod.UnauthorizedError, mod.RateLimitError = Account, UnauthorizedError, RateLimitError
    mod.__path__ = []
    mod.exceptions = types.SimpleNamespace(
        UnauthorizedError=UnauthorizedError,
        RateLimitError=RateLimitError,
        ForbiddenError=type("ForbiddenError", (Exception,), {}),
    )
    type_mod = types.ModuleType("PlayerokAPI.types")
    transport_mod = types.ModuleType("PlayerokAPI.transport")
    class Upload:
        def __init__(self, content, filename="file", content_type="application/octet-stream"):
            self.content = bytes(content)
            self.filename = filename
            self.content_type = content_type
        @classmethod
        def from_path(cls, path):
            from pathlib import Path
            value = Path(path)
            return cls(value.read_bytes(), value.name)
    transport_mod.Upload = Upload
    enums_mod = types.ModuleType("PlayerokAPI.enums")
    enums_mod.MessageTemplateTypes = types.SimpleNamespace(ACTIVE_DEAL_PROBLEM=0, FINISHED_DEAL_PROBLEM=1)
    sys.modules["PlayerokAPI"] = mod
    sys.modules["PlayerokAPI.types"] = type_mod
    sys.modules["PlayerokAPI.enums"] = enums_mod
    sys.modules["PlayerokAPI.transport"] = transport_mod
    return mod


class TestPlayerokAdapter(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        sys.modules.pop("PlayerokAPI", None)
        sys.modules.pop("PlayerokAPI.types", None)
        sys.modules.pop("PlayerokAPI.enums", None)

    async def test_read_calls_are_parallel_bounded_and_writes_serial(self):
        from playerok.client import PlayerokClient
        client = PlayerokClient(object(), contextlib.AsyncExitStack(), min_request_interval=0)
        active = peak = 0

        async def read_call():
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

        await asyncio.gather(*(client._api_call(read_call) for _ in range(8)))
        self.assertEqual(peak, 3)

        active = peak = 0

        async def write_call():
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

        await asyncio.gather(*(client._api_call(write_call, retry_on_rate_limit=False) for _ in range(4)))
        self.assertEqual(peak, 1)

    async def test_catalog_pages_and_seller_fields_are_normalized(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        calls = {}
        async def get_games(name=None, type=None, count=24, after_cursor=None):
            calls["games"] = (name, count, after_cursor)
            return SimpleNamespace(
                games=[SimpleNamespace(id="game-1", name="Game One", slug="game-one", type=SimpleNamespace(name="GAME"))],
                total_count=3010, page_info=SimpleNamespace(has_next_page=True, end_cursor="cursor-2"),
            )
        async def get_game(id=None, slug=None):
            return SimpleNamespace(id=id, name="Game One", slug="game-one", type=SimpleNamespace(name="GAME"),
                                   categories=[SimpleNamespace(id="cat-1", name="Category", slug="category", category_id=None)])
        async def get_game_category(id=None, game_id=None, slug=None):
            return SimpleNamespace(id=id, name="Category", slug="category", instruction_for_seller="Rules",
                                   options=[SimpleNamespace(id="opt-1", group="Region", label="Europe", field="region",
                                                            value="eu", value_range_limit=None, multiple=False,
                                                            type=SimpleNamespace(name="SELECTOR"))])
        async def get_obtaining(game_category_id, count=24, after_cursor=None):
            calls["obtaining"] = (game_category_id, count)
            return SimpleNamespace(obtaining_types=[SimpleNamespace(id="obt-1", name="Instant", description="Fast")],
                                   total_count=1, page_info=SimpleNamespace(has_next_page=False, end_cursor=None))
        async def get_fields(game_category_id, obtaining_type_id, count=24, type=None, after_cursor=None):
            calls["fields"] = (game_category_id, obtaining_type_id, count)
            return SimpleNamespace(data_fields=[
                SimpleNamespace(id="field-1", label="Login", type=SimpleNamespace(name="ITEM_DATA"),
                                input_type=SimpleNamespace(name="INPUT"), copyable=True, hidden=False, required=True),
                SimpleNamespace(id="field-buyer", label="Player ID", type=SimpleNamespace(name="OBTAINING_DATA"),
                                input_type=SimpleNamespace(name="INPUT"), copyable=False, hidden=False, required=True),
            ], total_count=2, page_info=SimpleNamespace(has_next_page=False, end_cursor=None))

        account = SimpleNamespace(get_games=get_games, get_game=get_game, get_game_category=get_game_category,
                                  get_game_category_obtaining_types=get_obtaining,
                                  get_game_category_data_fields=get_fields)
        client = PlayerokClient(account, contextlib.AsyncExitStack(), min_request_interval=0)
        page = await client.search_catalog_games("Game", first=99)
        self.assertEqual(page["games"][0]["id"], "game-1")
        self.assertEqual(page["total"], 3010)
        self.assertEqual(page["end_cursor"], "cursor-2")
        self.assertEqual(calls["games"], ("Game", 24, None))
        game = await client.get_catalog_game("game-1")
        self.assertEqual(game["categories"][0]["id"], "cat-1")
        category = await client.get_catalog_category("cat-1")
        self.assertEqual(category["options"][0]["value"], "eu")
        obtaining = await client.get_catalog_obtaining_types("cat-1")
        self.assertEqual(obtaining[0]["id"], "obt-1")
        fields = await client.get_catalog_data_fields("cat-1", "obt-1")
        self.assertEqual([field["id"] for field in fields], ["field-1"])
        self.assertEqual(calls["fields"], ("cat-1", "obt-1", 24))

    async def test_catalog_uses_playerokapi_030_games_namespace_end_to_end(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient
        calls = []
        async def search(name=None, first=20, after=None):
            calls.append(("search", name, first, after))
            return SimpleNamespace(items=[SimpleNamespace(id="pubg", name="PUBG Mobile", slug="pubg-mobile")],
                total_count=1, page_info=SimpleNamespace(has_next_page=False, end_cursor=None))
        async def get(game_id=None):
            return SimpleNamespace(id=game_id, name="PUBG Mobile", categories=[
                SimpleNamespace(id="cat", name="UC", slug="uc", category_id=None)])
        async def get_category(category_id=None):
            return SimpleNamespace(id=category_id, name="UC", options=[])
        async def obtaining_types(category_id):
            return [SimpleNamespace(id="obt", name="Автоматически", description="Instant")]
        async def data_fields(category_id, obtaining_type_id=None, type=None):
            return [SimpleNamespace(id="field", label="Login", type=SimpleNamespace(name="ITEM_DATA"),
                                    input_type=SimpleNamespace(name="INPUT"), copyable=False, hidden=False, required=True)]
        games = SimpleNamespace(search=search, get=get, get_category=get_category,
                                obtaining_types=obtaining_types, data_fields=data_fields)
        client = PlayerokClient(SimpleNamespace(games=games), contextlib.AsyncExitStack(), min_request_interval=0)
        self.assertEqual((await client.search_catalog_games("PUBG"))["games"][0]["id"], "pubg")
        self.assertEqual((await client.get_catalog_game("pubg"))["categories"][0]["id"], "cat")
        self.assertEqual((await client.get_catalog_category("cat"))["id"], "cat")
        self.assertEqual((await client.get_catalog_obtaining_types("cat"))[0]["id"], "obt")
        self.assertEqual((await client.get_catalog_data_fields("cat", "obt"))[0]["id"], "field")
        self.assertEqual(calls, [("search", "PUBG", 24, None)])

    async def test_obtaining_types_403_retries_as_seller_ui_persisted_get(self):
        import contextlib
        import json
        from types import SimpleNamespace
        from core.connections import ClientForbidden
        from playerok.client import PlayerokClient

        calls = []

        async def obtaining_types(category_id):
            raise ClientForbidden("SDK POST denied")

        async def request(method, url, *, params, headers):
            calls.append((method, url, params, headers))
            body = {
                "data": {
                    "gameCategoryObtainingTypes": {
                        "edges": [{"node": {"id": "obt-real-1", "name": "ID игрока",
                                              "description": "Передача по ID"}}],
                        "pageInfo": {"endCursor": None, "hasNextPage": False},
                    }
                }
            }
            # Match the real httpx.AsyncClient.request() contract.
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                   json=lambda: body)

        account = SimpleNamespace(
            games=SimpleNamespace(obtaining_types=obtaining_types),
            http=SimpleNamespace(request=request),
        )
        result = await PlayerokClient(account, contextlib.AsyncExitStack()).get_catalog_obtaining_types("cat-uc")

        self.assertEqual(result, [{"id": "obt-real-1", "name": "ID игрока",
                                   "description": "Передача по ID"}])
        self.assertEqual(len(calls), 1)
        method, url, params, headers = calls[0]
        self.assertEqual((method, url), ("GET", "https://playerok.com/graphql"))
        self.assertEqual(params["operationName"], "gameCategoryObtainingTypes")
        self.assertEqual(json.loads(params["variables"]), {
            "pagination": {"first": 16}, "filter": {"gameCategoryId": "cat-uc"}
        })
        persisted = json.loads(params["extensions"])["persistedQuery"]
        self.assertEqual(persisted["version"], 1)
        self.assertEqual(persisted["sha256Hash"],
                         "94fbe1956ea1fc83c1645494b955456fa4f6d29df2d9d90482b1aef0cb27c46a")
        self.assertEqual(headers["Referer"], "https://playerok.com/sell")
        self.assertEqual(headers["x-gql-path"], "/sell")

    async def test_obtaining_persisted_query_invalid_responses_do_not_raise_name_error(self):
        """Regression: invalid HTTP/GraphQL responses must return [] and fall back, not NameError."""
        import contextlib
        from types import SimpleNamespace

        from core.connections import ClientForbidden
        from playerok.client import PlayerokClient

        def malformed_json():
            raise ValueError("bad json")

        cases = {
            "non_dict": "not-a-dict",
            "malformed_json": SimpleNamespace(
                raise_for_status=lambda: None, json=malformed_json,
            ),
            "graphql_errors": {"errors": [{"extensions": {"code": "BAD"}}], "data": None},
        }

        for name, response in cases.items():
            with self.subTest(case=name):
                async def obtaining_types(category_id):
                    raise ClientForbidden("SDK POST denied")

                async def request(method, url, *, params, headers):
                    return response

                account = SimpleNamespace(
                    games=SimpleNamespace(obtaining_types=obtaining_types),
                    http=SimpleNamespace(request=request),
                )
                with self.assertRaises(ClientForbidden):
                    await PlayerokClient(
                        account, contextlib.AsyncExitStack(),
                    ).get_catalog_obtaining_types("cat-uc")

    async def test_obtaining_types_empty_sdk_result_uses_persisted_get_and_deduplicates_pages(self):
        import contextlib
        import json
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        calls = []

        async def obtaining_types(category_id):
            return []

        async def request(method, url, *, params, headers):
            variables = json.loads(params["variables"])
            after = variables["pagination"].get("after")
            calls.append((method, url, variables, headers))
            if after is None:
                edges = [{"node": {"id": "obt-1", "name": "Автовыдача"}}]
                page_info = {"endCursor": "obt-cursor-2", "hasNextPage": True}
            else:
                edges = [
                    {"node": {"id": "obt-2", "name": "Вручную"}},
                    {"node": {"id": "obt-1", "name": "Дубликат"}},
                ]
                page_info = {"endCursor": None, "hasNextPage": False}
            body = {"data": {"gameCategoryObtainingTypes": {"edges": edges, "pageInfo": page_info}}}
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: body)

        account = SimpleNamespace(
            games=SimpleNamespace(obtaining_types=obtaining_types),
            http=SimpleNamespace(request=request),
        )
        result = await PlayerokClient(
            account, contextlib.AsyncExitStack(), min_request_interval=0,
        ).get_catalog_obtaining_types("cat-live")

        self.assertEqual(result, [
            {"id": "obt-1", "name": "Автовыдача", "description": ""},
            {"id": "obt-2", "name": "Вручную", "description": ""},
        ])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][2]["pagination"], {"first": 16, "after": "obt-cursor-2"})

    async def test_obtaining_empty_persisted_result_recovers_only_from_real_seller_card(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        async def obtaining_types(category_id):
            return []

        async def request(method, url, *, params, headers):
            body = {"data": {"gameCategoryObtainingTypes": {
                "edges": [], "pageInfo": {"endCursor": None, "hasNextPage": False},
            }}}
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: body)

        async def get_my_items(*, category_id=None, count=24):
            return SimpleNamespace(items=[SimpleNamespace(
                id="seller-card-1",
                category=SimpleNamespace(id=category_id),
                obtaining_type=SimpleNamespace(id="obt-from-card", name="Способ из карточки"),
            )], has_next_page=False, end_cursor=None)

        account = SimpleNamespace(
            games=SimpleNamespace(obtaining_types=obtaining_types),
            http=SimpleNamespace(request=request),
            get_my_items=get_my_items,
        )
        result = await PlayerokClient(account, contextlib.AsyncExitStack()).get_catalog_obtaining_types("cat-card")
        self.assertEqual(result, [{
            "id": "obt-from-card", "name": "Способ из карточки", "description": "",
        }])

    async def test_obtaining_types_403_prefers_sellers_own_items_before_public_items(self):
        import contextlib
        from types import SimpleNamespace
        from core.connections import ClientForbidden
        from playerok.client import PlayerokClient

        calls = []

        async def obtaining_types(category_id):
            raise ClientForbidden("403")

        async def get_my_items(*, category_id=None, count=24):
            calls.append(("my_items", category_id, count))
            return SimpleNamespace(items=[SimpleNamespace(id="own-item-1")],
                                   has_next_page=False, end_cursor=None)

        async def get_item(*, id=None):
            calls.append(("get_item", id))
            return SimpleNamespace(obtaining_type=SimpleNamespace(
                id="own-obt-1", name="Мой способ", description="from seller listing"))

        async def public_search(**kwargs):
            calls.append(("public_search", kwargs))
            raise AssertionError("public fallback must not be called when own items are enough")

        account = SimpleNamespace(
            games=SimpleNamespace(obtaining_types=obtaining_types),
            get_my_items=get_my_items,
            get_item=get_item,
            items=SimpleNamespace(search=public_search),
        )
        result = await PlayerokClient(account, contextlib.AsyncExitStack()).get_catalog_obtaining_types("cat-own")
        self.assertEqual([row["id"] for row in result], ["own-obt-1"])
        self.assertEqual(calls, [("my_items", "cat-own", 24), ("get_item", "own-item-1")])

    async def test_obtaining_types_403_uses_playerokapi_030_items_search_for_own_cards(self):
        import contextlib
        from types import SimpleNamespace
        from core.connections import ClientForbidden
        from playerok.client import PlayerokClient

        calls = []

        async def obtaining_types(category_id):
            raise ClientForbidden("403")

        async def get_me():
            calls.append(("get_me",))
            return SimpleNamespace(id="seller-42")

        async def search(*, category_id=None, user_id=None, first=20, after=None):
            calls.append(("search", category_id, user_id, first, after))
            return SimpleNamespace(
                items=[SimpleNamespace(id="own-sdk-item", category=SimpleNamespace(id=category_id))],
                has_next_page=False, end_cursor=None,
            )

        async def get(*, item_id=None, slug=None):
            calls.append(("get", item_id, slug))
            return SimpleNamespace(
                category=SimpleNamespace(id="cat-sdk"),
                obtaining_type=SimpleNamespace(
                    id="own-sdk-obtaining", name="Своя карточка", description="from SDK item details"
                ),
            )

        account = SimpleNamespace(
            get_me=get_me,
            games=SimpleNamespace(obtaining_types=obtaining_types),
            items=SimpleNamespace(search=search, get=get),
        )
        result = await PlayerokClient(account, contextlib.AsyncExitStack()).get_catalog_obtaining_types("cat-sdk")
        self.assertEqual([row["id"] for row in result], ["own-sdk-obtaining"])
        self.assertEqual(calls, [
            ("get_me",),
            ("search", "cat-sdk", "seller-42", 24, None),
            ("get", "own-sdk-item", None),
        ])

    async def test_obtaining_types_403_falls_back_to_public_category_items(self):
        import contextlib
        from types import SimpleNamespace
        from core.connections import ClientForbidden
        from playerok.client import PlayerokClient

        calls = []

        async def obtaining_types(category_id):
            raise ClientForbidden("403")

        async def search(*, category_id=None, first=20, after=None):
            calls.append((category_id, first, after))
            return SimpleNamespace(items=[SimpleNamespace(id="public-1"), SimpleNamespace(id="public-2")],
                                   has_next_page=False, end_cursor=None)

        async def get(*, item_id=None, slug=None):
            obtaining = {"public-1": ("obt-9", "Автовыдача"),
                         "public-2": ("obt-10", "Вручную")}[item_id]
            return SimpleNamespace(obtaining_type=SimpleNamespace(
                id=obtaining[0], name=obtaining[1], description="from public item"))

        account = SimpleNamespace(
            games=SimpleNamespace(obtaining_types=obtaining_types),
            items=SimpleNamespace(search=search, get=get),
        )
        result = await PlayerokClient(account, contextlib.AsyncExitStack()).get_catalog_obtaining_types("cat-9")
        self.assertEqual([row["id"] for row in result], ["obt-9", "obt-10"])
        self.assertEqual(calls, [("cat-9", 24, None)])

    async def test_obtaining_fallback_does_not_swallow_public_item_403(self):
        import contextlib
        from types import SimpleNamespace
        from core.connections import ClientForbidden
        from playerok.client import PlayerokClient

        async def obtaining_types(category_id):
            raise ClientForbidden("403")

        async def search(*, category_id=None, first=20, after=None):
            return SimpleNamespace(items=[SimpleNamespace(id="public-1")])

        async def get(*, item_id=None, slug=None):
            raise ClientForbidden("403")

        client = PlayerokClient(SimpleNamespace(
            games=SimpleNamespace(obtaining_types=obtaining_types),
            items=SimpleNamespace(search=search, get=get),
        ), contextlib.AsyncExitStack())
        with self.assertRaises(ClientForbidden) as raised:
            await client.get_catalog_obtaining_types("cat-9")
        self.assertEqual(raised.exception.source, "public_item_details")

    async def test_obtaining_types_403_uses_public_rest_top_catalog_when_graphql_search_is_empty(self):
        import contextlib
        from types import SimpleNamespace
        from core.connections import ClientForbidden
        from playerok.client import PlayerokClient

        calls = []

        async def obtaining_types(category_id):
            raise ClientForbidden("403")

        async def get_me():
            return SimpleNamespace(id="seller-42")

        async def search(*, category_id=None, user_id=None, game_id=None, first=20, after=None):
            calls.append(("search", user_id, category_id, game_id, first))
            return SimpleNamespace(items=[], total_count=0, has_next_page=False)

        async def top(*, category_id=None, page_size=None, after=None):
            calls.append(("top", category_id, page_size))
            return SimpleNamespace(items=[SimpleNamespace(id="public-top-1")],
                                   total_count=1, has_next_page=False)

        async def official(*, category_id=None, page_size=None, after=None):
            calls.append(("official", category_id, page_size))
            return SimpleNamespace(items=[], total_count=0, has_next_page=False)

        async def get(*, item_id=None, slug=None):
            calls.append(("get", item_id))
            return SimpleNamespace(
                category=SimpleNamespace(id="cat-rest"),
                obtaining_type=SimpleNamespace(id="obt-rest", name="REST выдача", description="from REST item"),
            )

        account = SimpleNamespace(
            get_me=get_me,
            games=SimpleNamespace(obtaining_types=obtaining_types),
            items=SimpleNamespace(search=search, top=top, official=official, get=get),
        )
        result = await PlayerokClient(account, contextlib.AsyncExitStack()).get_catalog_obtaining_types("cat-rest")
        self.assertEqual([row["id"] for row in result], ["obt-rest"])
        self.assertEqual(calls, [
            ("search", "seller-42", "cat-rest", None, 24),
            ("search", "seller-42", None, None, 48),
            ("top", "cat-rest", 24),
            ("official", "cat-rest", 24),
            ("search", None, "cat-rest", None, 24),
            ("get", "public-top-1"),
        ])

    async def test_obtaining_types_403_falls_back_to_game_search_when_category_feeds_are_empty(self):
        import contextlib
        from types import SimpleNamespace
        from core.connections import ClientForbidden
        from playerok.client import PlayerokClient

        calls = []

        async def obtaining_types(category_id):
            raise ClientForbidden("403")

        async def get_me():
            return SimpleNamespace(id="seller-42")

        async def search(*, category_id=None, user_id=None, game_id=None, first=20, after=None):
            calls.append(("search", user_id, category_id, game_id, first, after))
            if user_id and category_id:
                return SimpleNamespace(items=[], total_count=0, has_next_page=False)
            if user_id:
                return SimpleNamespace(items=[], total_count=0, has_next_page=False)
            if category_id:
                return SimpleNamespace(items=[], total_count=0, has_next_page=False)
            if game_id == "game-1":
                return SimpleNamespace(items=[SimpleNamespace(
                    id="game-wide-1", category=SimpleNamespace(id="cat-9")
                )], total_count=57, has_next_page=False)
            raise AssertionError("unexpected search filter")

        async def get_category(*, category_id=None, slug=None):
            calls.append(("get_category", category_id))
            return SimpleNamespace(id="cat-9", game_id="game-1", items_counter=57)

        async def top(*, category_id=None, page_size=None, after=None):
            calls.append(("top", category_id, page_size))
            return SimpleNamespace(items=[], has_next_page=False)

        async def official(*, category_id=None, page_size=None, after=None):
            calls.append(("official", category_id, page_size))
            return SimpleNamespace(items=[], has_next_page=False)

        async def get(*, item_id=None, slug=None):
            calls.append(("get", item_id))
            return SimpleNamespace(
                category=SimpleNamespace(id="cat-9"),
                obtaining_type=SimpleNamespace(
                    id="obt-game", name="Получение из каталога игры", description="verified category"
                ),
            )

        account = SimpleNamespace(
            get_me=get_me,
            games=SimpleNamespace(obtaining_types=obtaining_types, get_category=get_category),
            items=SimpleNamespace(search=search, top=top, official=official, get=get),
        )
        result = await PlayerokClient(account, contextlib.AsyncExitStack()).get_catalog_obtaining_types("cat-9")
        self.assertEqual([row["id"] for row in result], ["obt-game"])
        self.assertIn(("get_category", "cat-9"), calls)
        self.assertIn(("search", None, None, "game-1", 24, None), calls)
        self.assertIn(("get", "game-wide-1"), calls)

    async def test_catalog_search_falls_back_to_bounded_local_name_match(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient
        calls = []
        async def get_games(name=None, count=24, after_cursor=None):
            calls.append((name, count, after_cursor))
            if name:
                return SimpleNamespace(games=[], total_count=0,
                    page_info=SimpleNamespace(has_next_page=False, end_cursor=None))
            return SimpleNamespace(games=[SimpleNamespace(id="pubg-id", name="PUBG Mobile", slug="pubg-mobile")],
                total_count=1, page_info=SimpleNamespace(has_next_page=False, end_cursor=None))
        client = PlayerokClient(SimpleNamespace(get_games=get_games), contextlib.AsyncExitStack(), min_request_interval=0)
        result = await client.search_catalog_games("PUBG")
        self.assertEqual([row["id"] for row in result["games"]], ["pubg-id"])
        self.assertEqual(calls, [("PUBG", 24, None), (None, 24, None)])

    async def test_catalog_search_filters_broad_page_when_name_filter_is_ignored(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        calls = []
        async def search(name=None, first=24, after=None):
            calls.append((name, after))
            if after is None:
                # API проигнорировал name и отдал общую первую страницу каталога.
                rows = [SimpleNamespace(id=f"other-{index}", name=f"Other Game {index}")
                        for index in range(24)]
                return SimpleNamespace(items=rows, total_count=48, has_next_page=True,
                                       end_cursor="cursor-1")
            rows = [SimpleNamespace(id="gta", name="Grand Theft Auto V")]
            return SimpleNamespace(items=rows, total_count=48, has_next_page=False, end_cursor=None)

        client = PlayerokClient(SimpleNamespace(games=SimpleNamespace(search=search)),
                                contextlib.AsyncExitStack(), min_request_interval=0)
        result = await client.search_catalog_games("Grand Theft Auto")
        self.assertEqual([row["id"] for row in result["games"]], ["gta"])
        self.assertFalse(result["has_next"])
        self.assertEqual(calls, [("Grand Theft Auto", None), (None, None), (None, "cursor-1")])

    async def test_catalog_search_does_not_return_unrelated_first_page(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        async def search(name=None, first=24, after=None):
            rows = [SimpleNamespace(id=f"other-{index}", name=f"Other Game {index}")
                    for index in range(24)]
            return SimpleNamespace(items=rows, total_count=300, has_next_page=False, end_cursor=None)

        client = PlayerokClient(SimpleNamespace(games=SimpleNamespace(search=search)),
                                contextlib.AsyncExitStack(), min_request_interval=0)
        result = await client.search_catalog_games("PUBG")
        self.assertEqual(result["games"], [])

    async def test_catalog_search_recovers_when_filtered_endpoint_returns_not_found(self):
        import contextlib
        from types import SimpleNamespace
        from core.connections import ClientItemNotFound
        from playerok.client import PlayerokClient
        calls = []
        async def get_games(name=None, count=24, after_cursor=None):
            calls.append(name)
            if name:
                raise ClientItemNotFound("not found")
            return SimpleNamespace(games=[SimpleNamespace(id="game-pubg", name="PUBG Mobile")],
                total_count=1, page_info=SimpleNamespace(has_next_page=False, end_cursor=None))
        client = PlayerokClient(SimpleNamespace(get_games=get_games), contextlib.AsyncExitStack(), min_request_interval=0)
        result = await client.search_catalog_games("PUBG")
        self.assertEqual(result["games"][0]["id"], "game-pubg")
        self.assertEqual(calls, ["PUBG", None])

    async def test_item_testimonial_stat_is_normalized(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient
        async def testimonial_stat(item_id):
            self.assertEqual(item_id, "item-1")
            return (9, 4.75)
        client = PlayerokClient(SimpleNamespace(items=SimpleNamespace(testimonial_stat=testimonial_stat)),
                                contextlib.AsyncExitStack(), min_request_interval=0)
        self.assertEqual(await client.get_item_testimonial_stats("item-1"),
                         {"reviews_count": 9, "rating": 4.75})

    async def test_wallet_transaction_enums_use_names_not_numeric_values(self):
        import contextlib
        from enum import IntEnum
        from decimal import Decimal
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        class Direction(IntEnum):
            IN = 0
            OUT = 1

        class Operation(IntEnum):
            DEPOSIT = 0
            WITHDRAW = 5

        class Status(IntEnum):
            PENDING = 0
            CONFIRMED = 2

        rows = [
            SimpleNamespace(id="in-1", operation=Operation.DEPOSIT, direction=Direction.IN,
                            status=Status.CONFIRMED, value=Decimal("125.50"), fee=Decimal("2.5"),
                            provider=None, created_at=None, verified_at=None, completed_at=None),
            SimpleNamespace(id="out-1", operation=Operation.WITHDRAW, direction=Direction.OUT,
                            status=Status.PENDING, value=Decimal("25"), fee=Decimal("1"),
                            provider=None, created_at=None, verified_at=None, completed_at=None),
        ]
        async def get_transactions(count=24, after_cursor=None):
            return SimpleNamespace(transactions=rows, total_count=2,
                page_info=SimpleNamespace(has_next_page=False, end_cursor=None))

        client = PlayerokClient(SimpleNamespace(get_transactions=get_transactions),
                                contextlib.AsyncExitStack(), min_request_interval=0)
        page = await client.list_transactions()
        self.assertEqual([row["direction"] for row in page["items"]], ["IN", "OUT"])
        self.assertEqual([row["operation"] for row in page["items"]], ["DEPOSIT", "WITHDRAW"])
        self.assertEqual([row["status"] for row in page["items"]], ["CONFIRMED", "PENDING"])
        self.assertEqual(page["items"][0]["value"], "125.50")

    async def test_wallet_zero_amount_and_fee_are_preserved(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        transaction = SimpleNamespace(id="zero", operation="DEPOSIT", direction="IN",
                                      status="CONFIRMED", value=0, fee=0,
                                      created_at=None, verified_at=None, completed_at=None)
        async def get_transactions(count=24, after_cursor=None):
            return SimpleNamespace(transactions=[transaction], total_count=1,
                page_info=SimpleNamespace(has_next_page=False, end_cursor=None))

        client = PlayerokClient(SimpleNamespace(get_transactions=get_transactions),
                                contextlib.AsyncExitStack(), min_request_interval=0)
        page = await client.list_transactions()
        self.assertEqual(page["items"][0]["value"], "0")
        self.assertEqual(page["items"][0]["fee"], "0")

    async def test_reviews_and_transactions_use_playerokapi_030_namespaces(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient
        calls = []
        review = SimpleNamespace(id="review-1", rating=5, text="Good", created_at=None,
                                 creator=SimpleNamespace(username="buyer"),
                                 deal=SimpleNamespace(id="deal-1", item=SimpleNamespace(name="Item")))
        transaction = SimpleNamespace(id="tx-1", operation="SALE", direction="IN", value=125,
                                      fee=5, status="COMPLETED", created_at=None)
        async def get_me(): return SimpleNamespace(id="seller-1")
        async def review_search(filter=None, first=20, after=None):
            calls.append(("reviews", filter, first, after))
            return SimpleNamespace(items=[review], total_count=1,
                page_info=SimpleNamespace(has_next_page=False, end_cursor=None))
        async def transaction_search(filter=None, first=20, after=None):
            calls.append(("transactions", filter, first, after))
            return SimpleNamespace(items=[transaction], total_count=1,
                page_info=SimpleNamespace(has_next_page=False, end_cursor=None))
        account = SimpleNamespace(get_me=get_me,
            testimonials=SimpleNamespace(search=review_search),
            transactions=SimpleNamespace(search=transaction_search))
        client = PlayerokClient(account, contextlib.AsyncExitStack(), min_request_interval=0)
        reviews = await client.list_my_reviews()
        transactions = await client.list_transactions()
        self.assertEqual(reviews["items"][0]["deal_id"], "deal-1")
        self.assertEqual(reviews["items"][0]["item_name"], "Item")
        self.assertEqual(transactions["items"][0]["value"], "125")
        self.assertEqual(calls, [("reviews", {"userId": "seller-1"}, 24, None),
                                 ("transactions", {"userId": "seller-1"}, 24, None)])

    async def test_transactions_forbidden_falls_back_to_seller_ui_persisted_get(self):
        import contextlib
        import json
        from types import SimpleNamespace
        from core.connections import ClientForbidden
        from playerok.client import PlayerokClient

        calls = []
        cursor = '{"i":"previous-transaction"}'

        async def get_me():
            return SimpleNamespace(id="seller-1")

        async def transaction_search(filter=None, first=20, after=None):
            calls.append(("sdk", filter, first, after))
            raise ClientForbidden("SDK POST denied")

        async def request(method, url, *, params, headers):
            calls.append(("web", method, url, params, headers))
            return {
                "data": {
                    "transactions": {
                        "edges": [{
                            "node": {
                                "id": "tx-persisted",
                                "operation": "DEPOSIT",
                                "direction": "IN",
                                "providerId": "BANK_CARD_RU",
                                "status": "PENDING",
                                "statusDescription": "Waiting",
                                "value": "125.50",
                                "fee": "2.5",
                                "createdAt": "2026-12-19T12:00:00Z",
                                "completedAt": None,
                                "isSuspicious": False,
                            }
                        }],
                        "pageInfo": {"endCursor": "next-cursor", "hasNextPage": True},
                        "totalCount": 11,
                    }
                }
            }

        account = SimpleNamespace(
            get_me=get_me,
            transactions=SimpleNamespace(search=transaction_search),
            http=SimpleNamespace(request=request),
        )
        client = PlayerokClient(account, contextlib.AsyncExitStack(), min_request_interval=0)
        page = await client.list_transactions(cursor=cursor, first=24)

        self.assertEqual(calls[0], ("sdk", {"userId": "seller-1"}, 24, cursor))
        web_call = calls[1]
        self.assertEqual(web_call[0:3], ("web", "GET", "https://playerok.com/graphql"))
        params, headers = web_call[3], web_call[4]
        self.assertEqual(params["operationName"], "transactions")
        variables = json.loads(params["variables"])
        self.assertEqual(variables, {
            "pagination": {"first": 24, "after": cursor},
            "filter": {"userId": "seller-1"},
            "hasSupportAccess": False,
        })
        persisted = json.loads(params["extensions"])["persistedQuery"]
        self.assertEqual(persisted["version"], 1)
        self.assertEqual(
            persisted["sha256Hash"],
            "bc345a7798c34e41ef1cf557d1b953afc16f28885a71b13c2d98e2313d156963",
        )
        self.assertEqual(headers["Referer"], "https://playerok.com/wallet/add")
        self.assertEqual(headers["x-gql-op"], "transactions")
        self.assertEqual(headers["x-gql-path"], "/wallet/add")
        self.assertTrue(page["has_next"])
        self.assertEqual(page["end_cursor"], "next-cursor")
        self.assertEqual(page["total"], 11)
        self.assertEqual(page["items"][0]["id"], "tx-persisted")
        self.assertEqual(page["items"][0]["provider"], "BANK_CARD_RU")
        self.assertEqual(page["items"][0]["status_description"], "Waiting")
        self.assertEqual(page["items"][0]["value"], "125.50")
        self.assertEqual(page["items"][0]["fee"], "2.5")

    async def test_balance_falls_back_to_profile_when_dedicated_endpoint_omits_frozen(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        async def get_balance():
            return {"available": "1200"}

        async def get_me():
            return SimpleNamespace(balance=SimpleNamespace(
                value=1500, available=1200, frozen=300, withdrawable=1000, pending_income=25
            ))

        client = PlayerokClient(SimpleNamespace(get_balance=get_balance, get_me=get_me),
                                contextlib.AsyncExitStack(), min_request_interval=0)
        result = await client.get_balance()
        self.assertEqual(result["available"], "1200")
        self.assertEqual(result["frozen"], "300")
        self.assertEqual(result["pending_income"], "25")

    async def test_documented_history_methods_trust_page_info_for_pagination(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient
        calls = []
        reviews = [SimpleNamespace(id=f"r-{i}", rating=5, text="ok", created_at=None)
                   for i in range(24)]
        transactions = [SimpleNamespace(id=f"t-{i}", operation="SALE", direction="IN", value=10,
                                        fee=1, status="COMPLETED", created_at=None)
                        for i in range(24)]
        async def get_reviews(count=24, after_cursor=None):
            calls.append(("reviews", count, after_cursor))
            return SimpleNamespace(reviews=reviews, total_count=80,
                page_info=SimpleNamespace(has_next_page=False, end_cursor="reviews-next"))
        async def get_transactions(count=24, after_cursor=None):
            calls.append(("transactions", count, after_cursor))
            return SimpleNamespace(transactions=transactions, total_count=91,
                page_info=SimpleNamespace(has_next_page=False, end_cursor="tx-next"))
        async def forbidden_if_called(**kwargs):
            raise AssertionError("namespace search must not override documented account methods")
        account = SimpleNamespace(
            get_my_reviews=get_reviews, get_transactions=get_transactions,
            testimonials=SimpleNamespace(search=forbidden_if_called),
            transactions=SimpleNamespace(search=forbidden_if_called),
        )
        client = PlayerokClient(account, contextlib.AsyncExitStack(), min_request_interval=0)
        review_page = await client.list_my_reviews(first=24)
        tx_page = await client.list_transactions(first=24)
        self.assertEqual(len(review_page["items"]), 24)
        self.assertEqual(review_page["total"], 80)
        # У total_count больше строк текущей страницы, но SDK явно говорит,
        # что это последняя страница. Не создаём ложный следующий запрос.
        self.assertFalse(review_page["has_next"])
        self.assertEqual(review_page["end_cursor"], "reviews-next")
        self.assertFalse(tx_page["has_next"])
        self.assertEqual(tx_page["total"], 91)
        self.assertEqual(calls, [("reviews", 24, None), ("transactions", 24, None)])

    async def test_review_page_info_accepts_graphql_camel_case(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        async def get_reviews(count=24, after_cursor=None):
            return {"reviews": [{"id": "review-1", "rating": 5, "text": "ok"}],
                    "totalCount": 80,
                    "pageInfo": {"hasNextPage": True, "endCursor": "camel-next"}}
        client = PlayerokClient(SimpleNamespace(get_my_reviews=get_reviews),
                                contextlib.AsyncExitStack(), min_request_interval=0)
        page = await client.list_my_reviews(first=24)
        self.assertTrue(page["has_next"])
        self.assertEqual(page["end_cursor"], "camel-next")
        self.assertEqual(page["total"], 80)

    async def test_history_page_info_true_enables_next_page(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        async def get_reviews(count=24, after_cursor=None):
            return SimpleNamespace(reviews=[SimpleNamespace(id="r1")], total_count=80,
                page_info=SimpleNamespace(has_next_page=True, end_cursor="review-cursor"))
        async def get_transactions(count=24, after_cursor=None):
            return SimpleNamespace(transactions=[SimpleNamespace(id="t1", value=10, fee=0)], total_count=91,
                page_info=SimpleNamespace(has_next_page=True, end_cursor="tx-cursor"))
        client = PlayerokClient(SimpleNamespace(get_my_reviews=get_reviews, get_transactions=get_transactions),
                                contextlib.AsyncExitStack(), min_request_interval=0)
        self.assertTrue((await client.list_my_reviews())["has_next"])
        self.assertTrue((await client.list_transactions())["has_next"])

    async def test_history_read_retries_one_transient_502(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient
        calls = []
        class Http502(Exception):
            status_code = 502
        async def get_reviews(count=24, after_cursor=None):
            calls.append(1)
            if len(calls) == 1:
                raise Http502()
            return SimpleNamespace(reviews=[], total_count=0,
                page_info=SimpleNamespace(has_next_page=False, end_cursor=None))
        client = PlayerokClient(SimpleNamespace(get_my_reviews=get_reviews),
                                contextlib.AsyncExitStack(), min_request_interval=0,
                                sleep=lambda _delay: asyncio.sleep(0))
        result = await client.list_my_reviews()
        self.assertEqual(result["items"], [])
        self.assertEqual(len(calls), 2)

    async def test_catalog_category_403_falls_back_to_legacy_read(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient
        calls = []
        class Http403(Exception):
            status_code = 403
        async def modern(category_id=None):
            calls.append("modern")
            raise Http403()
        async def legacy(id=None):
            calls.append(("legacy", id))
            return SimpleNamespace(id=id, name="Category", slug="category", options=[])
        client = PlayerokClient(SimpleNamespace(
            games=SimpleNamespace(get_category=modern), get_game_category=legacy,
        ), contextlib.AsyncExitStack(), min_request_interval=0)
        result = await client.get_catalog_category("cat-1")
        self.assertEqual(result["name"], "Category")
        self.assertEqual(calls, ["modern", ("legacy", "cat-1")])

    async def test_deal_uses_transaction_price_and_buyer_identity(self):
        from types import SimpleNamespace
        from playerok.client import _deal_dict
        deal = SimpleNamespace(
            id="deal-1", status="CONFIRMED", direction="OUT", price=75,
            item=SimpleNamespace(id="item-1", name="Current listing", price=100),
            transaction=SimpleNamespace(value=75),
            buyer=SimpleNamespace(id="buyer-1", username="buyer_nick", display_name="Buyer Name"),
            chat_id="chat-1", logs=[],
        )
        result = _deal_dict(deal)
        self.assertEqual(result["item_price"], 75)
        self.assertEqual(result["buyer_id"], "buyer-1")
        self.assertEqual(result["buyer_name"], "Buyer Name")
        self.assertEqual(result["buyer_username"], "buyer_nick")

    async def test_session_envelope_restores_access_refresh_cookies(self):
        import json
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        credential = json.dumps({
            "__playerok_session_v1__": 1,
            "token": "access-session-token",
            "cookies": [
                {"name": "access", "value": "access-session-token", "domain": ".playerok.com", "path": "/"},
                {"name": "refresh", "value": "refresh-session-token", "domain": ".playerok.com", "path": "/"},
            ],
        })
        await PlayerokClientFactory().create(credential)
        jar = list(lib.Account.instances[-1].http.client.cookies.jar)
        restored = {cookie.name: cookie.value for cookie in jar}
        self.assertEqual(restored["access"], "access-session-token")
        self.assertEqual(restored["refresh"], "refresh-session-token")

    async def test_account_snapshot_maps_sdk_testimonial_counter_and_omitted_phone_flag(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        profile = SimpleNamespace(rating=4.87, raw={"rating": 4.87})
        sdk_user = SimpleNamespace(
            id="seller-sdk", username="shop-owner", role="SELLER",
            testimonial_counter=84, has_confirmed_phone_number=True,
            profile=profile,
            raw={"id": "seller-sdk", "username": "shop-owner", "testimonialCounter": 84,
                 "hasConfirmedPhoneNumber": True},
        )
        account = SimpleNamespace(get_me=lambda: sdk_user)
        async def get_me():
            return sdk_user
        account.get_me = get_me
        client = PlayerokClient(account, contextlib.AsyncExitStack(), min_request_interval=0)

        snapshot = await client.get_account_snapshot()
        self.assertEqual(snapshot["rating"], 4.87)
        self.assertEqual(snapshot["reviews_count"], 84)
        self.assertTrue(snapshot["has_confirmed_phone_number"])

    async def test_account_snapshot_uses_active_phone_identity_as_confirmation_evidence(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        sdk_user = SimpleNamespace(
            id="seller-phone", username="shop-owner", testimonial_counter=84,
            has_confirmed_phone_number=False, profile=SimpleNamespace(rating=4.8),
            identities=[SimpleNamespace(provider=SimpleNamespace(value="PHONE"), deleted_at=None)],
            raw={"id": "seller-phone", "username": "shop-owner", "testimonialCounter": 84},
        )
        async def get_me():
            return sdk_user
        client = PlayerokClient(SimpleNamespace(get_me=get_me), contextlib.AsyncExitStack(), min_request_interval=0)

        snapshot = await client.get_account_snapshot()
        self.assertTrue(snapshot["has_confirmed_phone_number"])

    async def test_account_snapshot_preserves_explicit_false_and_treats_null_phone_flag_as_unknown(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        active_phone = SimpleNamespace(provider=SimpleNamespace(value="PHONE"), deleted_at=None)
        explicit_false = SimpleNamespace(
            id="seller-false", username="shop-owner", has_confirmed_phone_number=False,
            identities=[active_phone],
            raw={"id": "seller-false", "hasConfirmedPhoneNumber": False},
        )

        async def get_me_false():
            return explicit_false

        false_snapshot = await PlayerokClient(
            SimpleNamespace(get_me=get_me_false), contextlib.AsyncExitStack(),
        ).get_account_snapshot()
        self.assertIs(false_snapshot["has_confirmed_phone_number"], False)

        explicit_null = SimpleNamespace(
            id="seller-null", username="shop-owner", has_confirmed_phone_number=False,
            raw={"id": "seller-null", "hasConfirmedPhoneNumber": None},
        )

        async def get_me_null():
            return explicit_null

        null_snapshot = await PlayerokClient(
            SimpleNamespace(get_me=get_me_null), contextlib.AsyncExitStack(),
        ).get_account_snapshot()
        self.assertNotIn("has_confirmed_phone_number", null_snapshot)

    async def test_account_snapshot_does_not_treat_sdk_default_false_as_unconfirmed(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        sdk_user = SimpleNamespace(
            id="seller-sdk", username="shop-owner", testimonial_counter=84,
            has_confirmed_phone_number=False, profile=SimpleNamespace(rating=4.8),
            raw={"id": "seller-sdk", "username": "shop-owner", "testimonialCounter": 84},
        )
        async def get_me():
            return sdk_user
        client = PlayerokClient(SimpleNamespace(get_me=get_me), contextlib.AsyncExitStack(), min_request_interval=0)

        snapshot = await client.get_account_snapshot()
        self.assertEqual(snapshot["reviews_count"], 84)
        self.assertNotIn("has_confirmed_phone_number", snapshot)

    async def test_account_reviews_transactions_promotions_and_image_are_normalized(self):
        import contextlib
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        profile = SimpleNamespace(
            id="seller-1", username="shop-owner", role="SELLER", is_online=True,
            is_blocked=False, is_verified=True, rating=4.9, reviews_count=12,
            created_at=datetime(2025, 1, 1, tzinfo=timezone.utc), has_frozen_balance=False,
            has_confirmed_phone_number=True, can_publish_items=True, has_enabled_notifications=True,
            unread_chats_counter=2, email="private@example.test",
            balance=SimpleNamespace(value=1000, available=900, frozen=100, withdrawable=800),
        )
        review = SimpleNamespace(id="review-1", status="APPROVED", rating=5, text="Отлично",
                                 created_at="2026-12-11T10:00:00Z", updated_at=None,
                                 creator=SimpleNamespace(username="buyer-public"),
                                 deal=SimpleNamespace(item=SimpleNamespace(name="Product")))
        page_reviews = SimpleNamespace(reviews=[review], page_info=SimpleNamespace(has_next_page=True, end_cursor="rev-next"), total_count=31)
        transaction = SimpleNamespace(id="tx-1", operation="SALE", direction="IN", provider=SimpleNamespace(name="Wallet"),
                                      status="COMPLETED", status_description="Done", value=100, fee=5,
                                      created_at="2026-12-11T10:00:00Z", verified_at=None, completed_at=None,
                                      is_suspicious=False, props=SimpleNamespace(payment_account="DO_NOT_EXPOSE"))
        page_transactions = SimpleNamespace(transactions=[transaction],
                                             page_info=SimpleNamespace(has_next_page=False, end_cursor=None), total_count=1)
        item = SimpleNamespace(id="item-1", name="Owned item", price=500, raw_price=500, status="APPROVED",
                               priority="DEFAULT", user=SimpleNamespace(id="seller-1"), is_mine=False)
        class ItemApi:
            async def get(self, item_id=None, slug=None): return item
            async def priority_statuses(self, price, item_id=None):
                self.last_call = (price, item_id)
                return [SimpleNamespace(id="boost-1", price=25, name="Plus", type="PREMIUM", period=7,
                                        price_range=SimpleNamespace(min=100, max=10000), is_free=False)]
        item_api = ItemApi()
        sent = []
        account = SimpleNamespace(
            get=lambda: self_profile(), get_me=lambda: self_me(),
            items=item_api, get_my_reviews=lambda **kwargs: self_reviews(),
            get_transactions=lambda **kwargs: self_transactions(),
            send_message=lambda *args, **kwargs: self_send(sent, args, kwargs),
        )
        async def self_profile(): return SimpleNamespace(profile=profile)
        async def self_me(): return profile
        async def self_reviews(): return page_reviews
        async def self_transactions(): return page_transactions
        async def self_send(sent_list, args, kwargs): sent_list.append((args, kwargs))
        # Replace lambdas with true async methods (SDK methods are awaitable).
        async def get_account(): return SimpleNamespace(profile=profile, has_confirmed_phone_number=False)
        async def get_me(): return profile
        async def get_reviews(**kwargs): return page_reviews
        async def get_transactions(**kwargs): return page_transactions
        async def send_message(*args, **kwargs): sent.append((args, kwargs))
        async def get_balance(): return SimpleNamespace(available=900, value=900, frozen=0, withdrawable=900)
        async def buy_priority(item_id, status_id):
            item.priority = "PREMIUM"
            return item
        account.get_balance, account.increase_item_priority_status = get_balance, buy_priority
        account.get, account.get_me = get_account, get_me
        account.get_my_reviews, account.get_transactions = get_reviews, get_transactions
        account.send_message = send_message
        account.items = item_api
        client = PlayerokClient(account, contextlib.AsyncExitStack(), min_request_interval=0)

        snapshot = await client.get_account_snapshot()
        self.assertEqual(snapshot["username"], "shop-owner")
        self.assertEqual(snapshot["reviews_count"], 12)
        self.assertEqual(snapshot["rating"], 4.9)
        self.assertTrue(snapshot["has_confirmed_phone_number"])
        self.assertNotIn("email", snapshot)
        reviews = await client.list_my_reviews()
        self.assertEqual(reviews["items"][0]["item_name"], "Product")
        txs = await client.list_transactions()
        self.assertEqual(txs["items"][0]["value"], "100")
        self.assertNotIn("props", txs["items"][0])
        promotion = await client.get_promotion_options("item-1")
        self.assertEqual(promotion["options"][0]["price"], "25")
        self.assertTrue(promotion["purchase_available"])
        purchased = await client.purchase_promotion("item-1", "boost-1")
        self.assertEqual(purchased["status"], "confirmed")
        self.assertEqual(purchased["priority"], "PREMIUM")
        await client.send_message_with_image("chat-1", b"\x89PNG\r\n\x1a\nimg", "proof")
        self.assertEqual(sent[0][0], ("chat-1",))
        self.assertEqual(sent[0][1]["images"], [b"\x89PNG\r\n\x1a\nimg"])

    async def test_public_user_profile_uses_playerok_030_viewer_contract(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        calls = []
        async def get_user(*, user_id):
            calls.append(user_id)
            return SimpleNamespace(id=user_id, username="buyer_nick", display_name="Buyer")

        account = SimpleNamespace(viewer=SimpleNamespace(get_user=get_user))
        client = PlayerokClient(account, contextlib.AsyncExitStack(), min_request_interval=0)
        profile = await client.get_user_profile("buyer-123")
        self.assertEqual(calls, ["buyer-123"])
        self.assertEqual(profile, {"id": "buyer-123", "username": "buyer_nick", "display_name": "Buyer"})

    async def test_deal_problem_templates_and_report_use_only_current_seller_deal(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        templates = await client.list_deal_problem_templates("deal-1")
        self.assertEqual(templates["template_group"], "active")
        self.assertEqual(templates["items"][0]["id"], "problem-1")
        account = lib.Account.instances[-1]
        self.assertEqual(account.template_type, 0)
        result = await client.report_deal_problem("deal-1", "Покупатель не выходит на связь", "problem-1")
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(account.reported_problem, ("deal-1", "Покупатель не выходит на связь", "problem-1"))
        account.deals.current.direction = "IN"
        with self.assertRaises(Exception):
            await client.list_deal_problem_templates("deal-1")
        await client.close()

    async def test_factory_disables_nested_sdk_retries(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory(read_retry_attempts=3).create("tok")
        account = lib.Account.instances[-1]
        self.assertEqual(account.retries, 0)
        self.assertIsNone(account.rate_limit)
        await client.close()

    async def test_read_retries_network_errors_in_one_controlled_layer(self):
        install_fake_library()
        from playerok.client import PlayerokClient

        clock = [0.0]
        sleeps = []
        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        class NetworkError(Exception):
            pass

        client = PlayerokClient(
            object(), None, min_request_interval=0, read_retry_attempts=3,
            sleep=fake_sleep, monotonic=lambda: clock[0],
        )
        calls = 0
        async def read():
            nonlocal calls
            calls += 1
            if calls < 3:
                raise NetworkError("temporary")
            return "ok"

        self.assertEqual(await client._api_call(read), "ok")
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    async def test_read_401_refreshes_and_persists_rotated_session(self):
        import json
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory(read_retry_attempts=1).create("tok")
        account = client._account
        calls = {"read": 0, "refresh": 0}

        class SessionUnauthorized(lib.UnauthorizedError):
            status_code = 401

        async def refresh():
            calls["refresh"] += 1
            account.token = "refreshed-token"
            from http.cookiejar import Cookie
            jar = account.http.client.cookies.jar
            for name, value in (("access", "new-access"), ("refresh", "new-refresh")):
                jar.set_cookie(Cookie(
                    version=0, name=name, value=value, port=None, port_specified=False,
                    domain=".playerok.com", domain_specified=True, domain_initial_dot=True,
                    path="/", path_specified=True, secure=True, expires=None, discard=True,
                    comment=None, comment_url=None, rest={}, rfc2109=False,
                ))
            return types.SimpleNamespace(access_expires_at="2030-01-01T00:00:00Z")

        account.auth_service = types.SimpleNamespace(refresh=refresh)
        original_get_me = account.get_me
        async def get_me():
            calls["read"] += 1
            if calls["read"] == 1:
                raise SessionUnauthorized("expired")
            return await original_get_me()
        account.get_me = get_me
        persisted = []
        async def persist(value):
            persisted.append(json.loads(value))
        client.set_session_persist_callback(persist)

        result = await client._api_call(account.get_me)
        self.assertEqual(result.id, "acc-42")
        self.assertEqual(calls, {"read": 2, "refresh": 1})
        self.assertEqual(persisted[0]["token"], "refreshed-token")
        self.assertEqual({row["name"]: row["value"] for row in persisted[0]["cookies"]},
                         {"access": "new-access", "refresh": "new-refresh"})

    async def test_rate_limit_retry_after_is_not_forced_to_one_minute(self):
        import datetime
        from playerok.client import _rate_limit_delay

        class Limited(Exception):
            retry_after = 4.5

        self.assertEqual(_rate_limit_delay(Limited(), 90.0), 4.5)

    async def test_sdk_exception_namespace_and_status_codes_are_translated(self):
        from core.connections import ClientForbidden, ClientRateLimited, ClientAuthError
        from playerok.client import _translate

        class RateLimitError(Exception):
            status_code = None

        class ForbiddenError(Exception):
            status_code = None

        class UnauthorizedError(Exception):
            status_code = None

        self.assertIsInstance(_translate(RateLimitError()), ClientRateLimited)
        self.assertIsInstance(_translate(ForbiddenError()), ClientForbidden)
        self.assertIsInstance(_translate(UnauthorizedError()), ClientAuthError)

        class HttpError(Exception):
            def __init__(self, code):
                self.status_code = code

        self.assertIsInstance(_translate(HttpError(429)), ClientRateLimited)
        self.assertIsInstance(_translate(HttpError(403)), ClientForbidden)
        self.assertIsInstance(_translate(HttpError(401)), ClientAuthError)

    async def test_retry_after_header_is_honored_beyond_local_fallback(self):
        from playerok.client import _rate_limit_delay

        class Response:
            status_code = 429
            headers = {"Retry-After": "240"}

        class Limited(Exception):
            response = Response()

        self.assertEqual(_rate_limit_delay(Limited(), 90.0), 240.0)

    async def test_get_chat_normalizes_optional_message_history(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        chat = await client.get_chat("chat-1")
        self.assertEqual(chat["id"], "chat-1")
        self.assertEqual(chat["user_ids"], ["buyer-1"])
        self.assertEqual(chat["deal_ids"], ["deal-1"])
        self.assertEqual(chat["messages"], [{
            "id": "message-1", "text": "Здравствуйте", "sender_id": "buyer-1",
            "created_at": "2026-12-11T10:00:00Z",
        }])
        with self.assertRaises(Exception):
            await client.get_chat("missing-chat")
        await client.close()

    async def test_happy_path(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        self.assertEqual(await client.whoami(), "acc-42")
        self.assertEqual(lib.Account.instances[0].headers, {"Apollo-Require-Preflight": "true"})
        self.assertEqual(lib.Account.instances[0].retries, 0)
        self.assertIsNone(lib.Account.instances[0].rate_limit)
        await client.close()
        self.assertTrue(lib.Account.instances[0].closed)

    async def test_error_translation(self):
        from core.connections import ClientAuthError, ClientRateLimited, ClientTransientError
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        for raised, expected in ((lib.UnauthorizedError("токен tok"), ClientAuthError),
                                 (lib.RateLimitError(), ClientRateLimited),
                                 (RuntimeError("tok внутри"), ClientTransientError)):
            lib.Account.behavior = {"me": raised}
            with self.assertRaises(expected) as ctx:
                await client.whoami()
            self.assertNotIn("tok", str(ctx.exception))          # текст исходной ошибки (с секретом) не пробрасывается
            # После искусственного 429 сбрасываем cooldown только в тесте перевода ошибок.
            client._blocked_until = client._next_api_at = 0.0

    async def test_create_failure_closes_stack_and_translates(self):
        from core.connections import ClientAuthError
        lib = install_fake_library()
        lib.Account.behavior = {"enter": lib.UnauthorizedError()}
        from playerok.client import PlayerokClientFactory
        with self.assertRaises(ClientAuthError):
            await PlayerokClientFactory().create("tok")

    async def test_singleton_with_foreign_token_is_rejected(self):
        from core.connections import ClientError
        lib = install_fake_library(token_override="TOKEN-OF-ANOTHER-USER")
        from playerok.client import PlayerokClientFactory
        with self.assertRaises(ClientError):
            await PlayerokClientFactory().create("tok")
        self.assertTrue(lib.Account.instances[0].closed)        # чужой клиент закрыт, не используется

    async def test_edit_owned_item_uses_items_update(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        result = await client.edit_item("item-1", {"price": 5.0})
        self.assertEqual(result["price"], 5.0)
        self.assertEqual(result["id"], "item-1")

    async def test_edit_rejects_price_increase_for_approved_item(self):
        from core.connections import ClientValidationError
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        with self.assertRaises(ClientValidationError):
            await client.edit_item("item-1", {"price": 25.0})
        self.assertEqual(lib.Account.instances[0].items.current.price, 10)

    async def test_create_remove_item_and_confirm_deal_use_playerokapi_030_methods(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        created = await client.create_item({
            "game_category_id": "cat-1", "obtaining_type_id": "obt-1", "name": "New draft",
            "price": 100, "description": "Description",
            "options": [{"id": "option-1", "group": "group", "label": "Option",
                         "type": "SELECTOR", "field": "option", "value": "x", "value_range_limit": None}],
            "data_fields": [{"id": "field-1", "label": "Field", "type": "ITEM_DATA",
                             "input_type": "INPUT", "copyable": True, "hidden": False,
                             "required": True, "value": "y"}], "attachments": [b"\x89PNG\r\n\x1a\nimage-data"],
        })
        self.assertEqual(created["id"], "item-created")
        sent = lib.Account.instances[0].created_payload
        self.assertEqual(sent["data_fields"], {"field-1": "y"})
        self.assertEqual(sent["fields"]["attributes"]["options"][0]["type"], "SELECTOR")
        self.assertEqual(sent["attachments"][0].filename, "photo1.png")
        self.assertEqual(sent["attachments"][0].content_type, "image/png")
        self.assertTrue(await client.remove_item("item-created"))
        self.assertEqual(lib.Account.instances[0].removed_item_id, "item-created")
        lib.Account.instances[0].deals.current.status = "PAID"
        marked_sent = await client.mark_deal_sent("deal-1")
        self.assertEqual(marked_sent["status"], "SENT")
        confirmed = await client.confirm_deal("deal-1")
        self.assertEqual(confirmed["status"], "CONFIRMED")

    async def test_publish_uses_documented_update_for_keep_in_sale(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        account = lib.Account.instances[0]
        updates = []
        publishes = []
        original_update = account.items.update
        original_publish = account.items.publish

        async def capture_update(item_id, changes):
            updates.append((item_id, dict(changes)))
            return await original_update(item_id, changes)

        async def capture_publish(item_id, **kwargs):
            publishes.append((item_id, dict(kwargs)))
            return await original_publish(item_id, **kwargs)

        account.items.update = capture_update
        account.items.publish = capture_publish
        await client.publish_item("item-1", "free-default", keep_in_sale=True)
        self.assertEqual(updates, [("item-1", {"keepInSale": True})])
        self.assertEqual(publishes, [("item-1", {"priority_statuses": ["free-default"]})])

    async def test_remove_item_waits_for_delayed_status_without_repeating_mutation(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        account = lib.Account.instances[0]
        account.items.current.id = "item-delayed"
        account.items.current.status = "APPROVED"
        original_get = account.items.get
        original_remove = account.items.remove
        stale_reads = 0
        mutation_calls = 0

        async def delayed_get(item_id=None, slug=None):
            nonlocal stale_reads
            if getattr(account, "removed_item_id", None) == "item-delayed" and stale_reads == 0:
                stale_reads += 1
                return types.SimpleNamespace(
                    id="item-delayed", name="Old", price=10, status="APPROVED",
                    description="", user=types.SimpleNamespace(id="acc-42"), is_mine=False,
                )
            return await original_get(item_id=item_id, slug=slug)

        async def counted_remove(item_id):
            nonlocal mutation_calls
            mutation_calls += 1
            return await original_remove(item_id)

        account.items.get = delayed_get
        account.items.remove = counted_remove
        self.assertTrue(await client.remove_item("item-delayed", expected_status="APPROVED"))
        self.assertEqual(stale_reads, 1)
        self.assertEqual(mutation_calls, 1)  # GET повторён, DELETE — нет

    async def test_create_item_rejects_buyer_obtaining_fields(self):
        from core.connections import ClientValidationError
        install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        with self.assertRaises(ClientValidationError):
            await client.create_item({
                "game_category_id": "cat-1", "obtaining_type_id": "obt-1", "name": "New",
                "price": 100, "description": "Description", "options": [],
                "data_fields": [{"id": "field-1", "label": "Buyer field", "type": "OBTAINING_DATA",
                                 "input_type": "INPUT", "copyable": False, "hidden": False,
                                 "required": True, "value": None}],
            })

    async def test_list_my_items_uses_api_page_limit_and_returns_approval_date(self):
        from playerok.client import PlayerokClient
        calls = []
        async def search(**kwargs):
            calls.append(kwargs)
            item = types.SimpleNamespace(id="old", name="Old", price=10, status="APPROVED",
                user=types.SimpleNamespace(id="acc-42"), is_mine=False,
                approval_date="2026-11-01T10:00:00+00:00", created_at="2026-10-30T10:00:00+00:00",
                description="Логин: old_login")
            return types.SimpleNamespace(items=[item], has_next_page=False, end_cursor=None, total_count=1)
        async def get_me():
            return types.SimpleNamespace(id="acc-42")
        account = types.SimpleNamespace(get_me=get_me, items=types.SimpleNamespace(search=search))
        client = PlayerokClient(account, None)
        page = await client.list_my_items("APPROVED", None, 100)
        self.assertEqual(calls[0]["first"], 24)
        self.assertEqual(page["items"][0]["approval_date"], "2026-11-01T10:00:00Z")
        self.assertEqual(page["items"][0]["created_at"], "2026-10-30T10:00:00Z")
        self.assertEqual(page["items"][0]["description"], "Логин: old_login")
        self.assertIn("old", client._owned_item_ids)

    async def test_list_my_items_requests_myitemprofile_metrics_and_pagination(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        captured = {}

        async def get_me():
            return SimpleNamespace(id="seller-7")

        async def execute(query, variables, *, operation_name=None, **kwargs):
            captured.update(query=query, variables=variables, operation_name=operation_name)
            return {"items": {
                "edges": [{"node": {
                    # PlayerokAPI 0.3.0 uses MyItemProfile as the list typename.
                    "__typename": "MyItemProfile", "id": "item-7", "name": "Test",
                    "price": 100, "rawPrice": 100, "status": "APPROVED",
                    "user": {"id": "seller-7"}, "viewsCounter": 1234,
                    "dealsCounter": 8, "createdAt": "2026-11-01T00:00:00Z",
                    "approvalDate": "2026-11-02T00:00:00Z",
                }}],
                "pageInfo": {"hasNextPage": True, "endCursor": "next-cursor"},
                "totalCount": 29,
            }}

        account = SimpleNamespace(get_me=get_me, items=SimpleNamespace(),
                                  graphql=SimpleNamespace(execute=execute))
        page = await PlayerokClient(account, contextlib.AsyncExitStack()).list_my_items("APPROVED", "old-cursor", 100)

        self.assertIn("__typename id slug name price rawPrice status priority", captured["query"])
        self.assertIn("... on MyItemProfile { viewsCounter dealsCounter createdAt approvalDate }", captured["query"])
        self.assertNotIn("viewsCounter dealsCounter createdAt approvalDate", captured["query"].split("... on MyItemProfile")[0])
        self.assertNotIn("description", captured["query"])
        self.assertEqual(captured["variables"]["filter"], {"userId": "seller-7", "status": "APPROVED"})
        self.assertEqual(captured["variables"]["pagination"], {"first": 24, "after": "old-cursor"})
        self.assertEqual(page["items"][0]["views_counter"], 1234)
        self.assertEqual(page["items"][0]["deals_counter"], 8)
        self.assertTrue(page["has_next"])
        self.assertEqual(page["end_cursor"], "next-cursor")
        self.assertEqual(page["total"], 29)

    async def test_list_my_items_falls_back_to_sdk_when_metrics_graphql_returns_500(self):
        import contextlib
        from types import SimpleNamespace
        from playerok.client import PlayerokClient

        class ServerError(Exception):
            status_code = 500

        calls = {"graphql": 0, "search": 0}

        async def get_me():
            return SimpleNamespace(id="seller-500")

        async def execute(*args, **kwargs):
            calls["graphql"] += 1
            raise ServerError("upstream failure")

        async def search(**kwargs):
            calls["search"] += 1
            item = SimpleNamespace(
                id="item-fallback", name="Fallback item", price=50, status="APPROVED",
                user=SimpleNamespace(id="seller-500"), is_mine=False,
                created_at="2026-12-01T00:00:00Z", approval_date=None,
            )
            return SimpleNamespace(items=[item], has_next_page=False,
                                   end_cursor=None, total_count=1)

        account = SimpleNamespace(
            get_me=get_me,
            items=SimpleNamespace(search=search),
            graphql=SimpleNamespace(execute=execute),
        )
        client = PlayerokClient(account, contextlib.AsyncExitStack(), sleep=lambda _: asyncio.sleep(0))
        page = await client.list_my_items("APPROVED", None, 24)

        self.assertEqual(calls, {"graphql": 1, "search": 1})
        self.assertEqual(page["items"][0]["id"], "item-fallback")
        self.assertFalse(page["has_next"])

    async def test_approval_date_skips_duplicate_ownership_request_after_item_search(self):
        from playerok.client import PlayerokClient
        calls = {"get": 0, "graphql": 0}

        async def get_me():
            return types.SimpleNamespace(id="acc-42")

        async def search(**kwargs):
            item = types.SimpleNamespace(id="old", name="Old", price=10, status="APPROVED",
                user=types.SimpleNamespace(id="acc-42"), is_mine=False, approval_date=None)
            return types.SimpleNamespace(items=[item], has_next_page=False, end_cursor=None, total_count=1)

        async def get_item(item_id=None):
            calls["get"] += 1
            raise AssertionError("проверка владения уже выполнена list_my_items")

        async def graphql_execute(*args, **kwargs):
            calls["graphql"] += 1
            return {"item": {"approvalDate": "2026-11-01T10:00:00Z"}}

        account = types.SimpleNamespace(
            get_me=get_me,
            items=types.SimpleNamespace(search=search, get=get_item),
            graphql=types.SimpleNamespace(execute=graphql_execute),
        )
        client = PlayerokClient(account, None)
        await client.list_my_items("APPROVED", None, 24)
        value = await client.get_item_approval_date("old")
        self.assertEqual(value, "2026-11-01T10:00:00Z")
        self.assertEqual(calls, {"get": 0, "graphql": 2})

    async def test_get_item_returns_owned_item_and_description(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        lib.Account.instances[0].items.current.description = "Owned description"
        result = await client.get_item("item-1")
        self.assertEqual(result["description"], "Owned description")

    async def test_get_item_rejects_foreign_item(self):
        lib = install_fake_library()
        from core.connections import ClientTransientError
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        lib.Account.instances[0].items.current.user.id = "another-account"
        with self.assertRaises(ClientTransientError):
            await client.get_item("item-1")

    async def test_item_structure_falls_back_to_graphql_after_items_get_500(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        account = client._account

        class ServerError(Exception):
            status_code = 500

        async def broken_get(item_id=None, slug=None):
            raise ServerError("temporary server error")

        account.items.get = broken_get
        calls = []

        async def execute(query, variables, operation_name=None, auth=False):
            calls.append(operation_name)
            self.assertEqual(variables["id"], "00000000-0000-4000-8000-000000000001")
            return {"item": {
                "id": "item-public",
                "category": {"id": "category-1"},
                "obtainingType": {"id": "obtaining-1"},
                "attributes": {"options": [{"id": "o1", "group": "g", "label": "Server",
                                              "type": "SELECTOR", "field": "server", "value": "EU"}]},
            }}

        account.graphql = types.SimpleNamespace(execute=execute)
        result = await client.get_item_structure("00000000-0000-4000-8000-000000000001")
        self.assertEqual(result["category_id"], "category-1")
        self.assertEqual(result["obtaining_id"], "obtaining-1")
        self.assertEqual([row["id"] for row in result["attributes"]["options"]], ["o1"])
        self.assertEqual(calls, ["ListingItemStructure"])

    async def test_item_structure_uses_account_get_item_fallback(self):
        install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        account = client._account

        class ServerError(Exception):
            status_code = 500

        async def broken_get(item_id=None, slug=None):
            raise ServerError("temporary")

        async def account_get_item(id=None):
            self.assertEqual(id, "00000000-0000-4000-8000-000000000001")
            return types.SimpleNamespace(
                id=id,
                category=types.SimpleNamespace(id="category-account"),
                obtaining_type=types.SimpleNamespace(id="obtaining-account"),
                attributes={"options": []},
            )

        account.items.get = broken_get
        account.get_item = account_get_item
        result = await client.get_item_structure("00000000-0000-4000-8000-000000000001")
        self.assertEqual((result["category_id"], result["obtaining_id"]),
                         ("category-account", "obtaining-account"))

    async def test_recreate_snapshot_uses_account_get_item_after_items_get_500(self):
        install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        account = client._account

        class ServerError(Exception):
            status_code = 500

        async def broken_get(item_id=None, slug=None):
            raise ServerError("temporary")

        async def account_get_item(id=None):
            return types.SimpleNamespace(
                id=id, name="My card", price=100, status="APPROVED", description="Description",
                user=types.SimpleNamespace(id="acc-42"), is_mine=False,
                category=types.SimpleNamespace(id="category-1"),
                obtaining_type=types.SimpleNamespace(id="obtaining-1"),
                attributes={"options": [{"id": "o1"}]},
                attachments=[types.SimpleNamespace(url="https://cdn.example/image.jpg")],
            )

        account.items.get = broken_get
        account.get_item = account_get_item
        calls = []

        async def execute(query, variables, operation_name=None, auth=False):
            calls.append(operation_name)
            return {"item": {
                "attributes": {"options": [{"id": "o1"}]},
                "dataMask": {"masked": False, "canReveal": True},
                "dataFields": [{"id": "field-1", "value": "safe-test-value"}],
                "obtainingType": {"id": "obtaining-1"},
                "approvalDate": "2026-01-01T00:00:00Z",
            }}

        account.graphql = types.SimpleNamespace(execute=execute)
        snapshot = await client.get_recreate_snapshot("00000000-0000-4000-8000-000000000001")
        self.assertEqual(snapshot["id"], "00000000-0000-4000-8000-000000000001")
        self.assertEqual(snapshot["fields"], [{"fieldId": "field-1", "value": "safe-test-value"}])
        self.assertEqual(snapshot["blockers"], [])
        self.assertEqual(calls, ["RecreateItemSnapshotDetails"])

    async def test_recreate_snapshot_accepts_explicitly_empty_attributes_and_data_fields(self):
        install_fake_library()
        from playerok.client import PlayerokClientFactory

        client = await PlayerokClientFactory().create("tok")
        item = client._account.items.current
        item.description = "Description"
        item.category = types.SimpleNamespace(id="category-1")
        item.obtaining_type = types.SimpleNamespace(id="obtaining-1")
        item.attributes = {}
        item.attachments = [types.SimpleNamespace(url="https://cdn.example/image.jpg")]

        async def execute(query, variables, operation_name=None, auth=False):
            return {"item": {
                "attributes": {},
                "dataFields": [],
                "dataMask": {"masked": False, "canReveal": True},
                "obtainingType": {"id": "obtaining-1"},
                "approvalDate": "2026-01-01T00:00:00Z",
            }}

        client._account.graphql = types.SimpleNamespace(execute=execute)
        snapshot = await client.get_recreate_snapshot("item-1")
        self.assertEqual(snapshot["attributes"], {})
        self.assertEqual(snapshot["fields"], [])
        self.assertNotIn("характеристики не прочитаны", snapshot["blockers"])
        self.assertNotIn("поля товара не прочитаны", snapshot["blockers"])

    async def test_recreate_snapshot_accepts_explicit_null_attributes_and_data_fields(self):
        install_fake_library()
        from playerok.client import PlayerokClientFactory

        client = await PlayerokClientFactory().create("tok")
        item = client._account.items.current
        item.description = "Description"
        item.category = types.SimpleNamespace(id="category-1")
        item.obtaining_type = types.SimpleNamespace(id="obtaining-1")
        item.attachments = [types.SimpleNamespace(url="https://cdn.example/image.jpg")]
        # Симулируем PlayerokAPI 0.3.x: типизированные свойства нормализованы,
        # но raw payload подтверждает, что API действительно вернул null.
        item.attributes = {}
        item.raw = {"attributes": None, "dataFields": None}

        async def execute(query, variables, operation_name=None, auth=False):
            return {"item": {
                "attributes": None,
                "dataFields": None,
                "dataMask": {"masked": False, "canReveal": True},
                "obtainingType": {"id": "obtaining-1"},
                "approvalDate": "2026-01-01T00:00:00Z",
            }}

        client._account.graphql = types.SimpleNamespace(execute=execute)
        snapshot = await client.get_recreate_snapshot("item-1")
        self.assertEqual(snapshot["attributes"], {})
        self.assertEqual(snapshot["fields"], [])
        self.assertNotIn("характеристики не прочитаны", snapshot["blockers"])
        self.assertNotIn("поля товара не прочитаны", snapshot["blockers"])

    async def test_recreate_snapshot_still_blocks_when_attributes_were_not_returned(self):
        install_fake_library()
        from playerok.client import PlayerokClientFactory

        client = await PlayerokClientFactory().create("tok")
        item = client._account.items.current
        item.description = "Description"
        item.category = types.SimpleNamespace(id="category-1")
        item.obtaining_type = types.SimpleNamespace(id="obtaining-1")
        item.attachments = [types.SimpleNamespace(url="https://cdn.example/image.jpg")]

        async def execute(query, variables, operation_name=None, auth=False):
            return {"item": {
                "dataFields": [{"id": "field-1", "value": "value"}],
                "dataMask": {"masked": False, "canReveal": True},
                "obtainingType": {"id": "obtaining-1"},
                "approvalDate": "2026-01-01T00:00:00Z",
            }}

        client._account.graphql = types.SimpleNamespace(execute=execute)
        snapshot = await client.get_recreate_snapshot("item-1")
        self.assertIn("характеристики не прочитаны", snapshot["blockers"])

    async def test_item_structure_of_foreign_item_has_no_content(self):
        install_fake_library()
        from playerok.client import PlayerokClientFactory

        client = await PlayerokClientFactory().create("tok")
        item = client._account.items.current
        item.user.id = "another-account"
        item.name, item.description = "Чужое название", "Чужое описание"
        item.category = types.SimpleNamespace(id="cat-1")
        item.obtaining_type = types.SimpleNamespace(id="obt-1")
        item.attributes = {"options": [
            {"id": "o1", "group": "g", "label": "Server", "type": "SELECTOR", "field": "server", "value": "EU", "note": "x"},
            {"id": "o2", "label": "Free text", "type": "TEXT", "value": "чужой текст"}]}
        structure = await client.get_item_structure("item-1")
        self.assertEqual(set(structure), {"item_id", "category_id", "obtaining_id", "attributes"})
        self.assertEqual(structure["item_id"], "item-1")
        self.assertEqual(structure["category_id"], "cat-1")
        self.assertEqual([o["id"] for o in structure["attributes"]["options"]], ["o1"])   # свободный текст не переносим
        self.assertNotIn("note", structure["attributes"]["options"][0])
        self.assertNotIn("Чужое", repr(structure))

    async def test_recreate_snapshot_distinguishes_foreign_and_missing_items(self):
        install_fake_library()
        from core.connections import ClientItemNotFound, ClientItemNotOwned
        from playerok.client import PlayerokClientFactory

        client = await PlayerokClientFactory().create("tok")
        account = client._account
        account.items.current.user.id = "another-account"
        with self.assertRaises(ClientItemNotOwned):
            await client.get_recreate_snapshot("item-1")

        async def missing(item_id=None, slug=None):
            return None

        account.items.get = missing
        with self.assertRaises(ClientItemNotFound):
            await client.get_recreate_snapshot("missing-item")

    async def test_edit_rejects_foreign_item_before_update(self):
        lib = install_fake_library()
        from core.connections import ClientTransientError
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        account = lib.Account.instances[0]
        account.items.current.user.id = "another-account"
        called = False
        async def forbidden_update(*args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("must not update foreign item")
        account.items.update = forbidden_update
        with self.assertRaises(ClientTransientError):
            await client.edit_item("item-1", {"name": "changed"})
        self.assertFalse(called)

    async def test_edit_rejects_unapproved_fields(self):
        install_fake_library()
        from core.connections import ClientTransientError
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        with self.assertRaises(ClientTransientError):
            await client.edit_item("item-1", {"status": "APPROVED"})

    async def test_api_reads_wait_and_resume_after_429(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClient

        clock = [100.0]
        sleeps = []
        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        client = PlayerokClient(
            object(), None, min_request_interval=3.0, rate_limit_base=90.0,
            read_retry_attempts=2, sleep=fake_sleep, monotonic=lambda: clock[0],
        )
        calls = [0]
        async def read_page(cursor):
            calls[0] += 1
            if calls[0] == 1:
                raise lib.RateLimitError()
            return {"cursor": cursor}

        result = await client._api_call(read_page, "same-cursor")
        self.assertEqual(result, {"cursor": "same-cursor"})
        self.assertEqual(calls[0], 2)  # повторяется тот же запрос, а не сканирование с начала
        self.assertEqual(sleeps, [90.0])

        await client._api_call(read_page, "next-cursor")
        self.assertEqual(sleeps[-1], 3.0)  # общий интервал между всеми API-вызовами

    async def test_request_interval_backs_off_after_rate_limit(self):
        lib = install_fake_library()
        from playerok.client import PlayerokClient
        clock = [100.0]
        async def fake_sleep(seconds):
            clock[0] += seconds
        client = PlayerokClient(
            object(), None, min_request_interval=1.0, read_retry_attempts=2,
            sleep=fake_sleep, monotonic=lambda: clock[0],
        )
        calls = [0]
        async def read():
            calls[0] += 1
            if calls[0] == 1:
                raise lib.RateLimitError()
            return "ok"
        self.assertEqual(await client._api_call(read), "ok")
        self.assertEqual(client._min_request_interval, 2.0)

    async def test_mutations_are_not_replayed_after_429(self):
        lib = install_fake_library()
        from core.connections import ClientRateLimited
        from playerok.client import PlayerokClient

        clock = [0.0]
        async def fake_sleep(seconds):
            clock[0] += seconds
        client = PlayerokClient(object(), None, min_request_interval=0,
                                sleep=fake_sleep, monotonic=lambda: clock[0])
        writes = [0]
        async def write_once():
            writes[0] += 1
            raise lib.RateLimitError()
        with self.assertRaises(ClientRateLimited) as caught:
            await client._api_call(write_once, retry_on_rate_limit=False)
        self.assertEqual(writes[0], 1)
        self.assertEqual(caught.exception.retry_after, 90.0)

    async def test_missing_account_id(self):
        from core.connections import ClientTransientError
        lib = install_fake_library()
        from playerok.client import PlayerokClientFactory
        client = await PlayerokClientFactory().create("tok")
        client._account.get_me = _no_id
        with self.assertRaises(ClientTransientError):
            await client.whoami()


async def _no_id():
    return types.SimpleNamespace(id=None)


if __name__ == "__main__":
    unittest.main()

