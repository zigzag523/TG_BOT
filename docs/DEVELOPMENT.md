# Разработка: новая функция и новый метод Playerok API

## Границы

```
Telegram handler  →  BotService  →  modules/*  →  playerok/ports.py
                                 ↘  database/UserScope
```

- Бизнес-логика не пишется в `bot/handlers/*`: обработчик разбирает ввод, вызывает метод
  `BotService` и показывает `Reply`.
- Крупные области уже вынесены в application services (`bot/services/*`): Excel,
  Buyer CRM и чаты, аналитика, каталог, карточка и диалог карточки. Новая область
  добавляется отдельным mixin-модулем, `BotService` наследует его; нейтральные типы
  (`Reply`, `DialogState`, `safe_metric_int`, `CANCEL_BUTTONS`) живут в `bot/replies.py`,
  `bot/dialog_state.py`, `bot/safe_value.py`, чтобы не было циклических импортов.
- Модуль получает `UserContext` (не `telegram_id`) и клиент только как порт.
- Доступ проверяется на сервере: `PermissionService.authorize(telegram_id, Feature.X)`.
  `allows()` — только для отрисовки меню.
- Данные пользователя читаются через `ctx.scope` (`UserScope`), не через прямые SQL.

## Порядок добавления функции

1. Определите `Feature` в `core/permissions.py` и тариф в `DEFAULT_FEATURES_BY_PLAN`
   (`database/models.py`). Набор тарифов обязан оставаться вложенным START ≤ PRO ≤ ULTRA.
2. Реализуйте бизнес-логику в `modules/` (без aiogram и без конкретного PlayerokClient).
3. Добавьте метод в `BotService` (`bot/service.py`): сначала `authorize()`, затем работа
   через `ctx.scope` и порт-клиент, затем `ctx.scope.log(...)` для журнала операций.
4. Добавьте тонкий обработчик в `bot/handlers/` и, если нужно, экран Mini App.
5. Напишите тесты: успешный сценарий, отказ доступа, чужой пользователь/аккаунт, ошибки API.
6. Проверьте: `python -m pytest -q && python -m tools.ci_checks all`.

## Новый метод Playerok API

1. **Protocol** — добавьте сигнатуру в `playerok/ports.py` (`PlayerokReadPort` для чтения,
   `PlayerokWritePort` для изменений).
2. **Client** — реализуйте в `playerok/client.py` через `self._api_call(...)`:
   - чтения: допустимы ограниченные повторы (`_read_retry_attempts`), обработка 401/403/429/5xx;
   - мутации: ровно одна попытка (`retry_on_rate_limit=False`), иначе возможен дубль;
   - перевод ошибок: `ClientAuthError`, `ClientForbidden`, `ClientRateLimited`,
     `ClientTransientError`, `ClientValidationError`, `ClientNotSent`;
   - возвращайте стабильный dict, не отдавайте сырые объекты SDK и не выводите реквизиты/секреты.
3. **Mock** — реализуйте тот же метод в `playerok/mock.py` (демо-режим обязан работать).
   `tools.ci_checks architecture` падает, если mock не реализует метод порта.
4. **Тесты** — маппинг полей, отсутствующие/`null` значения, каждая ошибка, пагинация,
   отсутствие повторов для мутаций (`tests/test_playerok_client.py`).
5. **Документация** — если метод меняет поведение пользователя, обновите `docs/TECH_DEBT_BACKLOG.md`
   и при необходимости `docs/ARCHITECTURE.md`.

Ограничения:

- не обходите серверные запреты Playerok (403 не маскируется и не «лечится» приватными вызовами);
- отсутствующее поле не превращается в ноль;
- нельзя автоматически повторять торговые мутации с неизвестным результатом — сначала
  сверьте фактическое состояние карточки/сделки.

## База данных

- Схема меняется **только** новой миграцией `database/migrations/NNN_name.sql`.
- Новые пользовательские запросы — методы `UserScope` с `user_id` в SQL.
- Время — `ctx.scope.now_iso()` / `repository.iso()` (UTC ISO-8601).
- Деньги — `Decimal`, отсутствие значения — `None`.

## Стиль

- Python 3.11+, type hints, `from __future__ import annotations`.
- Ошибки пользователю — по-русски и без внутренних деталей; технические коды — в журнал.
- Секреты никогда не попадают в строки ответа, логи и тесты.
- Комментарий нужен там, где объясняет причину (почему так, а не что делает код).
