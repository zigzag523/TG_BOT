#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"

if [ -z "${PREFIX:-}" ] || [ ! -d "$PREFIX" ]; then
  echo "Этот файл запуска предназначен для Termux на Android."
  exit 1
fi

if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
  PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"
elif ! PYTHON_BIN="$(command -v python)"; then
  echo "Python не найден. Установите: pkg install python"
  exit 1
fi

exec "$PYTHON_BIN" -m tools.termux_launcher
