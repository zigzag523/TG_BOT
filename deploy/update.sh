#!/usr/bin/env bash
# Обновление: бэкап -> стоп -> новая версия -> миграции -> старт -> проверка -> откат при сбое.
# Использование: ./update.sh /путь/к/новой_версии.zip
set -euo pipefail
ROOT=/opt/playerok-assistant; SVC=playerok-assistant; ZIP="${1:?укажите zip с новой версией}"
STAMP=$(date -u +%Y%m%dT%H%M%SZ); NEW="$ROOT/releases/$STAMP"; PREV=$(readlink -f "$ROOT/current" || true)
mkdir -p "$ROOT/releases" "$ROOT/backups"

# 1. бэкап базы и секретов (секреты хранить копией и отдельно от базы)
if [ -f "$ROOT/shared/assistant.db" ]; then
  python3 - <<PY
import sqlite3; s=sqlite3.connect("$ROOT/shared/assistant.db"); d=sqlite3.connect("$ROOT/backups/pre-$STAMP.db"); s.backup(d); d.close()
PY
fi
tar -czf "$ROOT/backups/secrets-$STAMP.tgz" -C "$ROOT/shared" secret_store .env 2>/dev/null || true
chmod 600 "$ROOT"/backups/*"$STAMP"* || true

rollback() {
  echo "ОШИБКА: откат" >&2
  systemctl stop "$SVC" || true
  [ -f "$ROOT/backups/pre-$STAMP.db" ] && cp "$ROOT/backups/pre-$STAMP.db" "$ROOT/shared/assistant.db"
  [ -n "$PREV" ] && ln -sfn "$PREV" "$ROOT/current"
  systemctl start "$SVC" || true
  exit 1
}
trap rollback ERR

systemctl stop "$SVC"                                   # 2. стоп
mkdir -p "$NEW" && unzip -q "$ZIP" -d "$NEW"            # 3. новая версия
"$ROOT/venv/bin/pip" install -q -r "$NEW/requirements.txt"
ln -sfn "$ROOT/shared/.env" "$NEW/.env"
ln -sfn "$ROOT/shared/secret_store" "$NEW/secret_store"
ln -sfn "$NEW" "$ROOT/current"
(cd "$NEW" && PA_DB_PATH="$ROOT/shared/assistant.db" "$ROOT/venv/bin/python" -c \
  "from config import Config; from bootstrap_env import load_env_file; from pathlib import Path; from database.engine import Database; \
load_env_file(Path('.env')); print(Database(Config.from_env().db_path).migrate())")   # 4. миграции
systemctl start "$SVC"                                  # 5. старт
sleep 8
systemctl is-active --quiet "$SVC"                      # 6. проверка
(cd "$NEW" && "$ROOT/venv/bin/python" -m tools.healthcheck)
trap - ERR; echo "Готово: $STAMP"
