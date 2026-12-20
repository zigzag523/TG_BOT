# TG_BOT — единый бэклог технического долга

Обновляется по каждой задаче миссии. Статусы: `TODO`, `IN_PROGRESS`, `BLOCKED_EXTERNAL`,
`IMPLEMENTED`, `VERIFIED`, `DONE`.

Правило: `DONE` — критерии приёмки выполнены и подтверждены проверкой (тест/CI/команда).
`VERIFIED` — реализовано и проверено тестом, но требует ручной/live-приёмки владельцем.
`BLOCKED_EXTERNAL` — невозможно завершить без внешней системы или разрешения владельца.

Ветка миссии: `arena/55e0738f-tg-bot` (от `main` @ `c382e95`).

## P0 — критическая надёжность

| ID | Приоритет | Задача | Компоненты | Критерии приёмки | Статус | Проверки |
|---|---|---|---|---|---|---|
| P0-01 | P0 | Восстановить отсутствующий модуль `config.py` (`Config`, `from_env`, `connection_limit`) | `config.py`, `.gitignore`, весь проект | приложение и тесты запускаются с чистого checkout; `.gitignore` не скрывает исходники | DONE | `pytest` 1063 passed; commit `0ff0548` |
| P0-02 | P0 | Удалить мёртвый `modules/telegram_stars.py` и устаревшие Stars-тесты (после миграции 043) | `modules/`, `tests/` | нет кода, ссылающегося на удалённый ledger | DONE | `pytest tests/test_stage87_plugins_and_stars.py` 16 passed; commit `0ff0548` |
| P0-03 | P0 | Проверка PR #2 (история кошелька): `filter.userId` своего аккаунта, persisted GET только при Forbidden, без подмены 403 | `playerok/client.py` | 403 не маскируется, читается только собственный аккаунт | VERIFIED | PR #2 смёржен в ветку миссии; `pytest tests/test_playerok_client.py` 70 passed |
| P0-04 | P0 | Проверка PR #3 (Buyer CRM): покупки = только `CONFIRMED`, нормализация UUID, миграция 045 без потери заметок | `core/identifiers.py`, `database/` | PAID/SENT/ROLLED_BACK/FAILED не увеличивают покупки; заметки сохраняются | VERIFIED | merge PR #3; миграция проверена на временной БД в CI |
| P0-05 | P0 | Проверка PR #4 (баланс/способы получения/телефон); исправлен конфликт флагов телефона | `playerok/client.py` | явный True важнее явного False из другой обёртки SDK | VERIFIED | `pytest tests/test_playerok_client.py tests/test_balance.py` 82 passed |
| P0-06 | P0 | GitHub Actions CI (pytest 3.11/3.12, syntax, imports, architecture, secrets, migrations, JS) | `.github/workflows/ci.yml`, `tools/ci_checks.py` | workflow запускается на PR и main, реальный зелёный run | DONE | run #50628813181 — success, 4/4 job (branch protection не настраивалась, см. блокировки) |
| P0-07 | P0 | SecretStore: не отслеживать runtime-секреты, правила `.gitignore`, README каталога | `.gitignore`, `secret_store/` | `git ls-files` не содержит `*.secret`, файлы на диске сохранены | DONE | commit `0ff0548`, проверка `tools.ci_checks secrets` |
| P0-08a | P0 | Ротация `PA_SECRET_ENCRYPTION_KEY` без потери секретов | `core/secret_store.py`, `tools/rotate_secret_key.py` | перешифрование проверяет все файлы до записи, при повреждении ничего не меняет; старый ключ перестаёт читать хранилище | DONE | `reencrypt_all(dry_run=…)`, CLI `--dry-run/--apply`, `--new-key-file` (0600); `tests/test_secret_rotation.py` 13 passed |
| P0-08b | P0 | Очистка истории Git от `secret_store/*.secret` и `.env` | Git history, `main` | разрешение владельца получено; нужен force-push в `main` и все ветки (агенту запрещён), плюс production-ключ и перевыпуск сессий | BLOCKED_EXTERNAL | runbook `docs/SECRET_HISTORY_PURGE.md`; аудит `python -m tools.secret_history_audit` находит 30 добавлений (15 файлов, коммиты `f3c7524`, `c382e95`) |
| P0-09 | P0 | Mock обязан реализовывать порты (`get_balance`, `list_my_deals`) | `playerok/mock.py` | демо-режим не падает на балансе | DONE | новый тест `test_mock_client_exposes_balance_and_paginated_deals_from_ports` |
| P0-10 | P0 | Аудит безопасности Mini App: initData HMAC, Origin, one-shot токены, rate limit, team roles | `bot/miniapp/` | все изменяющие роуты проверяют Origin; токены одноразовые | VERIFIED | аудит + существующие тесты `test_miniapp_auth.py`, `test_miniapp_server.py` |
| P0-11 | P0 | Аудит IDOR / `UserScope` / `authorize()` | `core/`, `database/repository.py` | любой SQL в `UserScope` фильтрует `user_id` | DONE | структурный тест + `tools.ci_checks architecture` |
| P0-12 | P0 | Проверка объявленного размера листа Excel (обход через `<dimension>`) | `modules/excel.py`, тест | файл с раздутым dimension отклоняется до openpyxl | DONE | `pytest tests/test_excel.py` 69 passed |

