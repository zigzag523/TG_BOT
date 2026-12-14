# Stage 138 — исправление fallback собственных карточек для obtaining

Дата: 2026-12-13

## Причина повторного предупреждения

Лог `source=obtaining_types_fallback_empty` означает:

1. основной вызов `games.obtaining_types(category_id)` вернул 403;
2. fallback не получил способов получения ни из собственных, ни из публичных карточек;
3. это не отдельный HTTP 403 от `get_my_items` — на предыдущем этапе собственный поиск вообще не запускался для установленного SDK.

В Stage 137 была допущена ошибка: адаптер искал `Account.get_my_items()`, которого нет в `PlayerokAPI 0.3.0`. Документированный интерфейс SDK — `Account.items.search(category_id=..., user_id=..., first=...)`. Поэтому собственные карточки пользователя фактически пропускались, и адаптер преждевременно переходил к публичному каталогу.

## Что изменено

- Для `PlayerokAPI 0.3.x` адаптер получает ID подключённого аккаунта через `Account.get_me()`.
- Собственные карточки категории ищутся через `Account.items.search(category_id=..., user_id=..., first=24)`.
- Если профиль карточки не содержит `obtaining_type`, адаптер читает её детали через `Account.items.get(item_id=...)`.
- Совместимость со старыми клиентами, предоставляющими `get_my_items()`, сохранена.
- Публичный fallback и обработка 403 не удалены.
- Добавлен тест, повторяющий сигнатуры `PlayerokAPI 0.3.0` и подтверждающий порядок вызовов `get_me → items.search → items.get`.

## Изменённые файлы

- `playerok/client.py`
- `tests/test_playerok_client.py`
- `STAGE138_UPDATE.md`
- `STAGE137_UPDATE.md` — добавлено уточнение о несовпадении метода с установленным SDK.

## Проверки

- `python -m unittest tests.test_playerok_client tests.test_miniapp_server` — 125 тестов, OK.
- `python -m compileall -q playerok bot/miniapp tests/test_playerok_client.py` — OK.

Live-доступ к Playerok аккаунту в этой среде отсутствует. Исправление подтверждено контрактными тестами SDK и не доказывает, что Playerok обязательно вернёт собственные карточки указанной категории. Если после обновления появится `obtaining_types_fallback_empty`, это будет означать, что уже выполненный поиск собственных карточек и публичный поиск действительно не дали образцов для восстановления.
