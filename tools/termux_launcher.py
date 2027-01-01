"""Запуск бота и, при наличии файла токена, именованного туннеля в Termux."""
from __future__ import annotations

import http.client
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from bootstrap_env import parse_env
from config import _env_bool, _env_int, _env_text, _is_loopback, _normalize_origin
from core.instance_lock import acquire_instance_lock


TOKEN_FILE = "PA_MINI_APP_TUNNEL_TOKEN_FILE"
QUICK_TUNNEL = "PA_MINI_APP_CLOUDFLARE"
BOT_COMMAND = (sys.executable, "main.py")


def private_token_path(value: str) -> Path:
    try:
        path = Path(value).expanduser().resolve(strict=True)
        info = path.stat()
    except (OSError, RuntimeError, ValueError):
        raise ValueError(f"{TOKEN_FILE}: укажите существующий приватный файл токена.") from None
    if path.is_relative_to(Path.cwd()):
        raise ValueError(f"{TOKEN_FILE}: храните файл токена за пределами каталога проекта.")
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) not in {0o400, 0o600} or not info.st_size):
        raise ValueError(f"{TOKEN_FILE}: нужен непустой файл владельца с правами 600 или 400.")
    return path


def stop_children(children: list[subprocess.Popen]) -> None:
    for child in children:
        child.terminate()
    deadline = time.monotonic() + 8
    for child in children:
        try:
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def _health(url: str) -> bool:
    """Check the Mini App response only. Never follow redirects or print response data."""
    parts = urlsplit(url)
    connection = None
    try:
        transport = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        connection = transport(parts.hostname, parts.port, timeout=3)
        connection.request("GET", "/healthz", headers={"Cache-Control": "no-cache"})
        with connection.getresponse() as response:
            if response.status != 200:
                return False
            data = response.read(1025)
            if len(data) > 1024:
                return False
            body = json.loads(data)
            return (isinstance(body, dict) and body.get("status") == "ok"
                    and body.get("service") == "playerok-assistant-miniapp")
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        return False
    finally:
        if connection is not None:
            connection.close()


class _Readiness:
    """One outstanding probe, even across restarts. Discard results from old processes."""

    def __init__(self, local: str, public: str):
        self.local, self.public = local, public
        self.worker = self.target = None
        self.result = self.last = None
        self.next_check = 0.0

    def _probe(self):
        self.result = (_health(self.local), _health(self.public))

    def check(self, tunnel, now: float) -> bool:
        if self.worker is not None:
            if self.worker.is_alive():
                return False
            self.worker = None
            if self.target is tunnel and self.result is not None:
                if self.result != self.last:
                    labels = ["готов" if ok else "недоступен" for ok in self.result]
                    print(f"Mini App /healthz — локально: {labels[0]}, публичный домен: {labels[1]}.",
                          file=sys.stderr, flush=True)
                self.last = self.result
                self.next_check = now + (30 if all(self.last) else 5)
        if self.target is not tunnel:
            self.target, self.last, self.next_check = tunnel, None, now
        if now >= self.next_check:
            self.result = None
            self.worker = threading.Thread(target=self._probe, daemon=True)
            try:
                self.worker.start()
            except RuntimeError:
                self.worker = None
                self.next_check = now + 30
                print("Не удалось запустить проверку Mini App /healthz.", file=sys.stderr, flush=True)
        return self.last == (True, True)


def _diagnostic(stream, previous: str) -> str:
    """Drain a bounded amount per tick. Only fixed messages may reach the terminal."""
    try:
        for _ in range(16):
            chunk = os.read(stream.fileno(), 8192).lower()
            if not chunk:
                break
            if any(word in chunk for word in (b"unauthorized", b"invalid token", b"token is not valid", b"forbidden")):
                previous = "Проверьте токен и права именованного туннеля."
            elif b"no such host" in chunk or b"dns" in chunk:
                previous = "Проверьте DNS и доступ к сети."
            elif b"connection refused" in chunk:
                previous = "Проверьте локальный адрес и порт Mini App в Cloudflare."
            elif b"timeout" in chunk or b"network is unreachable" in chunk:
                previous = "Проверьте подключение к сети."
    except OSError:  # Includes EAGAIN on the non-blocking pipe.
        pass
    return previous