## P1 — архитектура и надёжность

| ID | Приоритет | Задача | Компоненты | Критерии приёмки | Статус | Проверки |
|---|---|---|---|---|---|---|
| P1-01 | P1 | Устойчивое SQLite-хранилище фоновых заданий Mini App | `bot/miniapp/`, `database/` | job_id/состояние/прогресс/ошибка/idempotency сохраняются после рестарта; lease от повторного запуска | DONE | миграция 046, `database/jobs.py`, `tests/test_miniapp_jobs_store.py` 12 passed; commit `ac9e520` |
| P1-02 | P1 | Разделение `bot/service.py` на application services | `bot/service.py`, новые `bot/services/*` | публичные методы и поведение неизменны; нет циклических импортов | DONE | шаги 1–12: 12 application services в `bot/services/*`, нейтральные модули `bot/replies|dialog_state|safe_value|formatting|login_flow|safe_errors|version`; service.py 10 404 → 3 638 строк (−65 %); `tests/test_service_split.py` 29 passed; полный набор 1144 passed |
| P1-03 | P1 | Разделение `database/repository.py` (3 618 строк) по предметным областям | `database/repository.py`, `database/repositories/` | единая граница `UserScope`, один SQL на операцию | DONE | 16 `Scope*Mixin` + 5 `Repository*Mixin` + `support.py`; `repository.py` 3 618 → **150 строк (−96 %)**, публичный API реэкспортирован; `tests/test_repository_split.py` (8 тестов), `test_data_isolation` и `ci_checks architecture` сканируют миксины |
| P1-04 | P1 | Доведение Module Registry (`modules/contracts.py`, `registry.py`) | `modules/` | контракты зависимостей, отсутствие Telegram-импортов | VERIFIED | реестр проверяет себя: уникальные ключи/функции, тариф = `FEATURE_MIN_PLAN`, `available(ctx)`/`by_feature()`; `tests/test_module_registry.py` 8 passed (+17 subtests) |
| P1-05 | P1 | Разделение `bot/miniapp/static/app.js` (3 717 строк) на JS-модули | `bot/miniapp/static/js/` | экраны и API-маршруты без регрессий, `node --check` для каждого файла | DONE | `app.js` 3 717 → **70 строк** (точка входа), `js/core.js` + 12 `js/screens/*.js`; токен-в-токен сверка с прежним файлом (54 433 токена); `tests/test_miniapp_modules.py` (граф импортов + загрузка модулей в Node с заглушкой DOM) |
| P1-06 | P1 | Contract tests Playerok: фикстуры обезличенных ответов, соответствие adapter↔mock↔ports | `playerok/`, `tests/fixtures/playerok/` | новый метод = Protocol + client + mock + тест; отсутствующее поле ≠ 0; ошибки 401/403/404/409/429/5xx/timeout | DONE | `tests/test_playerok_contract.py` 29 passed (фикстуры баланса/сделок/карточек/obtaining, мета-тесты портов и mock, 409 → `ClientValidationError`); `tools.ci_checks architecture` |
| P1-07 | P1 | Обработка ошибок Playerok (401/403/429/5xx/timeout/неполный JSON) | `playerok/client.py` | мутации не повторяются, чтения — по правилам | VERIFIED | `tests/test_playerok_client.py` |
| P1-08 | P1 | Live smoke-test Playerok | внешняя система | реальный аккаунт и разрешение владельца | BLOCKED_EXTERNAL | нет тестового аккаунта в среде |
| P1-09 | P1 | Roblox/Excel: полнота обязательных параметров категории, серверная проверка | `modules/excel.py`, `bot/service.py`, Mini App | создание карточки невозможно без обязательных полей; ошибка называет поле | VERIFIED | серверная сверка строк с каталогом Playerok в `miniapp_listing_prepare` и `excel_write_confirm`; `tests/test_listing_catalog_validation.py` 10 passed |

