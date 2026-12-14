# Stage 80 — Control Center

## Что добавлено

- Единый экран Control Center в Mini App в разделе «Управление».
- Сводка локального состояния Playerok-подключения, задач планировщика, очереди цен, EXPIRED, Recreate, AutoDelivery, неизвестных публикаций и Recovery.
- Seller Radar: активные и разрешённые инциденты с подробным описанием и датами обнаружения.
- Журнал последних событий: только тип операции, результат и время.
- Метаданные фоновых Mini App jobs текущего процесса: действие, короткий ID, состояние и время создания.
- Кнопка ручного обновления снимка.

## Backend

`GET /api/operations` использует проверенный Telegram `initData` и вызывает `BotService.miniapp_operations()`.

`BotService.miniapp_operations()` повторно вызывает `PermissionService.authorize(telegram_id, Feature.OPERATIONS_HEALTH)`, затем использует `OperationsHealthService.snapshot()`, `refresh_radar()` и `recent_history()`.

Все обращения к данным выполняются через `UserContext.scope`. В ответ не включаются `operation_logs.details`, тексты исключений, секреты, токены, payload шаблонов или ID карточек, затронутых внутренними операциями.

## Границы и безопасность

- Control Center — диагностический read-only экран. Запуск Recovery вручную из Mini App не добавлялся: восстановление остаётся под управлением существующего lifecycle/scheduler и SQLite lease.
- Mini App jobs хранятся в памяти процесса и исчезают после перезапуска. В интерфейсе они помечены как задания текущего процесса; постоянное состояние доменных операций и Recovery продолжает храниться в SQLite.
- Локальный снимок не гарантирует актуальный статус карточки на Playerok. Для `unknown` и `interrupted` пользователь должен сверить фактический исход на площадке перед повтором.
- Миграция SQLite не требуется.

## Проверки

- `tests.test_miniapp_server`
- `tests.test_operations_health`
- `tests.test_miniapp_service`
- `tests.test_miniapp_stage79`
- `tests.test_recovery`
- `tests.test_seller_radar`
- `python -m compileall`
- `node --check bot/miniapp/static/app.js`
