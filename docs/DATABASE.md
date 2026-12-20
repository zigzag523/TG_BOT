# SQLite, миграции и доступ к данным

## Основы

- Файл базы задаётся `PA_DB_PATH` (по умолчанию `assistant.db`). Режим — WAL,
  `foreign_keys=ON`, `busy_timeout=30s`.
- Каждая операция открывает своё соединение (`Database.tx()`): запись — `BEGIN IMMEDIATE`,
  чтение — `BEGIN`. Это безопасно для потоков и `asyncio.to_thread`.
- ORM не используется: только `sqlite3` и dataclass-модели (`database/models.py`).
- Время — строка UTC `YYYY-MM-DDTHH:MM:SSZ` (`database.repository.iso`/`parse_iso`).

## Миграции

- Файлы `database/migrations/NNN_name.sql` применяются автоматически при старте
  (`Database.migrate()`) в порядке сортировки; применённые версии хранятся в
  `schema_migrations`.
- Повторный `migrate()` безопасен: ничего не применяется второй раз.
- Имя файла обязано соответствовать `^\d{3}_[a-z0-9_]+$`; каждая миграция выполняется
  в транзакции `BEGIN IMMEDIATE ... COMMIT`.
- Историю миграций нельзя переписывать: изменения оформляются новой миграцией.
  Пример: `043_remove_telegram_stars.sql` не удаляет старые 032/033/035, а убирает ledger.

Проверки:

```bash
python -m tools.ci_checks migrations
```

Проверка создаёт временные базы и подтверждает: все миграции применяются на пустой БД,
повторный запуск ничего не делает, `integrity_check` = ok, `foreign_key_check` пуст,
каждая миграция применяется поверх состояния из предыдущих (пошаговое обновление старой
базы), резервная копия открывается и содержит все версии.

## Доступ к данным

`database/repository.py` — тонкая сборка (~150 строк): он объявляет два уровня и реэкспортирует
прежний публичный API (`iso`, `parse_iso`, `account_label`, исключения), а сами запросы лежат в
`database/repositories/`:

- `Repository` (миксины `Repository*Mixin`: `system_users`, `owner_panel`, `delivery_queue`,
  `account_settings`, `plugins`) — системные операции (пользователи, лицензии, лог операций)
  и фабрика `scope()`; административные вызовы выполняются после
  `PermissionService.require_owner()`/`authorize_basic()`.
- `UserScope` (миксины `Scope*Mixin`: `scope_deals`, `scope_catalog`, `scope_connections`,
  `scope_operations`, …) — единственная граница пользовательских данных: все SQL фильтруются по
  `user_id`, а `scope.bind(connection_id)` дополнительно ограничивает аккаунтом Playerok.
- `support.py` — общие константы, исключения и преобразователи строк (`iso`, `_deal`, `redact`).

Границы проверяют `tests/test_repository_split.py` (каждый миксин подключён ровно к одному уровню,
нет дублей методов, SQL не осталось в `repository.py`) и `tests/test_data_isolation.py`
(каждый запрос `UserScope` содержит `user_id`).

Любой новый запрос к пользовательским данным:

1. добавляется в подходящий `Scope*Mixin` в `database/repositories/`;
2. содержит `user_id = ?` (структурный тест и `tools.ci_checks architecture` это проверяют);
3. не собирает SQL f-строкой (варьируемые параметры передаются как `?`).

## Фоновые задания Mini App

Таблица `miniapp_jobs` (миграция 046):

| Поле | Назначение |
|---|---|
| `job_id` | случайный идентификатор (PK) |
| `telegram_id`, `user_id` | владелец задания; чтение только по проверенному `telegram_id` |
| `connection_id` | аккаунт Playerok на момент запуска |
| `action`, `status` | тип операции и `running/succeeded/failed/cancelled/interrupted` |
| `progress`, `result_json`, `error_code` | прогресс, безопасный результат, безопасный код ошибки |
| `idempotency_key`, `lease_until` | защита от повторного запуска той же операции |
| `created_at`, `updated_at` | UTC-время |

При старте процесса все `running` задания помечаются `interrupted` с сообщением «проверьте
состояние в Playerok»: неизвестный результат торговой мутации не считается неудачей и не
повторяется автоматически. Завершённые задания старше часа удаляются.

## Диагностика

```bash
python tools/healthcheck.py                 # миграции + integrity_check + foreign_key_check
python -c "from database.engine import Database; print(Database('assistant.db').integrity_problems())"
```

Не экспериментируйте с рабочей базой: любые проверки восстановления выполняйте на копии
(`docs/BACKUP_RESTORE.md`).
