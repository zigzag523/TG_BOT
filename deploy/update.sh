#!/usr/bin/env bash
# bash deploy/update.sh /путь/к/новой_версии.zip
# Штатная схема systemd: current и venv под ROOT, все изменяемые данные в shared.
set -euo pipefail
ROOT=/opt/playerok-assistant
SVC=playerok-assistant
ZIP="${1:?укажите zip с новой версией}"
SHARED="$ROOT/shared"
mkdir -p "$ROOT/releases" "$ROOT/backups"
exec 9>"$ROOT/.update.lock"
flock -n 9 || { echo "Обновление уже выполняется" >&2; exit 1; }

PREV=
if [[ -L "$ROOT/current" ]]; then
  PREV=$(readlink "$ROOT/current")
  test -d "$ROOT/current"
  test -x "$ROOT/venv/bin/python"
  # Не подменять локальную базу или хранилище прежнего релиза пустыми данными.
  for name in assistant.db secret_store; do
    if [[ -e "$ROOT/current/$name" && ! "$ROOT/current/$name" -ef "$SHARED/$name" ]]; then
      echo "Перенесите $name в shared до обновления" >&2
      exit 1
    fi
  done
elif [[ -e "$ROOT/current" ]]; then
  echo "current должен быть символической ссылкой" >&2
  exit 1
fi
test -f "$SHARED/.env"
for path in "$SHARED" "$SHARED"/{.env,secret_store,assistant.db}; do
  [[ ! -L "$path" ]] || { echo "Внешние данные требуют отдельного резервирования" >&2; exit 1; }
done

# Сначала подготовим релиз. Скрипты venv навсегда сохраняют исходный путь в shebang.
NEW=$(mktemp -d "$ROOT/releases/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
STAMP=${NEW##*/}
SAVE="$ROOT/backups/$STAMP"
ENV_DIR="$ROOT/venv-$STAMP"
mkdir -m 700 "$SAVE"
unzip -q "$ZIP" -d "$NEW"
test -f "$NEW/main.py"
test -f "$NEW/requirements.txt"
chmod 755 "$NEW"
ln -sT "$SHARED/.env" "$NEW/.env"
ln -sT "$SHARED/secret_store" "$NEW/secret_store"
ln -sT "$SHARED/assistant.db" "$NEW/assistant.db"
PYTHON=python3
if [[ -x "$ROOT/venv/bin/python" ]]; then PYTHON="$ROOT/venv/bin/python"; fi
"$PYTHON" -m venv "$ENV_DIR"
"$ENV_DIR/bin/python" -m pip install -q -r "$NEW/requirements.txt"

# Как в unit-файле, БД и её служебные файлы должен создавать пользователь pa.
RUN=()
if (( EUID == 0 )); then RUN=(runuser -u pa --); fi
cd "$NEW"
"${RUN[@]}" "$ENV_DIR/bin/python" - "$SHARED" <<'PY'
import sys
from pathlib import Path
from bootstrap_env import parse_env
shared = Path(sys.argv[1])
settings = parse_env(Path(".env").read_text(encoding="utf-8"))
for key, name in (("PA_DB_PATH", "assistant.db"), ("PA_SECRET_STORE_PATH", "secret_store")):
    if Path(settings.get(key, name)).resolve() != shared / name:
        raise SystemExit(f"{key}: путь вне штатной схемы shared, обновление отменено")
PY

dirty=0
starting=0
rollback() {
  trap - EXIT
  trap '' INT TERM HUP
  echo "Ошибка обновления. Откат из $SAVE" >&2
  # При ошибке остановки нельзя заменять данные работающего процесса.
  if (( starting )); then systemctl stop "$SVC"; fi
  if (( dirty )); then
    mv -T "$SHARED" "$SAVE/failed-shared"
    mv -T "$SAVE/shared" "$SHARED"
  fi
  if [[ -L "$ROOT/venv" && $(readlink "$ROOT/venv") == "$ENV_DIR" ]]; then
    unlink "$ROOT/venv"
  fi
  if [[ -e "$SAVE/venv" || -L "$SAVE/venv" ]]; then
    mv -T "$SAVE/venv" "$ROOT/venv"
  fi
  if [[ -n "$PREV" ]]; then
    ln -sfnT "$PREV" "$ROOT/current"
    systemctl start "$SVC"
    systemctl is-active --quiet "$SVC"
  elif [[ -L "$ROOT/current" ]]; then
    unlink "$ROOT/current"
  fi
  exit 1
}

trap 'exit 1' INT TERM HUP
trap rollback EXIT
if ! systemctl stop "$SVC"; then
  trap - EXIT
  exit 1
fi
# Копируем после остановки, вместе с WAL, правами, .env и хранилищем секретов.
cp -a "$SHARED" "$SAVE/shared"
if [[ -e "$ROOT/venv" || -L "$ROOT/venv" ]]; then
  mv -T "$ROOT/venv" "$SAVE/venv"
fi
ln -sT "$ENV_DIR" "$ROOT/venv"
ln -sfnT "$NEW" "$ROOT/current"
dirty=1
run_release() {
  "${RUN[@]}" env PA_DB_PATH="$SHARED/assistant.db" PA_SECRET_STORE_PATH="$SHARED/secret_store" \
    "$ROOT/venv/bin/python" "$@"
}
run_release -c 'from config import Config
from bootstrap_env import load_env_file
from pathlib import Path
from database.engine import Database
load_env_file(Path(".env"))
print(Database(Config.from_env().db_path).migrate())'
starting=1
systemctl start "$SVC"
sleep 8
systemctl is-active --quiet "$SVC"
run_release -m tools.healthcheck
trap - EXIT INT TERM HUP
echo "Готово: $STAMP"
