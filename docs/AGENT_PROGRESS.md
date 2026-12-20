# Контрольная точка работ (AGENT_PROGRESS)

Обновляется после каждой завершённой задачи. Если контекст потерян — продолжать с
«Следующая задача», не переделывая завершённое.

## Текущее состояние

| Поле | Значение |
|---|---|
| Исполнитель | Arena Agent |
| Ветка | `arena/55e0738f-tg-bot` (от `main` @ `c382e95`) |
| Последний этап | P0 закрыт; P1-01/P1-04/P1-09 закрыты; P1-02 шаги 1–8 (service.py −40 %); P2-02/P2-04 закрыты |
| Статус CI | зелёный run `50635167237` — 4/4 job (`Mini App JavaScript` 15 s, `pytest 3.11` 2 m26 s, `pytest 3.12` 2 m34 s, `package` 18 s) на коммите `8558b86` |
| HEAD | `9f7b2ed` (все изменения запушены в `origin/arena/55e0738f-tg-bot`) |
| Pull request | https://github.com/zigzag523/TG_BOT/pull/5 (ветка миссии → `main`, без merge) |
| Рабочая база/секреты | не изменялись; секреты не выводились |

## Последние завершённые задачи

1. **P0-01** Восстановлен отсутствующий `config.py` (без него не запускались ни бот, ни тесты).
   `.gitignore` больше не скрывает исходники.
2. **P0-02** Удалён мёртвый `modules/telegram_stars.py` и Stars-тесты после миграции 043.
3. **P0-03/04/05** PR #2, #3, #4 проверены и смёржены в ветку миссии; исправлен конфликт
   флагов подтверждения телефона (явный True важнее явного False из обёртки SDK).
4. **P0-06** Добавлен CI (`.github/workflows/ci.yml`) + `tools/ci_checks.py`; получен реальный
   зелёный run.
5. **P0-07** `secret_store/*.secret` больше не отслеживаются Git (файлы сохранены на диске).
6. **P0-09** Mock реализует `get_balance` и `list_my_deals` (демо-режим падал).
7. **P0-12** Проверка объявленного `<dimension>` в Excel выполняется до openpyxl;
   тест перестал быть no-op.
8. **P1-01** Устойчивое SQLite-хранилище заданий Mini App (`miniapp_jobs`, миграция 046).
9. **P1-09** Серверная сверка строк импорта с каталогом Playerok перед `create_item`.
10. **P2-02** `core.backup.restore_backup` + `tools/restore_backup.py`: проверенное
    восстановление с сохранением текущей базы и блокировкой при работающем боте.
11. **P2-04** Актуальная документация: `README.md`, `docs/ARCHITECTURE.md`, `SETUP.md`,
    `SECRETS.md`, `DATABASE.md`, `BACKUP_RESTORE.md`, `TESTING.md`, `DEVELOPMENT.md`,
    `TROUBLESHOOTING.md`, обновлён `.env.example`.
12. **P2-05** В отчёте статистики отсутствующий `frozen` больше не превращается в ноль;
    примечание CRM приведено к правилу «покупка = CONFIRMED».
13. **P1-02 (шаг 1)** Начато разделение `bot/service.py`: 16 Excel-методов (671 строка)
    вынесены в `bot/services/excel_ops.py::ExcelOpsMixin`, `Reply`/`GENERIC_ERROR` — в
    `bot/replies.py` с реэкспортом из `bot.service`. Публичный API не изменился,
    `service.py` 10 404 → 9 824 строки.
14. **P1-02 (шаг 2)** Buyer CRM и чаты (15 методов, 382 строки) вынесены в
    `bot/services/buyer_ops.py::BuyerOpsMixin`; `DialogState`/`DIALOG_TTL` — в
    `bot/dialog_state.py` (имя `_Dialog` сохранено). `service.py` 9 824 → 9 422 строки.
15. **P1-02 (шаг 3)** Аналитика, финансы и счётчики статистики (11 методов, 572 строки)
    вынесены в `bot/services/analytics_ops.py::AnalyticsOpsMixin`; `safe_metric_int`
    вынесен в `bot/safe_value.py`. `service.py` 9 422 → 8 832 строки.
16. **P1-02 (шаг 4)** Каталог Playerok (25 методов, 617 строк) вынесен в
    `bot/services/catalog_ops.py::CatalogOpsMixin`; `service.py` 8 832 → 8 190 строк.
17. **P1-02 (шаг 5)** Подготовка, предпросмотр и публикация карточки (13 методов, 377 строк)
    вынесены в `bot/services/listing_ops.py::ListingOpsMixin`; `CANCEL_BUTTONS` — в
    `bot/replies.py`. `service.py` 8 190 → 7 806 строк (−25 % от исходных 10 404).
18. **P1-02 (шаг 6)** Telegram-диалог карточки, копирование и массовые операции (22 метода,
    893 строки) вынесены в `bot/services/listing_dialog_ops.py::ListingDialogMixin`;
    `service.py` 7 806 → 6 892 строки (−34 % от исходных 10 404).
