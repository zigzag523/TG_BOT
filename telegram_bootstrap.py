"""Validate Telegram bot credentials before initializing the application."""
from __future__ import annotations

import getpass
import os
from pathlib import Path
from typing import Callable, MutableMapping, Protocol, Type

from bootstrap_env import save_env_value


class _SessionLike(Protocol):
    async def close(self) -> None: ...


class _BotLike(Protocol):
    session: _SessionLike

    async def get_me(self) -> object: ...


async def create_validated_bot(
    token: str,
    *,
    env_path: Path,
    interactive: bool,
    bot_factory: Callable[[str], _BotLike],
    invalid_token_errors: tuple[Type[BaseException], ...],
    prompt_secret: Callable[[str], str] = getpass.getpass,
    environ: MutableMapping[str, str] = os.environ,
    max_attempts: int = 3,
) -> _BotLike:
    """Проверяет токен через getMe; при 401 интерактивно запрашивает замену.

    Секрет никогда не печатается и не попадает в исключение, создаваемое здесь.
    Валидный новый токен атомарно сохраняется в .env и текущем окружении.
    """
    async def validate(candidate: str) -> _BotLike | None:
        bot: _BotLike | None = None
        try:
            bot = bot_factory(candidate)
            await bot.get_me()
            return bot
        except invalid_token_errors:
            if bot is not None:
                await bot.session.close()
            return None
        except BaseException:
            if bot is not None:
                await bot.session.close()
            raise

    valid = await validate(token)
    if valid is not None:
        return valid

    if not interactive:
        raise RuntimeError(
            "Telegram отклонил TG_BOT_TOKEN (Unauthorized). Обновите токен в .env "
            "или в переменных окружения службы и перезапустите бота."
        )

    print("Telegram отклонил сохранённый токен. Введите актуальный токен из @BotFather.")
    for attempt in range(1, max_attempts + 1):
        candidate = prompt_secret("Новый токен Telegram-бота (ввод скрыт): ").strip()
        if len(candidate) < 20 or ":" not in candidate or any(ch.isspace() for ch in candidate):
            print("Токен выглядит неверно. Ожидается формат 123456:ABC... Попробуйте ещё раз.")
            continue
        valid = await validate(candidate)
        if valid is None:
            print(f"Telegram снова отклонил токен. Осталось попыток: {max_attempts - attempt}.")
            continue
        save_env_value(env_path, "TG_BOT_TOKEN", candidate)
        environ["TG_BOT_TOKEN"] = candidate
        print("Токен проверен и сохранён в .env.")
        return valid

    raise RuntimeError(
        "Не удалось подтвердить токен Telegram после нескольких попыток. "
        "Проверьте токен в @BotFather и запустите бота снова."
    )