## P2 — production readiness

| ID | Приоритет | Задача | Компоненты | Критерии приёмки | Статус | Проверки |
|---|---|---|---|---|---|---|
| P2-01 | P2 | Миграции: пустая БД, повторный запуск, пошаговое применение, integrity, foreign keys | `database/` | автоматическая проверка в CI | DONE | `python -m tools.ci_checks migrations` (46 миграций) |
| P2-02 | P2 | Backup/restore на временной копии | `core/backup.py`, `tools/restore_backup.py` | копия открывается и проходит integrity_check; восстановление возвращает данные, сохраняет текущую базу, блокируется при запущенном боте | DONE | `restore_backup()` + CLI; `tests/test_restore_backup.py` 5 passed; шаг `migrations` в CI |
| P2-03 | P2 | Воспроизводимая установка зависимостей | `requirements*.txt`, CI | чистый install на 3.11/3.12, `aiogram<3.33` | DONE | job `package` в CI |
| P2-04 | P2 | README и актуальная документация (архитектура, установка, SecretStore, Termux, Mini App, БД, backup, тесты, troubleshooting) | `README.md`, `docs/` | документация соответствует коду | DONE | `README.md` + `docs/ARCHITECTURE|SETUP|SECRETS|DATABASE|BACKUP_RESTORE|TESTING|DEVELOPMENT|TROUBLESHOOTING|AGENT_PROGRESS.md`, обновлён `.env.example` |
| P2-05 | P2 | Аналитика: отсутствие двойного подсчёта, «нет данных» ≠ 0, свежесть кэша | `bot/services/analytics_ops.py`, `competitor_ops.py`, `database/repositories/scope_metrics.py` | тесты на сценарии | DONE | баланс: `total` только при известном `frozen`; примечание CRM = CONFIRMED; свежесть: `catalog_cache_age_seconds`, `metrics_age_seconds`/`metrics_stale`, `cache_age_seconds` у снимка кошелька (`cached_at`); устаревший/«будущий» снимок не подменяет Playerok; повторный расчёт не дублирует контрольную точку; `tests/test_analytics_freshness.py` (10 тестов) + `tests/test_statistics.py` |
| P2-06 | P2 | Автовыдача: unknown/sending, повторные попытки, восстановление | `modules/auto_delivery.py` | нет двойной выдачи, нет потери шаблонов | VERIFIED | существующие тесты `test_stage87_plugins_and_stars.py` |
| P2-07 | P2 | Плагины (KOSell, YuPay, ReSellCodes, FoxReload, G2Bulk): единые ошибки, таймауты, health | `modules/plugin_manager.py` | ключи в SecretStore, нет утечек в логах | VERIFIED | `pytest tests/test_stage87_plugins_and_stars.py tests/test_yupay_client.py tests/test_foxreload_client.py` |
| P2-08 | P2 | Уведомления/автоматизации: дедупликация, отмена, журналы | `modules/notifications.py`, `modules/automation.py` | нет потери событий | VERIFIED | `tests/test_notifications.py` |
| P2-09 | P2 | Мониторинг (Operations Health, Seller Radar, healthcheck) без секретов | `modules/operations_health.py`, `tools/healthcheck.py` | health не печатает секреты | VERIFIED | существующие тесты |
| P2-10 | P2 | Разделение Mini App JS и сценарные проверки | `tests/test_miniapp_modules.py` | — | DONE | см. P1-05: модули + проверка графа импортов, загрузки и обвязки событий |

