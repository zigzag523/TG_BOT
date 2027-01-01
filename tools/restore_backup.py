"""Восстановление SQLite-базы из резервной копии (безопасная обёртка над core.backup).

Запуск::

    python -m tools.restore_backup --list
    python -m tools.restore_backup --backup backups/db/assistant-20261220T090000Z.db
    python -m tools.restore_backup --backup <file> --db-path /path/to/assistant.db

Перед заменой: копия проверяется (`integrity_check`, наличие `schema_migrations`),
бот должен быть остановлен (проверяется instance lock), текущая база сохраняется как
`<db>.pre-restore-<stamp>`. Содержимое базы не выводится в терминал.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from bootstrap_env import load_env_file
from config import Config
from core.backup import PREFIX, restore_backup, rollback_restore
from core.restore_quarantine import assert_unquarantined, RestoreQuarantined


def _list_backups(directory: Path) -> int:
    if not directory.is_dir():
        print(f"Каталог резервных копий не найден: {directory}")
        return 1
    files = sorted(directory.glob(f"{PREFIX}*.db"))
    if not files:
        print(f"В {directory} нет резервных копий.")
        return 1
    for path in files:
        print(f"{path.name}  ({path.stat().st_size} байт)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Восстановление базы TG_BOT из резервной копии")
    parser.add_argument("--backup", help="файл резервной копии")
    parser.add_argument("--db-path", help="целевая база (по умолчанию PA_DB_PATH из .env)")
    parser.add_argument("--env-file", default=None, help="файл .env (по умолчанию PA_ENV_FILE или .env)")
    parser.add_argument("--force", action="store_true",
                        help="не проверять блокировку запущенного экземпляра (опасно)")
    parser.add_argument("--rollback-restore", action="store_true", help="отменить восстановление, вернуть точную предыдущую БД")
    parser.add_argument("--status", action="store_true", help="проверить карантин базы без изменения данных")
    parser.add_argument("--list", action="store_true", help="показать доступные копии")
    args = parser.parse_args(argv)

    import os

    env_path = Path(args.env_file or os.getenv("PA_ENV_FILE", ".env"))
    if env_path.is_file():
        load_env_file(env_path)
    try:
        config = Config.from_env()
    except (KeyError, ValueError) as error:
        print(f"Ошибка конфигурации: {error}", file=sys.stderr)
        return 2

    db_path = Path(args.db_path) if args.db_path else Path(config.db_path)
    backup_dir = Path(config.backup_dir)

    if args.rollback_restore:
        if args.force or args.backup or args.list or args.status:
            parser.error("--rollback-restore нельзя сочетать с другими операциями")
        try:
            result = rollback_restore(db_path, lock_root=Path(__file__).resolve().parents[1])
        except (RuntimeError, OSError, FileNotFoundError) as error:
            print(f"Отмена восстановления не выполнена: {error}", file=sys.stderr)
            return 1
        print("Восстановление отменено: возвращена точная предыдущая база. Проверьте healthcheck.")
        return 0
    if args.status:
        try:
            assert_unquarantined(db_path)
        except RestoreQuarantined as error:
            print(str(error), file=sys.stderr)
            return 1
        print("Карантин восстановления не установлен.")
        return 0
    if args.list:
        return _list_backups(backup_dir)
    if not args.backup:
        parser.error("нужен --backup <файл> или --list")

    try:
        result = restore_backup(db_path, Path(args.backup), lock_root=Path(__file__).resolve().parents[1], force=args.force)
    except (RuntimeError, OSError, FileNotFoundError) as error:
        print(f"Восстановление не выполнено: {error}", file=sys.stderr)
        return 1
    print("База восстановлена.")
    print(f"• база: {result['restored']}")
    print(f"• источник: {result['source']}")
    if result["safety_copy"]:
        print(f"• предыдущая база сохранена: {result['safety_copy']}")
    print("Восстановленная база в карантине. Не запускайте операции до сверки выдач, оплат и закупок.")
    print("Статус: python -m tools.restore_backup --status; docs/BACKUP_RESTORE.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
