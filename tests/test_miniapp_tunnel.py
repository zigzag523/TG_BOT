from __future__ import annotations

import asyncio
import unittest
from unittest import mock

import httpx

from bot.miniapp.tunnel import (
    DEFAULT_READINESS_TIMEOUT,
    CloudflareQuickTunnel,
    extract_quick_tunnel_url,
    wait_for_tunnel_ready,
)


class TestCloudflareQuickTunnelParsing(unittest.TestCase):
    def test_extracts_url_from_cloudflared_output(self):
        line = "Your quick Tunnel has been created! Visit it at https://quiet-forest-123.trycloudflare.com"
        self.assertEqual(
            extract_quick_tunnel_url(line),
            "https://quiet-forest-123.trycloudflare.com",
        )

    def test_rejects_non_cloudflare_urls(self):
        self.assertIsNone(extract_quick_tunnel_url("https://example.com"))
        self.assertIsNone(extract_quick_tunnel_url("Tunnel connection established"))

    def test_removes_trailing_punctuation(self):
        self.assertEqual(
            extract_quick_tunnel_url("https://quiet-forest.trycloudflare.com."),
            "https://quiet-forest.trycloudflare.com",
        )


class _FakeResponse:
    def __init__(self, status_code: int):
        self.status_code = status_code


class _FakeClient:
    """Имитирует публичный URL: 'dns' — имя ещё не резолвится, число — HTTP-статус."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def get(self, url, headers=None):
        self.calls += 1
        outcome = self.outcomes[min(self.calls - 1, len(self.outcomes) - 1)]
        if outcome == "dns":
            raise httpx.ConnectError("Name or service not known")
        return _FakeResponse(int(outcome))


class TestTunnelReadiness(unittest.IsolatedAsyncioTestCase):
    def test_default_timeout_outlasts_negative_dns_cache(self):
        # Cloudflare отвечает NXDOMAIN с TTL 60 с, пока запись Quick Tunnel не появилась.
        self.assertGreater(DEFAULT_READINESS_TIMEOUT, 60.0)

    async def test_waits_until_public_url_answers(self):
        client = _FakeClient(["dns", "dns", 200])
        ready = await wait_for_tunnel_ready(
            "https://quiet-forest.trycloudflare.com", timeout=5.0, interval=0.01, client=client
        )
        self.assertTrue(ready)
        self.assertEqual(client.calls, 3)

    async def test_gives_up_when_host_never_resolves(self):
        client = _FakeClient(["dns"])
        ready = await wait_for_tunnel_ready(
            "https://quiet-forest.trycloudflare.com", timeout=0.05, interval=0.01, client=client
        )
        self.assertFalse(ready)
        self.assertGreaterEqual(client.calls, 2)

    async def test_server_error_is_not_treated_as_ready(self):
        client = _FakeClient([502, 200])
        ready = await wait_for_tunnel_ready(
            "https://quiet-forest.trycloudflare.com", timeout=5.0, interval=0.01, client=client
        )
        self.assertTrue(ready)
        self.assertEqual(client.calls, 2)


class _FakeProcess:
    def __init__(self, line: str):
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data((line + "\n").encode())
        self.stdout.feed_eof()
        self.returncode = None

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode


class TestCloudflareQuickTunnelStart(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.process = _FakeProcess(
            "Your quick Tunnel has been created! Visit it at https://quiet-forest-123.trycloudflare.com"
        )
        self.patch = mock.patch(
            "bot.miniapp.tunnel.asyncio.create_subprocess_exec",
            new=mock.AsyncMock(return_value=self.process),
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.executable_patch = mock.patch("bot.miniapp.tunnel.shutil.which", return_value="/usr/bin/cloudflared")
        self.executable_patch.start()
        self.addCleanup(self.executable_patch.stop)

    async def test_start_returns_url_without_blocking_on_dns(self):
        async def probe(url, *, timeout, interval):
            raise AssertionError("start must not wait for DNS readiness")

        tunnel = CloudflareQuickTunnel(ready_probe=probe)
        url = await tunnel.start("http://127.0.0.1:8090")
        try:
            self.assertEqual(url, "https://quiet-forest-123.trycloudflare.com")
            self.assertEqual(tunnel.url, url)
        finally:
            await tunnel.stop()

    async def test_wait_until_ready_probes_public_url_after_start(self):
        probed = []

        async def probe(url, *, timeout, interval):
            probed.append((url, timeout, interval))
            return True

        tunnel = CloudflareQuickTunnel(ready_probe=probe, readiness_timeout=30.0, readiness_interval=0.2)
        await tunnel.start("http://127.0.0.1:8090")
        try:
            self.assertTrue(await tunnel.wait_until_ready())
            self.assertEqual(
                probed,
                [("https://quiet-forest-123.trycloudflare.com", 30.0, 0.2)],
            )
        finally:
            await tunnel.stop()

    async def test_wait_until_ready_returns_false_when_host_not_resolvable_yet(self):
        async def probe(url, *, timeout, interval):
            return False

        tunnel = CloudflareQuickTunnel(ready_probe=probe, readiness_timeout=1.0)
        await tunnel.start("http://127.0.0.1:8090")
        try:
            self.assertFalse(await tunnel.wait_until_ready())
        finally:
            await tunnel.stop()

    async def test_wait_until_ready_returns_false_without_url(self):
        tunnel = CloudflareQuickTunnel()
        self.assertFalse(await tunnel.wait_until_ready())

    async def test_probe_is_skipped_when_readiness_timeout_disabled(self):
        async def probe(url, *, timeout, interval):
            raise AssertionError("probe must not be called")

        tunnel = CloudflareQuickTunnel(ready_probe=probe, readiness_timeout=0)
        await tunnel.start("http://127.0.0.1:8090")
        try:
            self.assertTrue(await tunnel.wait_until_ready())
        finally:
            await tunnel.stop()

    async def test_probe_exception_does_not_fail_wait(self):
        async def probe(url, *, timeout, interval):
            raise RuntimeError("probe crashed")

        tunnel = CloudflareQuickTunnel(ready_probe=probe, readiness_timeout=1.0)
        await tunnel.start("http://127.0.0.1:8090")
        try:
            self.assertFalse(await tunnel.wait_until_ready())
        finally:
            await tunnel.stop()


if __name__ == "__main__":
    unittest.main()
