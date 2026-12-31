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

    def json(self):
        return {"status": "ok", "service": "playerok-assistant-miniapp"}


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

    async def test_rejects_http_error_and_unrelated_success(self):
        responses = [
            mock.Mock(status_code=403),
            mock.Mock(status_code=200, **{"json.return_value": {"status": "ok"}}),
            mock.Mock(status_code=200, **{"json.side_effect": ValueError("not JSON")}),
            _FakeResponse(200),
        ]
        client = mock.Mock(get=mock.AsyncMock(side_effect=responses))
        self.assertTrue(await wait_for_tunnel_ready(
            "https://quiet-forest.trycloudflare.com", timeout=1, interval=0.01, client=client
        ))
        self.assertEqual(client.get.await_count, 4)
        self.assertEqual(client.get.await_args.args[0], "https://quiet-forest.trycloudflare.com/healthz")

    async def test_deadline_limits_a_stalled_probe(self):
        async def blocked(*args, **kwargs):
            await asyncio.Event().wait()
        client = mock.Mock(get=blocked)
        self.assertFalse(await asyncio.wait_for(wait_for_tunnel_ready(
            "https://quiet-forest.trycloudflare.com", timeout=0.05, interval=5, client=client
        ), timeout=0.5))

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

    async def test_cancel_start_reaps_child(self):
        self.process.stdout = asyncio.StreamReader()
        tunnel = CloudflareQuickTunnel()
        task = asyncio.create_task(tunnel.start("http://127.0.0.1:8090"))
        while tunnel.process is None:
            await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.process.returncode, 0)
        self.assertIsNone(tunnel.process)
        self.assertEqual(tunnel.url, "")

    async def test_stop_escalates_to_kill_and_retains_handle_on_second_timeout(self):
        tunnel = CloudflareQuickTunnel()
        child = mock.Mock(returncode=None)
        child.wait = mock.AsyncMock(side_effect=[asyncio.TimeoutError, asyncio.TimeoutError, -9])
        tunnel.process = child

        with self.assertRaises(asyncio.TimeoutError):
            await tunnel.stop()
        self.assertIs(tunnel.process, child)
        child.terminate.assert_called_once()
        child.kill.assert_called_once()
        self.assertEqual(child.wait.await_count, 2)

        # The fallback keeps ownership even when both waits time out.
        await tunnel.stop()
        self.assertIsNone(tunnel.process)
        self.assertEqual(child.wait.await_count, 3)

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


class TestTunnelSupervisor(unittest.IsolatedAsyncioTestCase):
    async def test_does_not_publish_unhealthy_url(self):
        from bot.miniapp.tunnel import supervise_quick_tunnel
        urls = []
        tunnel = mock.Mock(
            start=mock.AsyncMock(side_effect=[
                "https://broken.trycloudflare.com", "https://healthy.trycloudflare.com"
            ]),
            wait_until_ready=mock.AsyncMock(side_effect=[False, True]),
            wait_for_exit=mock.AsyncMock(side_effect=asyncio.Event().wait),
            stop=mock.AsyncMock(),
        )
        ready = asyncio.Event()

        async def announce(url):
            ready.set()

        task = asyncio.create_task(supervise_quick_tunnel(
            tunnel, "http://127.0.0.1:8090", urls.append, announce,
            retry_min=0.01, retry_max=0.02,
        ))
        try:
            await asyncio.wait_for(ready.wait(), 0.5)
            self.assertNotIn("https://broken.trycloudflare.com", urls)
            self.assertEqual(urls[-1], "https://healthy.trycloudflare.com")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_shutdown_during_retry_cleanup_retains_child_for_fallback_stop(self):
        from bot.miniapp.tunnel import supervise_quick_tunnel

        class SlowExit:
            def __init__(self):
                self.returncode = None
                self.terminate_calls = 0
                self.terminating = asyncio.Event()
                self.exited = asyncio.Event()

            def terminate(self):
                self.terminate_calls += 1
                self.terminating.set()
                # First SIGTERM is deliberately slow; simulate exit on the
                # fallback cleanup's second signal without any wall-clock wait.
                if self.terminate_calls == 2:
                    self.returncode = -15
                    self.exited.set()

            async def wait(self):
                await self.exited.wait()
                return self.returncode

        child = SlowExit()
        tunnel = CloudflareQuickTunnel()
        urls = []

        async def start(_origin):
            tunnel.process = child
            tunnel.url = "https://unhealthy.trycloudflare.com"
            return tunnel.url

        async def announce(_url):
            raise AssertionError("Unhealthy URL must not be announced")

        tunnel.start = start
        tunnel.wait_until_ready = mock.AsyncMock(return_value=False)
        supervisor = asyncio.create_task(supervise_quick_tunnel(
            tunnel, "http://127.0.0.1:8090", urls.append, announce,
            retry_min=0.01, retry_max=0.02,
        ))
        try:
            await asyncio.wait_for(child.terminating.wait(), 1.0)
            supervisor.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await supervisor
            # Mirrors main's final fallback cleanup after cancelling supervisor.
            self.assertIs(tunnel.process, child)
            await asyncio.wait_for(tunnel.stop(), 1.0)
            self.assertEqual(child.returncode, -15)
            self.assertEqual(child.terminate_calls, 2)
            self.assertIsNone(tunnel.process)
            self.assertEqual(tunnel.url, "")
            self.assertNotIn("https://unhealthy.trycloudflare.com", urls)
        finally:
            supervisor.cancel()
            await asyncio.gather(supervisor, return_exceptions=True)
            child.exited.set()
            if tunnel.process is not None:
                await tunnel.stop()

    async def test_retries_failed_start_and_restarts_exited_process(self):
        from bot.miniapp.tunnel import supervise_quick_tunnel

        first_exit = asyncio.Event()
        second_exit = asyncio.Event()
        urls = []
        notified = asyncio.Event()

        class Tunnel:
            def __init__(self):
                self.attempts = 0
                self.stops = 0

            async def start(self, origin):
                self.attempts += 1
                if self.attempts == 1:
                    raise RuntimeError("simulated failed start")
                return f"https://attempt-{self.attempts}.trycloudflare.com"

            async def wait_until_ready(self):
                return True

            async def wait_for_exit(self):
                await (first_exit if self.attempts == 2 else second_exit).wait()

            async def stop(self):
                self.stops += 1

        async def announce(url):
            notified.set()

        tunnel = Tunnel()
        task = asyncio.create_task(supervise_quick_tunnel(
            tunnel, "http://127.0.0.1:8090", urls.append, announce,
            retry_min=0.01, retry_max=0.02,
        ))
        try:
            await asyncio.wait_for(notified.wait(), 0.5)
            self.assertEqual(urls[-1], "https://attempt-2.trycloudflare.com")
            notified.clear()
            first_exit.set()
            await asyncio.wait_for(notified.wait(), 0.5)
            self.assertEqual(urls[-1], "https://attempt-3.trycloudflare.com")
            self.assertIn("", urls)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(urls[-1], "")
        self.assertEqual(tunnel.stops, 3)


if __name__ == "__main__":
    unittest.main()
