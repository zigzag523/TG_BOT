# PlayerOK API-ключи (`plk_`): миграция — spike-документ

Статус: **spike, не прод**. Текущий `main` по-прежнему использует `PlayerokAPI==0.3.0`, email/OTP и cookie-сессию. Документ фиксирует подтверждённое поведение целевой схемы, карту интеграций и план; production-код в этом spike не меняется.

## 1. Что подтверждено

- Playerok: до **31.01.2027** параллельно работают cookie/токен и API-ключ; **с 01.02.2027** боты на токене из браузера не работают, нужен API-ключ. Ключ начинается с `plk_`, показывается один раз, можно выбрать срок, активно до 5 ключей, отзывается в любой момент. Источник: сообщения Playerok и `playerok.com/api-keys`; в своём аккаунте нужно подтвердить, что доступ к ключам включён.
- `PlayerokAPI==0.3.0` **не поддерживает** API-ключ: в пакете нет `api_key`/`plk_`, `Account(token=...)`/cookie/OTP. Текущий проект на этом SDK.
- `PlayerokAPI==0.5.0` умеет `Account(api_key=...)` и работает через `https://public-api.playerok.com/v2/rest-api/public/...` с `Authorization: Bearer <key>`. В spike-пробе (ниже) подтверждено: `plk_` уходит Bearer на `/v2/rest-api/public/viewer`.
- 0.5.0 ещё принимает legacy-token с deprecation-warning (проверено в пробе), но это не долгосрочный план: площадка отключает cookie-вход.
- В проекте нет ни `plk_`, ни сценария API-ключа: вход `bot/services/account_ops.py` — email/OTP, `playerok/auth.py` — OTP/`auth_service`, `playerok/client.py` — `Account(token=...)` + cookie-сессия.

## 2. Проверка spike (без реального ключа)

Запуск в изолированном venv:

```bash
cd /opt/data/TG_BOT_PROJECT
uv venv /tmp/plk500-venv
uv pip install --python /tmp/plk500-venv/bin/python 'PlayerokAPI==0.5.0' httpx
/tmp/plk500-venv/bin/python tools/probe_playerok_api_key.py
```

Результат (фейковый ключ, `httpx.MockTransport`, без сети):

```text
PlayerokAPI 0.5.0
api_key:
  request: GET https://public-api.playerok.com/v2/rest-api/public/viewer
  auth:    Bearer plk_probe_01...
  OK   public API v2 host
  OK   v2 viewer path
  OK   Bearer credential
  OK   api_key accepted
legacy token (compatibility):
  request: GET https://public-api.playerok.com/v2/rest-api/public/viewer
  auth:    Bearer legacy_probe...
  OK   public API v2 host
  OK   v2 viewer path
  OK   Bearer credential
  OK   legacy token accepted

RESULT: 0.5.0 sends plk_ as Bearer to the public API v2 viewer endpoint.
RESULT: legacy token still accepted by 0.5.0 (deprecated, not a long-term plan).
```

Пробу можно повторять в CI spike-ветки; она не требует реального ключа и не ходит в сеть.

## 3. Карта интеграций

| Слой | Файл/место | Роль | Что нужно |
|---|---|---|---|
| Auth | `playerok/auth.py:258` `PlayerokOtpAuth`, `:83` `_pack_sdk_session` | email/OTP и упаковка cookie-сессии | Добавить `ApiKeyAuth`/`begin_api_key`; для API-ключа не упаковывать cookie, хранить ключ/ссылку в SecretStore; legacy-ветка оставить до cutoff |
| Клиент | `playerok/client.py:3191` `PlayerokClientFactory`, `:3197` `create`, `:3218` `Account(token=...)` | создание клиента | Ветка на envelope API-ключа → `Account(api_key=key, retries=0, rate_limit=None)`; legacy — как сейчас |
| Клиент | `playerok/client.py:544` `_refresh_session`, `:569` `_pack_sdk_session` | refresh/сохранение сессии | Для статического API-ключа refresh не нужен; 401 → `auth_failed`/rekey, без попытки «refresh» ключа. Для legacy сохранить поведение |
| Клиент | `playerok/client.py:37` `_GRAPHQL_URL`, `:970`/`:2791` прямой GraphQL | прямые запросы в обход SDK | Перейти на v2-эндпоинт/использовать SDK-методы; проверить, что 0.5.0 не требует иного заголовка/пути |
| Соединения | `core/connections.py:89` `add_connection`, `:132` credentials_ref, `:157` persist callback, `:267` `on_auth_error` | хранение/переиспользование секрета, статус | Добавить `auth_method` и метаданные ключа (fingerprint/даты) без самого ключа; 401 для API-ключа → `auth_failed`/нужна замена; legacy — как сейчас |
| UI Telegram | `bot/services/account_ops.py:151` `connect_begin`, `:211` `connect_input`, `:256` `_finish_connect`, `:335` `disconnect` | сценарий входа | Добавить пункт «API-ключ PlayerOK»; валидация через read-only `get_me`; сообщение о cutoff; замена/отзыв |
| UI Mini App | `bot/miniapp/server.py` + `static/js/screens/*` | подключение/статус | Повторить паттерн plugin-ключей (`/api/plugins/...`), но для аккаунта PlayerOK; initData/Origin/лимиты уже есть |
| БД | `playerok_connections` (`credentials_ref`, статус) | ссылка на секрет | Добавить `auth_method`, `key_fingerprint`, `last_verified_at`, `key_expires_at` (если известен); сам ключ только в SecretStore. Миграция + backup/restore |
| Доки/конфиг | `README.md`, `docs/SETUP.md`, `docs/SECRETS.md`, `.env.example` | инструкции | Явно: ключ аккаунта — per-user в SecretStore, не в общем `.env`; plugin-ключи не смешивать; cutoff/rollout |

