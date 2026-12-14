from __future__ import annotations

import unittest
from types import SimpleNamespace

from modules.relist import RelistService


class _Client:
    def __init__(self):
        self.reads = []

    async def list_my_items(self, status, cursor, limit):
        self.reads.append((status, cursor, limit))
        return {
            "items": [{"id": "item-b", "name": "Not previewed", "status": "EXPIRED"}],
            "end_cursor": None,
            "has_next": False,
        }

    async def get_item(self, item_id):
        raise AssertionError(f"unexpected write-path lookup for {item_id}")


class TestRelistSelectedPreview(unittest.IsolatedAsyncioTestCase):
    async def test_run_does_not_substitute_another_expired_item(self):
        client = _Client()
        scope = SimpleNamespace(relist_verified_count=lambda: 1)
        ctx = SimpleNamespace(scope=scope)
        service = RelistService(repo=SimpleNamespace(), sleep=_no_sleep)

        report = await service.run(ctx, client, 1, selected_item_ids={"item-a"})

        self.assertEqual(report["found"], 0)
        self.assertEqual(report["verified"], [])
        self.assertEqual(report["failed"], [])
        self.assertEqual(len(client.reads), 1)


async def _no_sleep(_seconds: float) -> None:
    return None


if __name__ == "__main__":
    unittest.main()
