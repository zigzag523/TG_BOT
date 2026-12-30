"""Провайдеры переиспользуют HTTP-клиент (keep-alive) в пределах event loop."""
from __future__ import annotations

import asyncio

import modules.plugin_manager as plugin_manager


class _FakeClient:
    instances = 0

    def __init__(self, *, timeout: float, follow_redirects: bool = False):
        type(self).instances += 1
        self.timeout = timeout
        self.follow_redirects = follow_redirects


def test_shared_http_client_is_reused_per_timeout(monkeypatch):
    _FakeClient.instances = 0
    monkeypatch.setattr(plugin_manager.httpx, "AsyncClient", _FakeClient)

    async def scenario():
        first = plugin_manager._shared_http_client(timeout=5.0)
        second = plugin_manager._shared_http_client(timeout=5.0)
        different = plugin_manager._shared_http_client(timeout=7.0)
        return first, second, different

    first, second, different = asyncio.run(scenario())
    assert first is second
    assert first is not different
    assert _FakeClient.instances == 2