19. **P1-02 (шаг 7)** Плагины провайдеров (52 метода) вынесены в
    `bot/services/plugin_ops.py::PluginOpsMixin`; `service.py` 6 892 → 6 616 строк (−36 %).
20. **P1-02 (шаг 8)** Автовыдача и склады (22 метода, 374 строки) вынесены в
    `bot/services/delivery_ops.py::DeliveryOpsMixin`; `service.py` 6 616 → 6 222 строки (−40 %).
21. **P0-08a** Ротация ключа готова и проверена: `core.secret_store.reencrypt_all()` сначала
    валидирует все файлы и только затем перешифровывает; CLI `python -m tools.rotate_secret_key`
    (`--dry-run`, `--apply`, `--new-key-file` 0600) не печатает ни ключи, ни секреты.
    `python -m tools.secret_history_audit` перечисляет коммиты с секретами без содержимого.
    Runbook: `docs/SECRET_HISTORY_PURGE.md` (`tests/test_secret_rotation.py`, 13 тестов).
22. **P1-04** Module Registry проверяет себя при создании: уникальные ключи и функции,
    тариф модуля обязан совпадать с `FEATURE_MIN_PLAN`; добавлены `by_feature()` и
    `available(ctx)` (фильтр для меню, не авторизация). `tests/test_module_registry.py`.

## Результаты последних проверок

| Проверка | Результат |
|---|---|
| `python -m pytest -q` | 1136 passed, 258 subtests (включая корневой `test_sales_stats.py`) |
| `python -m tools.ci_checks all` | OK (syntax/imports/architecture/secrets/js/migrations) |
| Миграции | 46 файлов, применяются на пустой БД, пошагово и повторно; backup/restore OK |
| CI | run `50628813181` — success (все job's) |

## Следующие задачи (по приоритету)

1. **P1-02** Продолжить разделение `bot/service.py` (6 222 строки): подключение аккаунта
   (`connect_*`, OTP/2FA) по рецепту из «Точки возобновления» выше, затем уведомления и
   автоматизации. Правило: переносить методы вместе с приватными помощниками, декораторы —
   дословно, после каждого шага полный `pytest` + `ci_checks all`.
2. **P1-03** `database/repository.py` (3 618 строк): выделять `UserScope`-подобласти
   mixin-классами, сохраняя фильтр `user_id` в каждом SQL (его проверяет
   `tools.ci_checks architecture`) и единую границу доступа.
3. **P1-05/P2-10** Разделение `bot/miniapp/static/app.js` (3 717 строк) на модули + сценарные
   проверки (`node --check` уже в CI и `tools/ci_checks js`).
4. **P1-06** Расширение contract-тестов Playerok (обезличенные фикстуры ответов).
6. **P2-05** Остаточный аудит аналитики (свежесть кэша, отсутствие двойного подсчёта).

## Точка возобновления P1-02 (следующий шаг — подключение аккаунта)

Перенос `connect_*`/`_complete_login`/`_finish_connect`/`disconnect`/`accounts` требует
сначала вынести из `bot/service.py` в отдельный модуль (например `bot/login_flow.py`)
модульные помощники, на которые они ссылаются:

`_Login`, `LOGIN_TTL`, `CONNECT_WINDOW`, `CONNECT_MAX_FAILURES`, `_schedule_close`,
`_connect_error_reply`, `_log_connect_failure`, `_time`, `BOT_VERSION`.

Порядок: (1) перенести помощники с реэкспортом прежних имён, (2) прогнать
`tests/test_connect_flow.py`, `tests/test_otp_auth.py`, `tests/test_reauth.py`,
`tests/test_connections.py`, (3) только затем переносить 14 методов (326 строк) в
`bot/services/account_ops.py::AccountOpsMixin`, (4) полный `pytest` + `ci_checks all`.
Секреты и OTP в логи не попадают — это поведение зафиксировано тестами, его нельзя менять.

## Блокировки

1. **P0-08b** — 15 файлов `secret_store/*.secret` остаются в истории Git (`f3c7524`, `c382e95`).
   **Разрешение владельца получено (2026-12-20).** Осталось выполнить на стороне владельца:
   ротация ключа в production (`python -m tools.rotate_secret_key --apply`), перевыпуск
   сессий Playerok, затем `git filter-repo` и force-push `main` + веток. Агенту запрещён
   push в другие ветки и недоступен production-ключ. Runbook: `docs/SECRET_HISTORY_PURGE.md`.
2. **P1-08** — live smoke-test Playerok: нет тестового аккаунта; реальные мутации запрещены.
3. **P0-06 (branch protection)** — обязательные проверки для merge требуют админ-доступа
   к настройкам репозитория; workflow добавлен, правила защиты не менялись.

## Как продолжить

1. `git log --oneline -15`, `git status`, `docs/TECH_DEBT_BACKLOG.md`.
2. `python -m pytest -q` (нужен `pip install -r requirements-dev.txt`).
3. Взять первую задачу из «Следующие задачи», читать реализацию и тесты, фиксировать
   регрессионный тест до изменения поведения.
