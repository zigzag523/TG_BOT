import asyncio
import unittest

from modules.duplicates import fetch_details, find_duplicates


class DuplicateSpeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_description_already_returned_by_item_search(self):
        class Client:
            calls = 0
            async def get_item(self, item_id):
                self.calls += 1
                raise AssertionError("не должен запрашивать карточку повторно")

        client = Client()
        items = [
            {"id": "a", "name": "Аккаунт", "price": 100, "status": "APPROVED",
             "description": "Логин: account123"},
            {"id": "b", "name": "Аккаунт", "price": 100, "status": "DRAFT",
             "description": "Login: account123"},
        ]
        rows, truncated = await fetch_details(client, items)
        self.assertFalse(truncated)
        self.assertEqual(client.calls, 0)
        self.assertEqual(len(find_duplicates(rows)["by_login"]), 1)

    async def test_missing_descriptions_are_fetched_with_bounded_parallelism(self):
        class Client:
            active = peak = 0
            async def get_item(self, item_id):
                self.active += 1
                self.peak = max(self.peak, self.active)
                await asyncio.sleep(0.005)
                self.active -= 1
                return {"description": f"Login: user{item_id}"}

        client = Client()
        progress = []
        rows, truncated = await fetch_details(
            client,
            [{"id": str(i), "name": "n", "price": i, "status": "APPROVED"} for i in range(12)],
            progress=lambda text: _collect(progress, text),
        )
        self.assertFalse(truncated)
        self.assertEqual(len(rows), 12)
        self.assertEqual(client.peak, 3)
        self.assertTrue(progress)


async def _collect(target: list[str], text: str) -> None:
    target.append(text)


if __name__ == "__main__":
    unittest.main()
