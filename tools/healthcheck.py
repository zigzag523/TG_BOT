"""Проверка для мониторинга/обновления: миграции применены, целостность БД в порядке. Код выхода 0 = здорово."""
from __future__ import annotations

import sys
from pathlib import Path

from bootstrap_env import load_env_file
from config import Config
from database.engine import MIGRATIONS_DIR, Database
from core.restore_quarantine import assert_unquarantined, RestoreQuarantined


def main() -> int:
    load_env_file(Path(".env"))
    config = Config.from_env()
    db = Database(config.db_path)
    if not Path(db.path).exists():
        print("FAIL: база не найдена")
        return 1
    try:
        assert_unquarantined(db.path)
    except RestoreQuarantined as error:
        print(f"FAIL: {error}")
        return 1
    with db.tx(write=False) as conn:
        done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
    missing = sorted(p.stem for p in MIGRATIONS_DIR.glob("*.sql") if p.stem not in done)
    problems = db.integrity_problems()
    if missing or problems:
        print("FAIL:", {"missing_migrations": missing, "integrity": problems[:5]})
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
