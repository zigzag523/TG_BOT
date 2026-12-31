# TG_BOT · Принятие staging и блокеры релиза · 31.12.2026

## Проверенный снимок (10:33, Bishkek)

- [Staging #25](https://github.com/zigzag523/TG_BOT/pull/25), ветка
  `fix/seller-ui-polish`, commit `22eeb3169d5ded48057e372f45f21b14bafbf3c0`,
  tree `5228ff4f628f3a3014a24599f647402c2419684e`. `main` на
  `88eb486ecf1bdc632a54a5bd48f65732cd6bc454`, **не слит**.
- 48 интегрированных PR (включая вложенные), **35 из 44** предметных задач
  имеют ограниченный проверенный локальный срез; это не 35 полных реализаций.
  Семь отдельных исследовательских задач остаются отдельными. Перечень в
  [#26](https://github.com/zigzag523/TG_BOT/issues/26) и обмен [#43](https://github.com/zigzag523/TG_BOT/issues/43).
- Последний [CI](https://github.com/zigzag523/TG_BOT/actions/runs/52901015689):
  Python 3.11 и 3.12, в обоих логах 1720 passed / 665 subtests passed; локально
  90 JS-тестов, 6 проверок (синтаксис, импорты, границы архитектуры, секреты,
  JS, 62 миграции и backup/restore). Полный локальный запуск завершился с кодом 0;
  точное число тестов взято из hosted CI. Не проверены реальные операции площадки
  и Android/Telegram WebView на устройстве владельца.

## P0: обязательное «нет» перед релизом

До закрытия этих требований staging не является готовой production-версией.
Не выполнять live smoke на чужих ключах, не активировать торговые операции и не
сливать main до отдельно согласованной приёмки владельцем.

| Блокер | Проверенный факт и минимальное требование | Доказательства и граница |
|---|---|---|
| #27 API и hosted-ключи | SDK 0.6.1 и офлайн-тесты не доказывают коммерческую модель хранения ключей. Не принимать чужой ключ до проверки условий; раздельно marked actual / conditional / prohibited | [Матрица](../PLK_COMPATIBILITY.md), [#27](https://github.com/zigzag523/TG_BOT/issues/27); только отдельный авторизованный собственный тест |
| #28 запрещённые карточки | Adapter уже отказывает create/recreate/remove без I/O. Legacy scheduler/recreate recovery, rule и прямые Excel/individual/Telegram/HTTP подтверждения блокируются до внешних записей, jobs и claims; прежние pending/unknown evidence сохраняются для ручной сверки. Локальный preview без исполнимого токена и редактирование существующих карточек отдельно. Проверять точный offline gate и условия площадки; не выдавать mock за авторизацию | [#28](https://github.com/zigzag523/TG_BOT/issues/28#issuecomment-8243781674); lawful relist и локальные черновики отдельно |
| #29/#31 автовыдача и scope | В первом локальном срезе новые handle события требуют свежий grant, исходный account/ref и точный verified cache client до reserve/claim/transport; повторные pending/failed не захватываются. Миграция 064 хранит исходный account/ref/actor для новых строк, legacy без proof не переотправляются и не считаются подтверждением доставки; никакой подстановки текущего магазина. Потребители auto-confirm теперь требуют актуальный durable receipt для PAID, старые общие markers не доказывают выдачу; чтение SENT проверяет привязку до/после ответа и в транзакции сохранения. Внешние провайдеры/сервисные лицензии без такого доказательства остаются на ручном разборе; реальный статусный переход не разрешён. | [RED #29](https://github.com/zigzag523/TG_BOT/issues/29#issuecomment-8243851650), [design](https://github.com/zigzag523/TG_BOT/issues/29#issuecomment-8243723531); unknown outcome не повторять |
| #39/#51 деньги и keepInSale | Синтетическое согласие 25, адаптер перечитал 55 и передал mock promote без cap. Локальный срез блокирует paid routes/service/adapter до jobs/claim/writes, включая replay; тарифы только справочные. Второй локальный срез блокирует keepInSale и непроверенный paid publish; условный EXPIRED relist только при raw keepInSale=false и уникальном DEFAULT с явной ценой 0, повторная проверка перед единственной записью. Реальная авторизация и атомарная граница суммы/валюты ещё не доказаны. | [RED #39](https://github.com/zigzag523/TG_BOT/issues/39#issuecomment-8243919685); отдельно free/relist, никакого авто keepInSale |
| #45/#49 timestamp provenance | DTO не сохраняет явный paid_at. В локальном срезе исправлены новый ingest и персональный ответ после оплаты: только явное timezone-aware paid_at, без completed_at. Миграция 065 сохраняет даты, сбрасывает неподтверждённые legacy flags и требует явный источник для новых наблюдений/метрик. Реальный источник paid_at в API остаётся unverified/P0. | [#45](https://github.com/zigzag523/TG_BOT/issues/45#issuecomment-8243761953), [#49](https://github.com/zigzag523/TG_BOT/issues/49); actual payment semantics не подтверждены |
| #44 команда | Общий выбор магазина и управление подключениями ограничены владельцем до появления store grants; scope.bind не разрешение. Exact accepted actor+membership version+store+capability, per-actor selection, revoke denies; owner unaffected, не расширять legacy разрешения | [#44](https://github.com/zigzag523/TG_BOT/issues/44#issuecomment-8243893212) |
| #31/#63/#64/#65 склад | История проверяет account/ref/fingerprint, а не срок, себестоимость, соответствие варианта. Общая подтверждённая batch metadata, legacy unknown, expiry/compatibility recheck, immutable consumption cost; #29 до транспортных изменений | [#63](https://github.com/zigzag523/TG_BOT/issues/63#issuecomment-8243905475), [#64](https://github.com/zigzag523/TG_BOT/issues/64), [#65](https://github.com/zigzag523/TG_BOT/issues/65) |

#56 chat handoff и response SLA требуют общих durable cases/claim/CAS and
staff grants; first-page #32 не доказывает response actor/time. #77 deep-link
требует подтверждённый signed launch и непрозрачную ссылку с повторным
authorize. #62 полная privacy/retention/offboarding-политика остаётся
исследованием; #59 предоставляет только ограниченную локальную копию
нечувствительных direct RUB defaults владельца.

## Готовые ожидаемые RED-пробы (до исправлений)

[Изолированный файл fixtures/p0_release_regressions.py](fixtures/p0_release_regressions.py)
содержит девять уже воспроизведённых проверок, чтобы не расходовать вычисления
на повторный поиск неисправности. Запускать **явно, офлайн** на зафиксированном
снимке; стандартный `pytest -q` его не собирает, поскольку имя файла намеренно
не совпадает с шаблоном тестов. В рабочий набор тестов переносить соответствующие
проверки вместе с исправлением и только в зелёном состоянии.

```sh
PA_MOCK_MODE=1 PYTHONPATH=. python -m pytest -q docs/audits/fixtures/p0_release_regressions.py --tb=short
```

Проверено на `22eeb316`: **9/9 ожидаемых RED по assertion, 2.25 с локально**,
без серверных запросов. Это не случайные сбои тестовой среды:

- #29: отзыв права и замена аккаунта во время чтения (2) — fake send=1 вместо 0;
- #39/#51: смена котировки 25→55 (1), произвольный платный publish/keepInSale (2),
  два HTTP confirm route даже при fake replay успешного job (2) — ожидаемый
  ноль опасных вызовов, фактически mock вызван;
- #45: `completed_at` без явного paid_at (1) ошибочно признан verified;
- #44: оператор без явного store grant (1) меняет выбор владельца.

Это отдельный ориентир для маленьких исправлений. Он не доказывает текущую
доступность настоящих API и не претендует на полный охват гонок/релиза.

## Offline acceptance после исправления P0

На отдельном чистом рабочем дереве stage, без production `.env`, ключей,
внешнего Telegram/Playerok клиента или настоящей базы:

```sh
# На проверенном коммите, в изолированном виртуальном окружении:
python -m pip install -r requirements-dev.txt
PA_MOCK_MODE=1 python -m tools.ci_checks all
PA_MOCK_MODE=1 python -m pytest -q --tb=short
node --test tests/js/*.test.mjs
```

Проверять именно tree/commit, а не только имя ветки. Все migrations на новом и
заполненном SQLite, восстановление backup/restore, worker thread offload,
unknown write recovery, tenant/account/actor isolation, вызовы API только
посредством портов, bounded pagination, read-only unknown/partial semantics.
Регрессия должна не допустить фактического вызова запрещённого fake transport,
а не просто подавить UI; не ослаблять тест ради зелёного CI.

## Отдельная приёмка на устройстве владельца (после P0)

1. На копии staging, отдельном тестовом SQLite и mock-режиме, без реальных
   seller/Telegram credential: чистый запуск в Termux, восстановление после
   перезапуска, Mini App в Android WebView/проверка клавиатуры, узкого экрана,
   слабой сети, выключенных функций и отсутствующих данных. Проверить навигацию
   и выбранный магазин/role state, скрытые секреты, пустые/частичные ответы.
2. Отдельно подтвердить, что новая БД/пополненная копия успешно мигрирует,
   и что rollback deployment не возвращает запрещённые writes/слабые scope
   assumptions. Не обновлять боевую БД до согласованной backup/restore.
3. Только после подтверждённой модели API-ключа и отдельного разрешения на
   собственный тестовый аккаунт — авторизованный read-only перечень #27;
   реальные изменения товаров, сделок, баланса, покупка продвижения, сообщения
   и выдача требуют отдельного разрешения. Не принимать чужой ключ.
4. Владелец определяет acceptance и решение main/deploy. Не путать прошедшие
   synthetic tests с проверкой реальной бизнес-операции или прав площадки.
