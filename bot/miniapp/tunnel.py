"""Cloudflare Quick Tunnel supervisor for Termux and development deployments."""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
from asyncio.subprocess import Process

log = logging.getLogger(__name__)
_QUICK_TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)


def extract_quick_tunnel_url(line: str) -> str | None:
    """Extract only a Cloudflare Quick Tunnel origin from one cloudflared output line."""
    match = _QUICK_TUNNEL_URL.search(str(line))
    return match.group(0).rstrip(".") if match else None


class CloudflareQuickTunnel:
    """Own a cloudflared child process and expose its generated HTTPS origin."""

    def __init__(self, *, executable: str = "cloudflared", startup_timeout: float = 60.0) -> None:
        self.executable = executable
        self.startup_timeout = max(10.0, float(startup_timeout))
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
        except Exception:
            await self.stop()
            raise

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

    async def stop(self) -> None:
        process, self.process = self.process, None
        reader, self._reader_task = self._reader_task, None
        if process is not None and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        future, self._url_future = self._url_future, None
        if future is not None and not future.done():
            future.cancel()
        self.url = ""