def run_named_tunnel(token_path: Path, port: int, bot_env: dict[str, str], *, host: str, url: str) -> int:
    received_signal = None

    def request_stop(signum, _frame):
        nonlocal received_signal
        received_signal = signum

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, request_stop)

    with acquire_instance_lock(Path.cwd(), filename="termux-tunnel.lock"):
        print(f"Запускаю бота и именованный Cloudflare Tunnel (локальный порт {port}).", flush=True)
        local = f"http://{'[::1]' if host == '::1' else host}:{port}"
        tunnel_env = {key: value for key, value in os.environ.items() if not key.startswith("TUNNEL_")}
        # Keep the bot in the foreground process group for first-run input.
        bot = subprocess.Popen(BOT_COMMAND, env=bot_env)
        tunnel = None
        readiness = _Readiness(local, url)
        retry_at = 0.0
        delay = 2
        try:
            while received_signal is None:
                bot_status = bot.poll()
                if bot_status is not None:
                    return bot_status if bot_status >= 0 else 128 - bot_status

                now = time.monotonic()
                failure = None
                if tunnel is None and now >= retry_at:
                    try:
                        binary = shutil.which("cloudflared")
                        if not binary:
                            raise FileNotFoundError
                        # Revalidate the original private file on every retry.
                        token = private_token_path(str(token_path))
                        tunnel = subprocess.Popen(
                            (binary, "tunnel", "--config", os.devnull, "--no-autoupdate",
                             "run", "--token-file", str(token)),
                            env=tunnel_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True,
                        )
                        os.set_blocking(tunnel.stdout.fileno(), False)
                        started = now
                        hint = "Проверьте версию cloudflared (от 2025.4.0), токен и сеть."
                    except FileNotFoundError:
                        failure = "Не найден cloudflared. Установите pkg install cloudflared."
                    except ValueError:
                        failure = "Проверьте приватный файл токена и права 600 или 400."
                    except OSError as error:
                        failure = f"Не удалось запустить cloudflared (errno={error.errno})."

                if tunnel is not None and not failure:
                    status = tunnel.poll()
                    hint = _diagnostic(tunnel.stdout, hint)
                    if status is not None:
                        failure = f"cloudflared завершился (код {status}). {hint}"
                    elif readiness.check(tunnel, now) and now - started >= 60:
                        delay = 2

                if failure:
                    if tunnel is not None:
                        if tunnel.poll() is None:
                            stop_children([tunnel])
                        tunnel.stdout.close()
                        tunnel = None
                    print(f"{failure} Именованный туннель недоступен. Бот продолжает работу. "
                          f"Повтор через {delay} с.", file=sys.stderr, flush=True)
                    retry_at = time.monotonic() + delay
                    delay = min(delay * 2, 60)
                time.sleep(0.2)
            return 128 + received_signal
        finally:
            stop_children([child for child in (bot, tunnel) if child is not None and child.poll() is None])
            if tunnel is not None:
                tunnel.stdout.close()


def main() -> int:
    try:
        env_path = Path(os.getenv("PA_ENV_FILE", ".env"))
        try:
            file_env = parse_env(env_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            file_env = {}
        except UnicodeDecodeError:
            raise ValueError("Файл .env должен быть в кодировке UTF-8.") from None
        settings = {**file_env, **os.environ}
        bot_env = os.environ.copy()
        token_file = _env_text(settings, TOKEN_FILE)
        url = _env_text(settings, "PA_MINI_APP_URL")

        if token_file:
            # Пустое экспортированное значение не должно скрыть токен, сохранённый в .env.
            if file_env.get("TUNNEL_TOKEN") or os.environ.get("TUNNEL_TOKEN"):
                raise ValueError(f"Удалите TUNNEL_TOKEN из .env и окружения. Используйте {TOKEN_FILE}.")
            try:
                parts = urlsplit(_normalize_origin(url))
                url_port = parts.port
            except ValueError:
                raise ValueError("Проверьте постоянный HTTPS-домен в PA_MINI_APP_URL.") from None
            if (not parts.hostname or parts.username is not None or parts.password is not None
                    or url_port == 0
                    or any(char.isspace() for char in url)
                    or (parts.hostname or "").endswith(".trycloudflare.com")):
                raise ValueError("Для именованного туннеля задайте постоянный HTTPS-домен в PA_MINI_APP_URL.")
            host = _env_text(settings, "PA_MINI_APP_HOST", "127.0.0.1")
            if not _is_loopback(host):
                raise ValueError("Для именованного туннеля укажите loopback в PA_MINI_APP_HOST.")
            port = _env_int(settings, "PA_MINI_APP_PORT", 8090, minimum=1, maximum=65_535)
            bot_env[QUICK_TUNNEL] = "false"
            return run_named_tunnel(private_token_path(token_file), port, bot_env, host=host, url=url)

        if url:
            try:
                _normalize_origin(url)
            except ValueError:
                raise ValueError("Проверьте HTTPS-адрес в PA_MINI_APP_URL.") from None
            bot_env[QUICK_TUNNEL] = "false"
            print("Запускаю Mini App с настроенным HTTPS-адресом.", flush=True)
        elif QUICK_TUNNEL not in settings or _env_bool(settings, QUICK_TUNNEL):
            if not shutil.which("cloudflared"):
                print("Устанавливаю cloudflared из репозитория Termux...", flush=True)
                if subprocess.call(("pkg", "install", "-y", "cloudflared")):
                    raise ValueError("Не удалось установить cloudflared. Выполните: pkg update && pkg install cloudflared")
            bot_env[QUICK_TUNNEL] = "true"
            print("Запускаю Mini App через временный Cloudflare Quick Tunnel.", flush=True)

        os.execve(sys.executable, BOT_COMMAND, bot_env)
    except (ValueError, RuntimeError) as error:
        print(f"Ошибка запуска в Termux: {error}", file=sys.stderr)
    except OSError as error:
        print(f"Ошибка доступа к файлу или запуска процесса (errno={error.errno}).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
