"""Первый запуск: создаёт/дополняет .env (запрашивает токен бота и Telegram ID, генерирует ключи).

- ensure_env не перезаписывает существующие значения; save_env_value применяется отдельно для
  подтверждённой ротации TG_BOT_TOKEN. Ключи LICENSE_PEPPER и PA_SECRET_ENCRYPTION_KEY не меняются,
  поскольку их потеря обесценит выданные коды и сделает сохранённые доступы клиентов нечитаемыми.
- Файл пишется атомарно с правами 0600; секреты не выводятся на экран и не возвращаются из функций.
"""
from __future__ import annotations

import getpass
import os
import secrets
import tempfile
from pathlib import Path
from typing import Callable, Mapping, MutableMapping

from cryptography.fernet import Fernet

MAX_ATTEMPTS = 3
GENERATED = ("LICENSE_PEPPER", "PA_SECRET_ENCRYPTION_KEY")


def parse_env(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("\"'")
    return values


def load_env_file(path: Path, environ: MutableMapping[str, str] = os.environ) -> None:
    """Подставляет значения из .env, не затирая уже заданные переменные окружения."""
    if path.exists():
        for key, value in parse_env(path.read_text(encoding="utf-8")).items():
            environ.setdefault(key, value)


def _ask(prompt_fn: Callable[[str], str], prompt: str, valid: Callable[[str], bool], error: str) -> str:
    for _ in range(MAX_ATTEMPTS):
        value = prompt_fn(prompt).strip()
        if valid(value):
            return value
        print(error)
    raise ValueError("Не удалось получить корректное значение. Заполните .env вручную (см. .env.example).")



def save_env_value(path: Path, key: str, value: str) -> None:
    """Атомарно обновляет одну переменную .env, сохраняя остальные строки и комментарии."""
    if not key or not key.replace("_", "").isalnum() or not value or "\n" in value or "\r" in value:
        raise ValueError("Некорректное имя или значение переменной окружения.")

    existing_text = path.read_text(encoding="utf-8") if path.exists() else ""
    kept: list[str] = []
    inserted = False
    for line in existing_text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            current_key = line.split("=", 1)[0].strip()
            if current_key == key:
                if not inserted:
                    kept.append(f"{key}={value}")
                    inserted = True
                continue
        kept.append(line)
    if not inserted:
        kept.append(f"{key}={value}")

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".env-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write("\n".join(kept).rstrip("\n") + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise

def ensure_env(path: Path, environ: Mapping[str, str] = os.environ, interactive: bool = True,
               ask: Callable[[str], str] = input,
               ask_secret: Callable[[str], str] = getpass.getpass) -> list[str]:
    """Возвращает ИМЕНА добавленных переменных (значений — никогда)."""
    existing_text = path.read_text(encoding="utf-8") if path.exists() else ""
    present = parse_env(existing_text)

    def have(key: str) -> bool:
        return bool((environ.get(key) or present.get(key) or "").strip())

    new: dict[str, str] = {}
    if interactive and not have("TG_BOT_TOKEN"):
        new["TG_BOT_TOKEN"] = _ask(ask_secret, "Токен Telegram-бота (ввод скрыт): ",
                                   lambda v: len(v) >= 20 and ":" in v, "Токен выглядит неверно (формат 123456:ABC...).")
    if interactive and not have("OWNER_TELEGRAM_ID"):
        new["OWNER_TELEGRAM_ID"] = _ask(ask, "Ваш Telegram ID (число): ",
                                        lambda v: v.isdigit() and int(v) > 0, "Нужен положительный числовой ID.")
    if not have("LICENSE_PEPPER"):
        new["LICENSE_PEPPER"] = secrets.token_urlsafe(32)
    if not have("PA_SECRET_ENCRYPTION_KEY"):
        new["PA_SECRET_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")
    if not new:
        return []

    kept = [ln for ln in existing_text.splitlines() if ln.split("=", 1)[0].strip() not in new]
    text = "\n".join(kept + [f"{k}={v}" for k, v in new.items()]) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".env-", dir=path.parent)       # mkstemp создаёт файл с правами 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return list(new)