## Журнал шагов P1-02 (разделение `bot/service.py`)

| Шаг | Что вынесено | Куда | Проверка |
|---|---|---|---|
| 1 | Excel-сценарии: импорт, пересоздание, правка, шаблоны, отчёты (16 методов, 671 строка) | `bot/services/excel_ops.py::ExcelOpsMixin` | `tests/test_excel.py`, `tests/test_listing_rules.py`, `tests/test_service_split.py`; полный набор 1096 passed |
| 2 | Buyer CRM и чаты: `miniapp_buyers`, профили, чаты, `buyer_*` (15 методов, 382 строки) | `bot/services/buyer_ops.py::BuyerOpsMixin` | `tests/test_buyer_actions.py`, `tests/test_buyer_crm_stage83.py`, `tests/test_miniapp_chat_service_stage83.py`; полный набор 1106 passed |
| 2 | `DialogState` + `DIALOG_TTL` (нужны сервисам без циклического импорта) | `bot/dialog_state.py` (прежнее имя `_Dialog` сохранено) | `tests/test_service_split.py::test_dialog_state_type_is_shared_and_keeps_previous_names` |
| 3 | Аналитика, финансы, транзакции, счётчики статистики (11 методов, 572 строки) | `bot/services/analytics_ops.py::AnalyticsOpsMixin` | `tests/test_miniapp_service.py`, `tests/test_statistics.py`, `tests/test_service_split.py`; полный набор 1108 passed |
| 3 | `safe_metric_int` (общий нормализатор счётчиков «нет данных ≠ 0») | `bot/safe_value.py` (прежнее имя `_safe_metric_int` сохранено) | `tests/test_service_split.py::test_analytics_keeps_unknown_values_unknown` |
| 4 | Каталог Playerok: игры, категории, параметры, выбор в диалоге (25 методов, 617 строк) | `bot/services/catalog_ops.py::CatalogOpsMixin` | `tests/test_listing_catalog_validation.py`, `tests/test_miniapp_service.py`, `tests/test_service_split.py`; полный набор 1108 passed |
| 5 | Подготовка/предпросмотр/публикация карточки из Mini App (13 методов, 377 строк) | `bot/services/listing_ops.py::ListingOpsMixin` | `tests/test_miniapp_service.py`, `tests/test_miniapp_server.py`, `tests/test_service_split.py`; полный набор 1109 passed |
| 5 | `CANCEL_BUTTONS` (кнопка отмены диалога) | `bot/replies.py` (прежнее имя `_CANCEL` сохранено) | `tests/test_service_split.py::test_single_cancel_button_is_shared_between_services` |
| 6 | Telegram-диалог карточки и массовые операции (22 метода, 893 строки) | `bot/services/listing_dialog_ops.py::ListingDialogMixin` | `tests/test_bulk_manage.py`, `tests/test_miniapp_service.py`, `tests/test_service_split.py`; полный набор 1111 passed |
| 7 | Плагины провайдеров (52 метода, 227 строк) | `bot/services/plugin_ops.py::PluginOpsMixin` | `tests/test_stage87_plugins_and_stars.py`, `tests/test_service_split.py`; полный набор 1112 passed |
| 8 | Автовыдача и склады, покупательская выдача (22 метода, 374 строки) | `bot/services/delivery_ops.py::DeliveryOpsMixin` | `tests/test_delivery_owner.py`, `tests/test_miniapp_stock_pool_stage82.py`, `tests/test_customer_delivery_stock_pool_stage82.py`; полный набор 1114 passed |
| 9 | Подключение аккаунта Playerok, переключение, отключение (14 методов, 326 строк) | `bot/services/account_ops.py::AccountOpsMixin` | `tests/test_connect_flow.py`, `tests/test_otp_auth.py`, `tests/test_reauth.py`, `tests/test_connections.py`, `tests/test_diagnostics.py`; полный набор 1136 passed |
| 9 | Login-flow (состояние, TTL, лимиты OTP) и безопасная диагностика ошибок | `bot/login_flow.py`, `bot/safe_errors.py`, `bot/version.py` (прежние имена сохранены) | `tests/test_service_split.py::test_login_flow_has_no_persistence`, `..._share_the_bot_service_log_channel` |
| 10 | Уведомления, автоматизации, дайджест, обратная связь (17 методов, 493 строки + константы режимов) | `bot/services/notification_ops.py::NotificationOpsMixin` | `tests/test_notifications.py`, `tests/test_service_split.py`; полный набор 1139 passed |
| 11 | Карточки: список, правка, массовые операции, перевыставление (25 методов, 1 015 строк + лимиты площадки) | `bot/services/item_ops.py::ItemOpsMixin` | `tests/test_bulk_manage.py`, `tests/test_items_relist.py`, `tests/test_miniapp_service.py`, `tests/test_service_split.py`; полный набор 1141 passed |
| 11 | `fmt_money`/`fmt_time` (общее форматирование) | `bot/formatting.py` (прежние имена `_fmt_money`/`_fmt_time` сохранены) | `tests/test_service_split.py::test_money_formatting_is_shared` |
| 12 | Конкуренты, авторепрайсинг, seller intelligence (20 методов) | `bot/services/competitor_ops.py::CompetitorOpsMixin` | `tests/test_competitor_intelligence_stage82.py`, `tests/test_competitor_history.py`; полный набор 1144 passed |
| 12 | `exact_positive_price` (валидатор цены Playerok) | `bot/safe_value.py` (прежнее имя `_exact_positive_price`) | `tests/test_service_split.py::test_price_validator_is_shared_and_rejects_silent_rounding` |
| 1 | `Reply`, `GENERIC_ERROR` (нужны сервисам без циклического импорта) | `bot/replies.py` (реэкспорт из `bot.service` сохранён) | `tests/test_service_split.py::test_public_types_are_importable_from_previous_locations` |

