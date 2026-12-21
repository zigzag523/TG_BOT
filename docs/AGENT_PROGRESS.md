# Контрольная точка работ (AGENT_PROGRESS)

Обновляется после каждой завершённой задачи. Если контекст потерян — продолжать с
«Следующая задача», не переделывая завершённое.

## Текущее состояние

| Поле | Значение |
|---|---|
| Исполнитель | Arena Agent |
| Ветка | `arena/55e0738f-tg-bot` (от `main` @ `c382e95`) |
| Последний этап | P0 закрыт (P0-08a DONE, P0-08b за владельцем); P1-01/P1-02/P1-03/P1-04/P1-05/P1-06/P1-09 закрыты; P2-02/P2-04/P2-05/P2-10 закрыты |
| Статус CI | зелёный run `50638808349` — 4/4 job (`Mini App JavaScript` 16 s, `pytest 3.12` 2 m19 s, `pytest 3.11` 3 m30 s, `package` 18 s) на коммите `5da06b6`; PR-проверка `50638490489` — success |
| HEAD | `a17d2d3` (все изменения запушены в `origin/arena/55e0738f-tg-bot`) |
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
22. **P1-02 (шаг 9)** Подключение аккаунта Playerok (14 методов, 326 строк) вынесено в
    `bot/services/account_ops.py::AccountOpsMixin`; login-flow — `bot/login_flow.py`
    (`LoginState`, `LOGIN_TTL`, `CONNECT_WINDOW`, `CONNECT_MAX_FAILURES`, `OTP_SEND_MAX`),
    безопасная диагностика — `bot/safe_errors.py`, версия — `bot/version.py`.
    Журнал остался в канале `bot.service` (на него опирается `tests/test_diagnostics.py`).
    `service.py` 6 222 → 5 823 строки (−44 % от исходных 10 404).
23. **P1-02 (шаг 10)** Уведомления, автоматизации, дайджест и обратная связь (17 методов,
    493 строки + `NOTIFY_KINDS`/`NOTIFY_LABELS`/`NOTIFY_NEXT`) вынесены в
    `bot/services/notification_ops.py::NotificationOpsMixin`; `service.py` 5 823 → 5 310 строк
    (−49 % от исходных 10 404).
24. **P1-02 (шаг 11)** Карточки товаров (25 методов, 1 015 строк) и лимиты площадки
    (`ITEMS_PAGE`, `ITEMS_MAX_PAGE`, `ITEM_STATUS_RE`, `BULK_DESC_MAX`, `_DESC_MODES`,
    `BULK_DESC_HELP`) вынесены в `bot/services/item_ops.py::ItemOpsMixin`; форматирование
    денег/времени — `bot/formatting.py`. `service.py` 5 310 → 4 425 строк (−57 %).
25. **P1-02 (шаг 12, завершение)** Конкуренты и авторепрайсинг (20 методов) вынесены в
    `bot/services/competitor_ops.py::CompetitorOpsMixin`; `exact_positive_price` — в
    `bot/safe_value.py`. Итог P1-02: 12 application services, `service.py` 10 404 → 3 638 строк
    (−65 %), публичный API не изменён.
26. **P1-04** Module Registry проверяет себя при создании: уникальные ключи и функции,
    тариф модуля обязан совпадать с `FEATURE_MIN_PLAN`; добавлены `by_feature()` и
    `available(ctx)` (фильтр для меню, не авторизация). `tests/test_module_registry.py`.
27. **P1-06** Contract-тесты Playerok на обезличенных фикстурах (`tests/fixtures/playerok/`):
    баланс (отсутствующий `frozen` ≠ 0, явный ноль = 0, псевдонимы полей, приоритет raw),
    сделки (сумма из `transaction`, а не текущая цена карточки; `refund_at` у ROLLED_BACK),
    карточки (счётчики, дата одобрения в UTC, неизвестный статус не угадывается),
    obtaining types, ошибки 401/403/400/409/422/429/5xx/сеть. Мета-тесты: каждый метод порта
    есть в client и mock и упомянут в тестах. `409` теперь `ClientValidationError`
    (конфликт состояния не повторяется автоматически). Плюс стабилизирован флейки
    `tests/test_listener.py` (ожидание самого уведомления вместо статуса).
28. **P1-03** `database/repository.py` разделён по предметным областям: 16 `Scope*Mixin`
    (`scope_deals`, `scope_catalog`, `scope_connections`, `scope_operations`, `scope_recovery`, …),
    5 `Repository*Mixin` (`system_users`, `owner_panel`, `delivery_queue`, `account_settings`,
    `plugins`) и `support.py` (константы, исключения, `iso`/`parse_iso`/`redact`/`account_label`).
    `repository.py` 3 618 → **150 строк**; SQL в нём не осталось, публичный API реэкспортирован.
    `tests/test_repository_split.py` (8 тестов) фиксирует границы; `test_data_isolation` и
    `tools.ci_checks architecture` теперь сканируют все `scope_*.py`.
