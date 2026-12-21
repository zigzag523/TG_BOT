# Архитектура TG_BOT

## Слои

```
core/      →   modules/   →   bot/   →   database/
(доступ,        (бизнес-       (Telegram,     (SQLite,
 подключения,    логика без     Mini App,      миграции,
 планировщик,    Telegram и     UI)            Repository/UserScope)
 SecretStore)    Playerok)
                     │
                     └── playerok/ports.py (Protocol) ── playerok/client.py / mock.py
```

Правила, которые проверяются автоматически (`python -m tools.ci_checks architecture`):

1. `modules/` не импортирует `playerok.client`, `playerok.mock`, `playerok.listener`,
   `playerok.auth` — только `playerok.ports`.
2. `bot/handlers/` не импортирует `database`, `playerok`, `modules`: обработчик получает
   готовый ответ от `BotService`.
3. `core/` не импортирует `bot/`.
4. ORM отсутствует: только `sqlite3` и dataclass-модели.
5. SQL внутри `UserScope` — строковый литерал, содержащий фильтр `user_id`.
6. Каждый метод порта реализован в `playerok/mock.py`.

## Доступ

- `PermissionService.authorize(telegram_id, Feature)` — единственная точка решения о доступе.
  Возвращает `UserContext` с `user_id`, тарифом, флагами и `UserScope`.
- `UserContext.scope` всегда привязан к `user_id`; передать чужой идентификатор в запрос
  данных невозможно. Дополнительно `scope.bind(connection_id)` ограничивает аккаунтом Playerok.
- `PermissionService.allows(ctx, feature)` — только для отрисовки UI. Решение принимает
  `authorize()`; `allows()` не выдаёт доступ.
- Модель доступа: `Subscription.enabled_features`, владелец (`config.owner_telegram_id`),
  `users.status='blocked'`, глобальный kill switch `config.disabled_features`, роли команды
  (`operator`, `analyst` — аналитик только читает).

## Playerok

```
modules/... → PlayerokReadPort / PlayerokWritePort (Protocol)
                         ▲                      ▲
              playerok/client.py         playerok/mock.py
              (неофициальный SDK)        (демо-режим PA_MOCK_MODE)
```

- Все вызовы идут через `PlayerokClient`, который переводит ошибки SDK в `ClientError`
  (`ClientAuthError`, `ClientForbidden`, `ClientRateLimited`, `ClientTransientError`,
  `ClientValidationError`, `ClientNotSent`).
- Повторяются только безопасные чтения. Создание карточки, публикация, отправка сообщения и
  изменение сделки выполняются один раз: неизвестный результат нельзя повторять автоматически,
  сначала нужно сверить реальное состояние на Playerok.
- Адаптер не обходит серверные ограничения: HTTP 403 остаётся 403 и объясняется пользователю.

## Mini App (фронтенд)

`bot/miniapp/static/` — статика, которую сервер отдаёт без авторизации (данные закрыты API):

- `index.html` подключает `app.js` как ES-модуль (`type="module"`, кеш-бастер `v=138`);
- `app.js` (точка входа) — маршрутизация экранов (`allowedViews`), регистрация кнопок
  «Повторить» и запуск `bootstrap()`;
- `js/core.js` — состояние (`state`), API-клиент с таймаутами и повторной отправкой idempotent
  запросов, форматирование, тосты, навигация; ядро не импортирует экраны;
- `js/screens/*.js` — по модулю на экран (`home`, `items`, `crm`, `operations`, `analytics`,
  `tools`, `wallet`, `delivery`, `competitors`, `plugins`, `providers`, `account`);
- `package.json` с `"type": "module"` — чтобы браузер и `node --check` читали `*.js` как модули.

Правило: новый экран — отдельный файл в `js/screens/` плюс строка в `allowedViews` и `navigate`.
Ошибка загрузки экрана показывается через `showError()`, повтор — через обработчик,
зарегистрированный `registerRetry(view, fn)`.

## Фоновые процессы

- `PeriodicScheduler` — периодические задачи (синхронизация, дедлайны, радар).
- `RecoveryService` + `operation_attempts` — восстановление незавершённых операций.
- `MiniAppJobManager` — фоновые задания Mini App. При наличии репозитория состояние пишется
  в SQLite (`miniapp_jobs`), поэтому статус переживает рестарт; «зависшие» задания при старте
  помечаются `interrupted` и не повторяются сами.
- `core/instance_lock.py` — один процесс на каталог проекта (защита от двух ботов на одной БД).

## Время, деньги, размеры

- В БД время хранится строкой UTC ISO-8601 `YYYY-MM-DDTHH:MM:SSZ` (`database.repository.iso`).
- Денежные значения разбираются через `Decimal`; отсутствующее поле остаётся `None`,
  а не превращается в ноль.
- Числовые метрики ограничены 64-битным целым SQLite; невалидные значения не записываются.
