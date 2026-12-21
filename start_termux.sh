#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"

if [ -z "${PREFIX:-}" ] || [ ! -d "$PREFIX" ]; then
  echo "Этот файл запуска предназначен для Termux на Android."
  exit 1
fi

if ! command -v cloudflared >/dev/null 2>&1; then
  echo "Устанавливаю cloudflared из репозитория Termux..."
  pkg install -y cloudflared || {
    echo "Не удалось установить cloudflared. Обновите репозитории командой: pkg update"
    echo "Затем выполните: pkg install cloudflared"
    exit 1
  }
fi

if ! command -v python >/dev/null 2>&1; then
  echo "Python не найден. Установите: pkg install python"
  exit 1
fi

if [ ! -f ".env" ]; then
  echo "Файл .env отсутствует. При первом запуске его создаст bootstrap проекта."
fi

export PA_MINI_APP_CLOUDFLARE=true
export PA_MINI_APP_HOST=127.0.0.1
export PA_MINI_APP_PORT="${PA_MINI_APP_PORT:-8090}"

echo "Запускаю Playerok Assistant + Mini App через временный Cloudflare HTTPS Tunnel..."
echo "После появления сообщения о созданном туннеле отправьте боту /start."
echo "Не закрывайте Termux и не останавливайте этот процесс, пока пользуетесь Mini App."
PYTHON_BIN="$(command -v python)"
if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
  PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"
fi

exec "$PYTHON_BIN" main.py
