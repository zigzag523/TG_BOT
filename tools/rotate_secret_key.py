"""Ротация ключа шифрования SecretStore (без вывода секретов и ключей).

Запуск::

    # 1. Сухая проверка: все секреты читаются текущим набором ключей.
    python -m tools.rotate_secret_key --dry-run

    # 2. Ротация: новый ключ первым, старый вторым (порядок важен).
    PA_SECRET_ENCRYPTION_KEY_NEW=<новый Fernet-ключ> python -m tools.rotate_secret_key --apply

    # 3. После успешной проверки входа в Playerok уберите старый ключ из .env.

Новый ключ передаётся только через переменную окружения или файл `--new-key-file`
(права 0600), чтобы не попасть в историю shell и в логи. Скрипт печатает только счётчики.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from bootstrap_env import load_env_file
from config import Config
from core.secret_store import EncryptedFileSecretStore, SecretCorrupted, SecretStoreError

MIN_KEY_LENGTH = 40


def _read_new_key(args) -> str:
    if args.new_key_file:
        path = Path(args.new_key_file)
        if not path.is_file():
            raise ValueError(f"Файл с новым ключом не найден: {path}")
        if path.stat().st_mode & 0o077:
            raise ValueError("Файл с новым ключом должен иметь права 0600 (chmod 600).")
        key = path.read_text(encoding="utf-8").strip()
    else:
        key = (os.getenv("PA_SECRET_ENCRYPTION_KEY_NEW") or "").strip()
    if not key:
        raise ValueError("Задайте PA_SECRET_ENCRYPTION_KEY_NEW или --new-key-file.")
    if len(key) < MIN_KEY_LENGTH:
        raise ValueError("Новый ключ не похож на ключ Fernet (слишком короткий).")
    return key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ротация ключа шифрования SecretStore")
    parser.add_argument("--env-file", default=None, help="файл .env (по умолчанию PA_ENV_FILE или .env)")
    parser.add_argument("--store", default=None, help="каталог секретов (по умолчанию PA_SECRET_STORE_PATH)")
    parser.add_argument("--dry-run", action="store_true", help="только проверить читаемость секретов")
    parser.add_argument("--apply", action="store_true", help="выполнить перешифрование новым ключом")
    parser.add_argument("--new-key-file", default=None, help="файл 0600 с новым ключом Fernet")
    args = parser.parse_args(argv)

    env_path = Path(args.env_file or os.getenv("PA_ENV_FILE", ".env"))
    if env_path.is_file():
        load_env_file(env_path)
    try:
        config = Config.from_env()
    except (KeyError, ValueError) as error:
        print(f"Ошибка конфигурации: {error}", file=sys.stderr)
        return 2

    store_dir = Path(args.store or config.secret_store_path)
    current_keys = config.secret_encryption_key
    if not current_keys:
        print("Не задан PA_SECRET_ENCRYPTION_KEY — ротация невозможна.", file=sys.stderr)
        return 2
    if not store_dir.is_dir():
        print(f"Каталог секретов не найден: {store_dir}", file=sys.stderr)
        return 1
    files = len([p for p in store_dir.glob("*.secret")])
    print(f"Секретов в хранилище: {files}")

    try:
        if args.dry_run or not args.apply:
            verified = EncryptedFileSecretStore(store_dir, current_keys).reencrypt_all(dry_run=True)
            print(f"Проверено (без изменений): {verified}. Все секреты читаются текущим ключом.")
            if not args.apply:
                print("Для ротации: --apply с PA_SECRET_ENCRYPTION_KEY_NEW.")
            return 0

        try:
            new_key = _read_new_key(args)
        except ValueError as error:
            print(f"{error}", file=sys.stderr)
            return 2
        if new_key in current_keys:
            print("Новый ключ уже присутствует в PA_SECRET_ENCRYPTION_KEY — ротация не нужна.",
                  file=sys.stderr)
            return 1
        rotated = EncryptedFileSecretStore(store_dir, f"{new_key},{current_keys}").reencrypt_all()
        print(f"Перешифровано секретов: {rotated}")
        # Проверяем результат только новым ключом: старый больше не должен читать хранилище.
        EncryptedFileSecretStore(store_dir, new_key).reencrypt_all(dry_run=True)
        print("Проверка новым ключом: успешно.")
        print("Дальше: поставьте новый ключ первым в PA_SECRET_ENCRYPTION_KEY, перезапустите бота,")
        print("проверьте вход в Playerok, затем уберите старый ключ из .env.")
        return 0
    except SecretCorrupted as error:
        print(f"Ротация не выполнена: {error}", file=sys.stderr)
        return 1
    except SecretStoreError as error:
        print(f"Ошибка хранилища секретов: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
