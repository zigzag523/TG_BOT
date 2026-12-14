from __future__ import annotations
import asyncio
import unittest
from unittest.mock import patch
from modules.plugin_manager import KOSellClient


class TestKOSellOfflineClient(unittest.TestCase):
    def test_issue_scopes_customer_and_idempotency(self):
        captured = {}
        class Response:
            status_code = 200
            headers = {}
            def json(self): return {"committed": True, "issue_id": 42}
        class FakeHttp:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def request(self, method, url, **kwargs):
                captured.update(method=method, url=url, kwargs=kwargs)
                return Response()
        key = "12121212-1212-4121-8121-121212121212"
        with patch("modules.plugin_manager.httpx.AsyncClient", return_value=FakeHttp()):
            result = asyncio.run(KOSellClient("offline-secret-123").offline_issue(7, "customer_42", key))
        self.assertTrue(result["committed"])
        self.assertEqual(captured["url"], "https://ru.kosell.store/api/v1/offline/games/7/issue")
        self.assertEqual(captured["kwargs"]["params"], {"buyer_ref": "customer_42"})
        self.assertEqual(captured["kwargs"]["headers"]["Idempotency-Key"], key)

    def test_buyer_ref_validation(self):
        client = KOSellClient("offline-secret-123")
        with self.assertRaises(ValueError):
            asyncio.run(client.offline_catalog("../other"))
        with self.assertRaises(ValueError):
            asyncio.run(client.offline_issue(3, "", "12121212-1212-4121-8121-121212121212"))

    def test_customer_endpoints_keep_buyer_scope_and_cursor(self):
        calls = []
        class Response:
            status_code = 200
            headers = {}
            def json(self): return {"buyers": [], "next_cursor": None}
        class FakeHttp:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def request(self, method, url, **kwargs):
                calls.append((method, url, kwargs)); return Response()
        with patch("modules.plugin_manager.httpx.AsyncClient", return_value=FakeHttp()):
            client = KOSellClient("offline-secret-123")
            asyncio.run(client.offline_buyers(search="po_", limit=25, before=987))
            asyncio.run(client.offline_account(77, "customer_42"))
        self.assertEqual(calls[0][1], "https://ru.kosell.store/api/v1/offline/buyers")
        self.assertEqual(calls[0][2]["params"], {"limit": 25, "search": "po_", "before": 987})
        self.assertEqual(calls[1][1], "https://ru.kosell.store/api/v1/offline/games/77/account")
        self.assertEqual(calls[1][2]["params"], {"buyer_ref": "customer_42"})

    def test_denuvo_replace_uses_original_issue_and_persisted_uuid(self):
        captured = {}
        class Response:
            status_code = 200
            headers = {}
            def json(self): return {"committed": True, "issue_id": 91}
        class FakeHttp:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def request(self, method, url, **kwargs):
                captured.update(method=method, url=url, kwargs=kwargs); return Response()
        key = "45454545-4545-4454-8454-454545454545"
        with patch("modules.plugin_manager.httpx.AsyncClient", return_value=FakeHttp()):
            result = asyncio.run(KOSellClient("offline-secret-123").offline_replace(77, 90, "customer_42", key))
        self.assertTrue(result["committed"])
        self.assertEqual(captured["url"], "https://ru.kosell.store/api/v1/offline/games/77/replace")
        self.assertEqual(captured["kwargs"]["params"], {"buyer_ref": "customer_42"})
        self.assertEqual(captured["kwargs"]["json"], {"from_issue_id": 90})
        self.assertEqual(captured["kwargs"]["headers"]["Idempotency-Key"], key)

    def test_subscription_purchase_uses_saved_uuid(self):
        captured = {}
        class Response:
            status_code = 200
            headers = {}
            def json(self): return {"status": "paid"}
        class FakeHttp:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def request(self, method, url, **kwargs):
                captured.update(url=url, kwargs=kwargs); return Response()
        key = "34343434-3434-4343-8343-343434343434"
        with patch("modules.plugin_manager.httpx.AsyncClient", return_value=FakeHttp()):
            asyncio.run(KOSellClient("offline-secret-123").offline_subscription_purchase("quote-1", key))
        self.assertEqual(captured["kwargs"]["json"], {"quote_id": "quote-1"})
        self.assertEqual(captured["kwargs"]["headers"]["Idempotency-Key"], key)


if __name__ == "__main__":
    unittest.main()
