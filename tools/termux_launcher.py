"""Запуск бота и, при наличии файла токена, именованного туннеля в Termux."""
from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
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


def run_named_tunnel(token_path: Path, port: int, bot_env: dict[str, str]) -> int:
    cloudflared = shutil.which("cloudflared")
    if not cloudflared:
        raise ValueError("Установите cloudflared в Termux: pkg install cloudflared (версия от 2025.4.0).")

    received_signal = None

    def request_stop(signum, _frame):
        nonlocal received_signal
        received_signal = signum

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, request_stop)

    # Отдельная блокировка лаунчера действует и для двух копий проекта в одном Termux.
    with acquire_instance_lock(Path.cwd(), filename="termux-tunnel.lock"):
        children: list[subprocess.Popen] = []
        try:
            print(f"Запускаю именованный Cloudflare Tunnel и Mini App (локальный порт {port}).", flush=True)
            # Управление маршрутом идёт из Cloudflare. Не загружаем локальный config.yml
            # и не передаём переменные логов/учётных данных cloudflared.
            tunnel_env = {key: value for key, value in os.environ.items() if not key.startswith("TUNNEL_")}
            tunnel = subprocess.Popen(
                (cloudflared, "tunnel", "--config", os.devnull, "--no-autoupdate",
                 "run", "--token-file", str(token_path)),
                env=tunnel_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
            children.append(tunnel)
            if received_signal is not None:
                return 128 + received_signal

            # Бот остаётся в группе терминала, чтобы первый запуск мог запросить ввод.
            bot = subprocess.Popen(BOT_COMMAND, env=bot_env)
            children.append(bot)
            while received_signal is None:
                tunnel_status = tunnel.poll()
                if tunnel_status is not None:
                    print(f"cloudflared завершился (код {tunnel_status}). Бот будет остановлен. "
                          "Проверьте версию (от 2025.4.0), токен именованного туннеля и подключение.",
                          file=sys.stderr)
                    return 1
                bot_status = bot.poll()
                if bot_status is not None:
                    return bot_status if bot_status >= 0 else 128 - bot_status
                time.sleep(0.2)
            return 128 + received_signal
        finally:
            stop_children(children)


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
            return run_named_tunnel(private_token_path(token_file), port, bot_env)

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
