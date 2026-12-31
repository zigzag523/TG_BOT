"""Cloudflare Quick Tunnel supervisor for Termux and development deployments."""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
from asyncio.subprocess import Process
from collections.abc import Awaitable, Callable

import httpx

log = logging.getLogger(__name__)
_QUICK_TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)

DEFAULT_READINESS_TIMEOUT = 600.0
DEFAULT_READINESS_INTERVAL = 5.0


def extract_quick_tunnel_url(line: str) -> str | None:
    """Extract only a Cloudflare Quick Tunnel origin from one cloudflared output line."""
    match = _QUICK_TUNNEL_URL.search(str(line))
    return match.group(0).rstrip(".") if match else None


async def wait_for_tunnel_ready(
    url: str,
    *,
    timeout: float = DEFAULT_READINESS_TIMEOUT,
    interval: float = DEFAULT_READINESS_INTERVAL,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Wait until a freshly issued Quick Tunnel hostname actually answers over HTTPS.

    Cloudflare publishes the random hostname before its DNS record becomes resolvable;
    opening the Mini App from Telegram during that window shows ``ERR_NAME_NOT_RESOLVED``.
    The probe retries until the actual Mini App health endpoint responds or time runs out.
    """
    deadline = asyncio.get_running_loop().time() + max(0.05, float(timeout))
    started = asyncio.get_running_loop().time()
    next_log = started + 30.0
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=5.0, follow_redirects=False)
    try:
        while True:
            try:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return False
                response = await asyncio.wait_for(
                    http.get(url.rstrip("/") + "/healthz", headers={"Cache-Control": "no-cache"}),
                    timeout=remaining,
                )
                if response.status_code == 200:
                    body = response.json()
                    if (isinstance(body, dict) and body.get("status") == "ok"
                            and body.get("service") == "playerok-assistant-miniapp"):
                        return True
            except (httpx.HTTPError, ValueError, asyncio.TimeoutError):
                pass
            now = asyncio.get_running_loop().time()
            if now >= deadline:
                return False
            if now >= next_log:
                log.info(
                    "Cloudflare Quick Tunnel: public health check not ready for %s (%.0fs of %.0fs)",
                    url.removeprefix("https://"), now - started, float(timeout),
                )
                next_log = now + 30.0
            await asyncio.sleep(min(max(0.01, float(interval)), deadline - now))
    finally:
        if owns_client:
            await http.aclose()


class CloudflareQuickTunnel:
    """Own a cloudflared child process and expose its generated HTTPS origin."""

    def __init__(
        self,
        *,
        executable: str = "cloudflared",
        startup_timeout: float = 60.0,
        readiness_timeout: float = DEFAULT_READINESS_TIMEOUT,
        readiness_interval: float = DEFAULT_READINESS_INTERVAL,
        ready_probe=None,
    ) -> None:
        self.executable = executable
        self.startup_timeout = max(10.0, float(startup_timeout))
        self.readiness_timeout = max(0.0, float(readiness_timeout))
        self.readiness_interval = max(0.01, float(readiness_interval))
        self._ready_probe = ready_probe
        self.process: Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._url_future: asyncio.Future[str] | None = None
        self.url: str = ""

    async def start(self, local_url: str) -> str:
        if self.process is not None:
            raise RuntimeError("Cloudflare Quick Tunnel is already running")
        if shutil.which(self.executable) is None:
            raise FileNotFoundError(
                "cloudflared не найден. В Termux установите его командой: pkg install cloudflared"
            )
        if not local_url.startswith("http://127.0.0.1:") and not local_url.startswith("http://localhost:"):
            raise ValueError("Cloudflare Quick Tunnel origin must be a local HTTP URL")

        self._url_future = asyncio.get_running_loop().create_future()
        self.process = await asyncio.create_subprocess_exec(
            self.executable, "tunnel", "--url", local_url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._reader_task = asyncio.create_task(self._read_output(), name="cloudflare-quick-tunnel-output")
        try:
            self.url = await asyncio.wait_for(asyncio.shield(self._url_future), timeout=self.startup_timeout)
            log.info("Cloudflare Quick Tunnel established host=%s", self.url.removeprefix("https://"))
            return self.url
        except asyncio.TimeoutError as error:
            await self.stop()
            raise RuntimeError("Cloudflare не выдал HTTPS URL за отведённое время") from error
        except (Exception, asyncio.CancelledError):
            await self.stop()
            raise

    async def wait_until_ready(self, *, timeout: float | None = None) -> bool:
        """Wait until the public hostname is published in DNS and answers over HTTPS.

        Новый Quick Tunnel получает DNS-запись лишь через несколько минут (измерено ~3 мин;
        до этого Cloudflare отвечает NXDOMAIN с TTL 60 с), поэтому вызывать это ожидание
        нужно в фоне, не задерживая запуск Telegram-бота.
        """
        url = self.url
        if not url:
            return False
        total = self.readiness_timeout if timeout is None else max(0.0, float(timeout))
        if total <= 0:
            return True
        log.info(
            "Cloudflare Quick Tunnel: waiting for public hostname to resolve (up to %.0fs): %s",
            total, url.removeprefix("https://"),
        )
        probe = self._ready_probe or wait_for_tunnel_ready
        try:
            ready = await probe(url, timeout=total, interval=self.readiness_interval)
        except Exception as error:  # noqa: BLE001 — проверка доступности не должна ронять туннель
            log.warning("Cloudflare Quick Tunnel readiness probe failed: %s", type(error).__name__)
            return False
        if ready:
            log.info("Cloudflare Quick Tunnel is reachable: %s", url.removeprefix("https://"))
        else:
            log.warning(
                "Cloudflare Quick Tunnel public health check timed out: %s",
                url.removeprefix("https://"),
            )
        return bool(ready)

    async def _read_output(self) -> None:
        process = self.process
        future = self._url_future
        if process is None or process.stdout is None or future is None:
            return
        try:
            while True:
                raw_line = await process.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                url = extract_quick_tunnel_url(line)
                if url and not future.done():
                    future.set_result(url)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            if not future.done():
                future.set_exception(RuntimeError(f"Ошибка чтения cloudflared: {type(error).__name__}"))
        finally:
            if not future.done():
                code = await process.wait()
                future.set_exception(RuntimeError(f"cloudflared завершился до создания туннеля (код {code})"))

    async def wait_for_exit(self) -> int:
        process = self.process
        if process is None:
            raise RuntimeError("Cloudflare Quick Tunnel is not running")
        return await process.wait()

    async def stop(self) -> None:
        # Keep ownership until the child is reaped and the output task is done.
        # The supervisor can be cancelled while already stopping a failed
        # attempt; main's fallback stop must still be able to finish cleanup.
        process = self.process
        reader = self._reader_task
        future = self._url_future
        self.url = ""
        if process is not None and process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                # Even a stuck child must not hold shutdown forever. If
                # reaping fails, keep its handle for the caller's fallback.
                await asyncio.wait_for(process.wait(), timeout=5.0)
        if future is not None and not future.done():
            future.cancel()
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if future is not None and not future.cancelled() and future.done():
            future.exception()
        if self.process is process:
            self.process = None
        if self._reader_task is reader:
            self._reader_task = None
        if self._url_future is future:
            self._url_future = None


async def supervise_quick_tunnel(
    tunnel: CloudflareQuickTunnel,
    local_url: str,
    publish_url: Callable[[str], None],
    announce_ready: Callable[[str], Awaitable[None]],
    *,
    retry_min: float = 2.0,
    retry_max: float = 30.0,
) -> None:
    """Retry tunnel startup independently of Telegram; publish only a verified URL."""
    delay = retry_min
    while True:
        ready_task = exit_task = notification_task = None
        stage = "requesting public URL"
        try:
            url = await tunnel.start(local_url)
            stage = "waiting for public health check"
            ready_task = asyncio.create_task(tunnel.wait_until_ready())
            exit_task = asyncio.create_task(tunnel.wait_for_exit())
            done, _ = await asyncio.wait({ready_task, exit_task}, return_when=asyncio.FIRST_COMPLETED)
            if exit_task in done:
                raise RuntimeError("cloudflared exited before readiness")
            if not ready_task.result():
                raise RuntimeError("public Mini App health check timed out")

            stage = "monitoring child process"
            publish_url(url)
            delay = retry_min
            notification_task = asyncio.create_task(announce_ready(url))
            # Do not let a slow Telegram notification delay recovery.
            await exit_task
            raise RuntimeError("cloudflared exited")
        except Exception as error:
            log.warning("Cloudflare Quick Tunnel failed while %s (%s); retry in %.1fs",
                        stage, type(error).__name__, delay)
        finally:
            publish_url("")
            tasks = [task for task in (ready_task, exit_task, notification_task) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await tunnel.stop()
        await asyncio.sleep(delay)
        delay = min(retry_max, delay * 2)
