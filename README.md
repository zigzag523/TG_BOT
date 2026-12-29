# Playerok Assistant (TG_BOT)

SaaS Telegram-бот для продавцов Playerok: карточки товаров, сделки, Buyer CRM, аналитика,
автовыдача, автоматизации, плагины и Telegram Mini App. Данные хранятся в SQLite,
бизнес-логика отделена от Telegram-обработчиков, интеграция с Playerok идёт только через
порты (`playerok/ports.py`).

> ⚠️ Проект использует неофициальную библиотеку `PlayerokAPI==0.6.1`. Версия закреплена
> намеренно: обновление SDK без проверки контрактов ломает адаптер.

Подключение: создайте API-ключ в настройках Playerok. В Mini App откройте «Аккаунт», выберите новый или прежний аккаунт и введите ключ в защищённое поле. При миграции выбирайте прежнее подключение, чтобы сохранить его ID, настройки и историю. Старая сессия не используется. Без Mini App доступны /connect и /reauth в личном чате (сообщение проходит через Telegram, удаление не гарантируется). При 401 замените ключ, при 403 проверьте права, при 429 подождите. Не передавайте ключ в отчётах или командах.


## Быстрый старт

```bash
python3.11 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt        # для разработки/тестов: pip install -r requirements-dev.txt
python main.py                          # первый запуск создаст .env и спросит токен/Telegram ID
```

При первом запуске `bootstrap_env.ensure_env()` создаёт `.env` с правами `0600`, генерирует
`LICENSE_PEPPER` и `PA_SECRET_ENCRYPTION_KEY`. **Сохраните эти два значения отдельно от
базы**: без них выданные коды лицензий и сохранённые сессии Playerok не восстановить.

Полная инструкция: [`docs/SETUP.md`](docs/SETUP.md). Android/Termux:
[`TERMUX_MINIAPP_SETUP.md`](TERMUX_MINIAPP_SETUP.md) и [`INSTALL_ANDROID.txt`](INSTALL_ANDROID.txt).

## Документация

| Документ | Содержание |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | слои, порты Playerok, доступ к данным, принятые ограничения |
| [`docs/UI_STYLE.md`](docs/UI_STYLE.md) | дизайн-система: язык, тексты, палитра, анимации, доступность, названия разделов |
| [`docs/GLOSSARY.md`](docs/GLOSSARY.md) | канонические термины интерфейса и предметной области |
| [`docs/adr/0001-ui-baseline.md`](docs/adr/0001-ui-baseline.md) | ADR-0001: базовая линия UI, границы изменений и процесс |
| [`docs/SETUP.md`](docs/SETUP.md) | установка, `.env`, все переменные окружения, запуск |
| [`docs/SECRETS.md`](docs/SECRETS.md) | SecretStore, ключи шифрования, ротация, что нельзя коммитить |
| [`docs/DATABASE.md`](docs/DATABASE.md) | SQLite, миграции, `UserScope`, фоновые задания |
| [`docs/BACKUP_RESTORE.md`](docs/BACKUP_RESTORE.md) | резервные копии и проверенное восстановление |
| [`docs/TESTING.md`](docs/TESTING.md) | pytest, CI-проверки, что означают уровни тестов |
| [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) | как добавить функцию и новый метод Playerok API |
| [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) | типовые ошибки и диагностика |
| [`docs/MINI_APP_DEPLOYMENT.md`](docs/MINI_APP_DEPLOYMENT.md) | развёртывание Mini App за HTTPS |
| [`docs/TECH_DEBT_BACKLOG.md`](docs/TECH_DEBT_BACKLOG.md) | актуальный бэклог технического долга |
| [`docs/AGENT_PROGRESS.md`](docs/AGENT_PROGRESS.md) | контрольная точка работ |

Каталог `docs/` содержит и исторические аудиты. Файлы `STAGE*.md`/`UPDATE_*.txt` в корне —
история поставок; они не являются актуальной документацией.

## Проверки

```bash
python -m pytest -q                     # полный набор тестов
python -m tools.ci_checks all           # syntax, imports, architecture, secrets, js, migrations
python -m tools.ci_checks js            # node --check для всех модулей фронтенда
```

CI (`.github/workflows/ci.yml`) запускается на push и pull request в `main`: тесты на
Python 3.11 и 3.12, проверки архитектуры/секретов/миграций, `node --check` и установка
`requirements.txt` на чистой среде.

## Структура

```
main.py                 точка входа: конфигурация, БД, бот, планировщик, Mini App
config.py               Config (frozen dataclass) + валидация + from_env()
core/                   доступ (PermissionService), подключения, лимиты, планировщик, SecretStore, backup
modules/                бизнес-логика без Telegram: Excel, автовыдача, плагины, аналитика, восстановление
bot/                    Telegram-слой: тонкие обработчики, BotService, UI, Mini App (aiohttp + static)
database/               SQLite: engine, миграции, Repository/UserScope, хранилище заданий
playerok/               ports.py (Protocol), client.py (адаптер), mock.py (демо), auth, listener
tools/                  healthcheck, read-only диагностика Playerok, CI-проверки
tests/                  pytest/unittest-набор (1100+ проверок)
```

## Изоляция и безопасность (кратко)

- Пользователь определяется только через `PermissionService.authorize()`; данные читаются
  через `UserScope`, привязанный к `user_id`. UI-флаг `allows()` не является авторизацией.
- Mini App проверяет подпись `initData`, свежесть `auth_date`, `Origin` для изменяющих
  запросов, роли команды и лимиты; подтверждения одноразовые.
- Секреты подключений хранятся в зашифрованном `SecretStore` и не попадают в БД, логи и Git.
- Ошибки внешних API не маскируются: HTTP 403 Playerok показывается как ограничение API,
  отсутствующее поле не превращается в ноль, «неизвестный результат» не считается ошибкой.

## Лицензия и статус

Внутренний проект владельца. Не публикуйте `.env`, `secret_store/`, базы SQLite и бэкапы.
