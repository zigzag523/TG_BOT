# Stage 137 — получение способов категории при HTTP 403

Дата: 2026-12-13

## Причина

Mini App обращался к `/api/listing-catalog/categories/{category_id}/obtaining`. Playerok отклонял `games.obtaining_types()` с HTTP 403. Прежний адаптер пытался восстановить варианты только по публичным карточкам. Если публичный поиск или чтение карточек также недоступны (либо в категории нет примеров), наружу уходил общий 403 без указания этапа отказа.

HTTP 403 не означает неисправность Mini App или подписки и не должен обходиться повторением того же запрещённого вызова.

## Что изменено

- После 403 у `games.obtaining_types()` первым резервным источником стал список собственных карточек продавца через документированный интерфейс SDK `get_my_items(category_id=..., count=24)`.
- Для собственных карточек читается `get_item(id=...)`; варианты получения собираются из поля `obtaining_type`.
- Если собственные карточки не дали результата, остаётся прежний fallback на публичные карточки категории (`items.search` + `items.get`).
- Принимаются только карточки с совпадающим `category_id`, когда API вернул категорию в объекте карточки.
- Не найденные или недоступные варианты не подменяются догадками. Если источники не помогли, Mini App возвращает отдельный `playerok_obtaining_types_forbidden` с понятным объяснением.
- `ClientForbidden` содержит безопасный `source`-код; лог Mini App записывает только endpoint и код источника, без ID карточек, тела запроса, cookies или других секретов.

## Изменённые файлы

- `core/connections.py`
- `playerok/client.py`
- `bot/miniapp/server.py`
- `tests/test_playerok_client.py`
- `tests/test_miniapp_server.py`
- `docs/PLAYEROK_API_030_INTEGRATION.md`
- `docs/STAGE136_ROADMAP_AUDIT.md`

## Проверки

- `python -m unittest tests.test_playerok_client tests.test_miniapp_server -q` — 124 теста, OK.
- `python -m compileall -q core playerok bot/miniapp` — OK.
- `node --check bot/miniapp/static/app.js` — OK.

Тесты используют fake SDK. Live-доступность `get_my_items`, `get_item` и публичного fallback на аккаунте пользователя не подтверждена; после установки сборки нужно повторить выбор категории и посмотреть `source` в журнале, если Playerok снова вернёт 403.

## Уточнение по Stage 138

Впоследствии обнаружено, что `get_my_items()` не входит в установленный `PlayerokAPI 0.3.0`. Поэтому описанный выше путь собственных карточек фактически не срабатывал для этой версии SDK. Исправление: использовать `Account.get_me()` + `Account.items.search(category_id=..., user_id=...)`, а детали читать через `Account.items.get(item_id=...)`. Подробности и тесты — в `STAGE138_UPDATE.md`.