Дальнейшее дробление не требуется: в `bot/service.py` остались связные диалоговые потоки
(`dialog_input`, `listing_input`), себестоимость/прибыль и `__init__`. `database/repository.py` (P1-03)
и `bot/miniapp/static/app.js` (P1-05) уже разделены миксинами и ES-модулями. Правило переноса: методы переезжают
только вместе со своими приватными помощниками, декораторы (`@staticmethod`, `@property`)
переносятся дословно, публичный API `BotService` не меняется, после каждого шага —
полный `pytest` и `python -m tools.ci_checks all`.

## Внешние блокировки

1. **P0-08b** — 15 файлов `secret_store/*.secret` остаются в истории Git (коммиты `f3c7524`,
   `c382e95`). **Разрешение владельца получено.** Осталось: ротация ключа в production
   (`tools/rotate_secret_key`), перевыпуск сессий Playerok (email-коды) и force-push в `main`
   после `git filter-repo`. Агент не выполняет force-push в `main` и не имеет production-ключа;
   пошаговый runbook: `docs/SECRET_HISTORY_PURGE.md`.
2. **P1-08** — live smoke-test Playerok: нет тестового аккаунта, реальные мутации запрещены
   без отдельного разрешения владельца.
3. **P0-06** — «обязательные проверки для merge» (branch protection) требуют
   административного доступа к настройкам репозитория; workflow добавлен, правила защиты
   не менялись.