## 4. Целевая схема

1. **Credential-тип.** В SecretStore — envelope вида `{"__playerok_api_key_v1__": 1, "key": "plk_..."}` (или эквивалент с маркером). В БД — ссылка + метаданные: `auth_method='api_key'`, `key_fingerprint=sha256(key)[:12]`, `last_verified_at`, опционально срок. Сам ключ не попадает в SQL/логи/ответы API.
2. **Валидация перед сохранением.** Создать временный секрет → `Account(api_key=...)` → `get_me()`/whoami. При успехе сохранить ссылку и метаданные; при ошибке удалить временный секрет и показать безопасный код (invalid/expired/revoked/rate-limited), без ключа. Проверка на чтение, без мутаций.
3. **Фабрика клиента.** Если envelope — API-ключ: `Account(api_key=key, retries=0, rate_limit=None)`; общий `ApiGate`/pacing/retry для чтений сохранить. Для мутаций текущая политика (без автоматического повтора) остаётся; 401/403 — состояние `auth_failed`/`revoked`, запрос замены ключа. Для legacy — существующий OTP/cookie-путь до cutoff.
4. **Замена/ротация.** Пользователь может ввести новый ключ: валидация → атомарная замена ссылки → удаление старого секрета (если успех) → `last_verified_at`. При смене ключа listener/воркер должны переподключиться на новой ссылке; проверять, что старая сессия/ключ не используется параллельно.
5. **Dual path/rollout.** Новые и обновлённые подключения — API-ключ; существующие оставить legacy до 2027-01-31. В UI показать cutoff и не дать «забыть» перейти. После 2027-02-01 legacy заблокировать/требовать переключение; добавить тест, что старый путь больше не принимается (или явно поддержан в переходный период).
6. **Listener/воркер.** Тот же factory/secret reference; при смене ключа пересоздать клиент и подписку; проверить восстановление после рестарта, отсутствие дублей событий и работу с новым ключом. Если API-ключ не поддерживает WebSocket/наблюдение на полном партии — это блокер для spike, нужно решение (polling fallback/частичная функциональность).
7. **Mini App/Telegram.** Добавить ввод ключа в существующем auth-flow: маскирование, кнопка проверки, статус «последняя проверка», ошибки. Использовать существующие `initData`/Origin/лимиты; не логировать тело запроса.

## 5. Тесты

**Fake/transport:**

- `api_key` → Bearer, v2 host/path; legacy token → Bearer/v2 (если оставляем dual path).
- invalid/expired/revoked/401/403/429/5xx/timeout/partial JSON; без ключа в логах/URL/ошибках; маскирование.
- per-user isolation и ownership SecretStore; подмена ссылки не даёт доступ к чужому ключу.
- миграция/backup/restore; listener/воркер рестарт; замена ключа; legacy после cutoff (если решим блокировать).
- contract-тесты 0.5.0 для методов, которые реально использует бот (viewer/balance, catalog/obtaining types, items, deals, chats, transactions, отправка/подтверждение, если применимо); сравнение полей/кодов ошибок с 0.3.0.

**Live smoke (на тестовом аккаунте/ключе):**

- read-only: profile/balance, catalog/obtaining types, own items, deals/chats (если доступно), transactions (если есть).
- один черновик/проверка публикации/подтверждения на безобидном товаре; повтор/сетевой сбой без дубля.
- WebSocket/listener, если используется; rate limits/429; поведение при отзыве ключа.
- затем canary: один аккаунт → владелец → небольшая группа; мониторинг `auth_failed`/401/403/ошибок; откат.

## 6. Риски и открытые вопросы

- 0.5.0 — тоже неофициальная/alpha-библиотека; API-ключ даёт полный доступ, показывается один раз, лимит 5 ключей, сроки. Нужно проверять provenance/хэш и фиксировать версию.
- Поддерживает ли API-ключ WebSocket/listener на полном партии? Нужен live-probe; если нет — polling fallback или ограничение.
- Покрывает ли 0.5.0 все текущие методы/поля (transactions, catalog, obtaining types, Excel/импорт, массовые операции)? Нужен contract-diff и smoke.
- Прямые GraphQL-вызовы в адаптере (`_GRAPHQL_URL`) и возможные различия v2; обновить/убрать.
- Rate limits/quotas API-ключей; поведение 429/`Retry-After`; не увеличивать нагрузку при миграции.
- Доступ к API-ключам может быть не включён в аккаунте (страница не открывается) — тогда поддержка Playerok; cookie-путь до 31.01.
- Legacy OTP/cookie в 0.5.0: probe показывает совместимость, но после cutoff это ненадёжно; план отключения.
- Rollback: старый ключ/сессия, если ещё валидны; иначе предыдущая сборка + ручное переподключение.

## 7. Что нужно от пользователя для следующего шага

- Тестовый аккаунт/ключ (не в чат: безопасный ввод/SecretStore) или разрешение на read-only smoke на существующем аккаунте; подтвердить, что `playerok.com/api-keys` открывается и ключ можно выпустить.
- Предпочтение по rollout: сначала 1 тестовый аккаунт, затем владелец, затем небольшая группа; допустим ли legacy до 31.01.
- Ответ, нужен ли WebSocket/listener в миграции или можно polling fallback.

## 8. Что уже сделано в этой ветке

- `tools/probe_playerok_api_key.py` — изолированная проверка 0.5.0 (Bearer/v2, legacy-совместимость) без сети и реального ключа.
- Этот документ — карта интеграций и план; production-код/`requirements.txt` не изменены.
- Следующий артефакт: live-contract smoke на тестовом аккаунте + реализация factory/auth/UI на отдельной ветке, затем canary.