29. **P1-05 / P2-10** `bot/miniapp/static/app.js` (3 717 строк) разделён на ES-модули:
    `app.js` (70 строк — `navigate`, `bootstrap`, регистрация повторов, обвязка событий),
    `js/core.js` (состояние, API-клиент, форматирование, тосты, навигация) и 12 файлов
    `js/screens/*` (`home`, `items`, `crm`, `operations`, `analytics`, `tools`, `wallet`,
    `delivery`, `competitors`, `plugins`, `providers`, `account`). Ядро не импортирует экраны:
    повтор ошибки идёт через `registerRetry(view, fn)`, `pollJob` обновляет экран операций через
    тот же реестр. `index.html` грузит `app.js` как `type="module"` (`v=138`), `static/package.json`
    даёт `type=module` для браузера и `node --check`. Эквивалентность проверена пословной сверкой
    токенов (54 433 совпали), `tests/test_miniapp_modules.py` (7 тестов) проверяет граф импортов,
    размеры модулей, загрузку в Node с заглушкой DOM/Telegram и отрисовку всех 11 экранов
    на заглушке (сценарий P2-10).
30. **P1-05 (фикс)** Тест «вызов без объявления или импорта» нашёл два дефекта, появившихся при
    разделении: `bindConnectionSwitch()` вызывал `bootstrap()`, `bindQuickNav()` — `navigate()`,
    а обе функции остались в точке входа. Ядро теперь вызывает их через реестр действий
    `registerAppAction()`/`runAppAction()` — без циклического импорта.
31. **P2-05** Свежесть кэша аналитики: `item_metric_summary` отдаёт `collected_at`;
    `miniapp_seller_intelligence` — `metrics_collected_at`/`metrics_age_seconds`/`metrics_stale`;
    снимок кошелька хранит `cached_at`, а stale-ответ сообщает `cache_age_seconds` и возраст
    в предупреждении (неизвестное время — `None`, не ноль). Mini App показывает, что каталог
    взят из локального снимка (и его возраст) и когда собрана контрольная точка метрик.
    `tests/test_analytics_freshness.py` (10 тестов): устаревший и «будущий» снимок не подменяют
    живой ответ, свежий не ходит в Playerok, повторный расчёт не дублирует снимок,
    история не суммируется.

## Результаты последних проверок

| Проверка | Результат |
|---|---|
| `python -m pytest -q` | 1204 passed, 371 subtests (включая корневой `test_sales_stats.py`) |
| `python -m tools.ci_checks all` | OK (syntax/imports/architecture/secrets/js/migrations) |
| Миграции | 46 файлов, применяются на пустой БД, пошагово и повторно; backup/restore OK |
| CI | run `50628813181` — success (все job's) |

## Следующие задачи (по приоритету)

Открытых задач миссии нет. Всё, что осталось по бэклогу, — внешние блокировки, которые закрывает
владелец: P0-08b (force-push после `git filter-repo`, production-ключ, перевыпуск сессий),
P1-08 (live smoke-test реального аккаунта Playerok) и branch protection (админ-доступ GitHub).

## Выполненный рецепт переноса login-flow (шаг 9 P1-02)

Помощники вынесены **до** методов, прежние имена сохранены алиасами в `bot/service.py`:
`_Login` → `bot.login_flow.LoginState`, `LOGIN_TTL`/`CONNECT_WINDOW`/`CONNECT_MAX_FAILURES`/
`OTP_SEND_MAX` → `bot/login_flow.py`, `_schedule_close` → `schedule_close`,
`_safe_traceback`/`_safe_error_detail`/`_otp_reason`/`_connect_error_reply`/
`_log_connect_failure` → `bot/safe_errors.py`, `BOT_VERSION` → `bot/version.py`.

Ловушки, которые уже пойманы тестами:
- `tests/test_diagnostics.py` слушает канал `bot.service` → вынесенные сервисы логируют
  через `logging.getLogger("bot.service")`, иначе шаги подключения «пропадают» из логов;
- `@staticmethod`/`@dataclass`-декораторы при механическом переносе легко потерять
  (это уже ломало `_excel_parse_created_at` и `_Login`) — после любого переноса
  `python -m pyflakes bot/service.py bot/services/*.py` и полный `pytest` обязательны.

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
