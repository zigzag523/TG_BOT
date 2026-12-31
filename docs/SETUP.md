# Установка и конфигурация

## Требования

- Python 3.11+ (проверяется в CI на 3.11 и 3.12).
- SQLite (входит в Python).
- Токен Telegram-бота (`@BotFather`) и Telegram ID владельца.
- API-ключ нужного аккаунта Playerok. В профиле откройте «API-ключи» → «Выпустить ключ».

## Установка

```bash
git clone https://github.com/zigzag523/TG_BOT.git
cd TG_BOT
python3.11 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python main.py
```

Первый запуск:

1. `bootstrap_env.ensure_env()` создаёт `.env` (права `0600`) и запрашивает `TG_BOT_TOKEN`
   и `OWNER_TELEGRAM_ID`, генерирует `LICENSE_PEPPER` и `PA_SECRET_ENCRYPTION_KEY`.
2. Применяются миграции SQLite (`database/migrations`).
3. Бот запускается, владелец регистрируется в БД, поднимается планировщик.
4. Если задан `PA_MINI_APP_URL` (или `PA_MINI_APP_CLOUDFLARE=true`), поднимается HTTP-сервер Mini App.

Остановить бота: `Ctrl+C`. Второй процесс на том же каталоге не запустится
(`instance.lock`), чтобы два процесса не писали в одну базу.

## Переменные окружения

Обязательные:

| Переменная | Описание |
|---|---|
| `TG_BOT_TOKEN` | токен бота |
| `OWNER_TELEGRAM_ID` | Telegram ID владельца (все функции) |
| `LICENSE_PEPPER` | секрет для хэширования кодов лицензий; менять нельзя |
| `PA_SECRET_ENCRYPTION_KEY` | ключ(и) Fernet для SecretStore, см. `docs/SECRETS.md` |

Пути и данные:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `PA_DB_PATH` | `assistant.db` | путь к SQLite |
| `PA_SECRET_STORE_PATH` | `secret_store` | каталог зашифрованных секретов |
| `PA_BACKUP_DIR` | `backups/db` | каталог резервных копий |
| `PA_BACKUP_KEEP` | `14` | сколько копий хранить |
| `PA_ENV_FILE` | `.env` | какой файл окружения читать |

Доступ и тарифы:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `PA_CONNECTION_LIMITS` | `START=1,PRO=3,ULTRA=5` | лимит аккаунтов Playerok (1–20, вложенные тарифы) |
| `DISABLED_FEATURES` | пусто | глобальный kill switch: значения `Feature` через запятую |
| `TRIAL_DAYS` | `0` | пробный период START (0 = выключен) |
| `FIRST_PURCHASE_BONUS_PRO_DAYS` | `7` | бонусные дни при первой покупке PRO |
| `FIRST_PURCHASE_BONUS_ULTRA_DAYS` | `14` | бонусные дни при первой покупке ULTRA |

Защита и лимиты:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `PA_RATE_LIMIT_REQUESTS` | `20` | запросов на окно (Telegram и Mini App) |
| `PA_RATE_LIMIT_WINDOW` | `10` | окно лимита, секунды |
| `PLAYEROK_MIN_REQUEST_INTERVAL` | `1.0` | минимальный интервал запросов на аккаунт |
| `PLAYEROK_GLOBAL_MIN_INTERVAL` | `0.25` | минимальный интервал всех запросов Playerok |

Playerok и режимы:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `PA_MOCK_MODE` | `false` | демо-команда /demo (отдельные `mock_*` таблицы; не блокирует реальные подключения). Для отдельного тестового Mini App используйте `python -m tools.run_mock_ui`. |

Mini App (см. `docs/MINI_APP_DEPLOYMENT.md`):

| Переменная | По умолчанию | Описание |
|---|---|---|
| `PA_MINI_APP_URL` | пусто | публичный HTTPS-origin; пусто = Mini App выключен |
| `PA_MINI_APP_HOST` | `127.0.0.1` | адрес прослушивания (не выставляйте наружу) |
| `PA_MINI_APP_PORT` | `8090` | порт |
| `PA_MINI_APP_CLOUDFLARE` | `false` | Quick Tunnel (требует `PA_MINI_APP_HOST=127.0.0.1`) |
| `PA_MINI_APP_AUTH_MAX_AGE` | `3600` | максимальный возраст `initData`, секунды |

Необязательно: `TG_EMOJI_*` — ID кастомных эмодзи для оформления.

Полный шаблон: [`.env.example`](../.env.example).

## Проверка после установки

```bash
python tools/healthcheck.py     # миграции применены, integrity_check/foreign_key_check
python -m pytest -q             # тесты (нужен requirements-dev.txt)
```

В Telegram откройте Mini App → «Аккаунт». Для нового подключения выберите «Новый аккаунт», для миграции — «Заменить ключ» у прежнего аккаунта. Вставьте ключ и нажмите «Проверить и сохранить». Сохранённые cookie больше не работают. При замене бот проверит ID профиля и сохранит настройки и продажи на прежнем подключении.

Если панель недоступна, в личном чате есть `/connect` и `/reauth` для активного аккаунта. Ключ пройдёт через Telegram, удаление сообщения не гарантируется. Никому не пересылайте ключ. При утечке отзовите его в профиле Playerok.
Если настроен Mini App — кнопка «Открыть приложение».

## Обновление

1. Остановите бота (не удаляйте `.env`, `assistant.db`, `secret_store/`, `backups/`).
2. Обновите код, `pip install -r requirements.txt` (версии не поднимайте произвольно,
   `PlayerokAPI` закреплён).
3. Сделайте резервную копию (`docs/BACKUP_RESTORE.md`).
4. Запустите `python main.py`: недостающие миграции применятся автоматически.
5. `python tools/healthcheck.py` должен вернуть `OK`.
