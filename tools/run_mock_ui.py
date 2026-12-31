"""Launch or resume an isolated Telegram Mini App test with a separate test bot."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def prepare_env(root: Path, source: dict[str, str], port: int, *,
                reuse: Path | None = None, resume: bool = False, home: Path | None = None) -> dict[str, str]:
    from playerok.mock_session import RESUME, verify_session
    from playerok.mock_ui import MARKER, reusable_test_settings, validate_test_root

    if resume:
        if reuse is not None:
            raise ValueError("Conflicting test modes.")
        verify_session(validate_test_root(root, home=home))
    settings = reusable_test_settings(reuse, home=home) if reuse is not None else None
    if not resume:
        marker = root / ".tg-mock-ui"
        with os.fdopen(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                       "w", encoding="ascii") as stream:
            stream.write(MARKER + "\n")
    env = {key: value for key, value in source.items()
           if not key.startswith(("PA_", "PLAYEROK_", "PLK_"))
           and key not in {"TG_BOT_TOKEN", "OWNER_TELEGRAM_ID", "LICENSE_PEPPER"}}
    env.update(PA_ISOLATED_MOCK_UI="1", PA_ISOLATED_MOCK_UI_ROOT=str(root), PA_MOCK_MODE="1",
               PA_ENV_FILE=str(root / "smoke.env"), PA_DB_PATH=str(root / "smoke.sqlite3"),
               PA_SECRET_STORE_PATH=str(root / "secrets"), PA_BACKUP_DIR=str(root / "backups"),
               PA_MINI_APP_HOST="127.0.0.1", PA_MINI_APP_PORT=str(port),
               PA_MINI_APP_CLOUDFLARE="1", PA_MINI_APP_NOTIFICATION_LINKS="1")
    if settings is not None:
        seed = root / "smoke.env"
        with os.fdopen(os.open(seed, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                       "w", encoding="ascii") as stream:
            stream.writelines(f"{key}={value}\n" for key, value in settings.items())
        env["PA_ISOLATED_MOCK_UI_REUSE_SETTINGS"] = "1"
    if resume:
        env[RESUME] = "1"
    return env


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--port", type=int, default=8091)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--resume-test-session", type=Path, help="resume a verified, cleanly stopped local TEST session")
    mode.add_argument("--reuse-test-settings", type=Path,
                      help="reuse a previous isolated test bot token and owner; creates a fresh test DB")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("port must be 1024–65535")
    from playerok.mock_ui import ROOT_PREFIX
    root = args.resume_test_session or Path(tempfile.mkdtemp(prefix=ROOT_PREFIX, dir=Path.home())).resolve()
    try:
        env = prepare_env(root, dict(os.environ), args.port, reuse=args.reuse_test_settings,
                          resume=args.resume_test_session is not None)
    except (OSError, ValueError):
        parser.error("Не удалось безопасно прочитать настройки или состояние тестового бота.")
    print("Только отдельный тестовый Telegram-бот. Не используйте боевой токен или ключ Playerok.")
    if args.reuse_test_settings:
        print("Переиспользованы настройки тестового Telegram-бота; база и секреты созданы заново.")
    print("Папка тестового сеанса:", root)
    project = Path(__file__).resolve().parents[1]
    return subprocess.call([sys.executable, str(project / "main.py")], cwd=project, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
