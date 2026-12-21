# Тестирование

## Локальный запуск

```bash
pip install -r requirements-dev.txt
python -m pytest -q                     # ~2 минуты, 1000+ тестов
python -m pytest -q tests/test_excel.py -k dimension    # целевой набор при разработке
```

Тесты используют стандартный `unittest` (в том числе `IsolatedAsyncioTestCase`);
`tests/base.py` создаёт временную базу, применяет миграции и регистрирует пользователей
`OWNER`, `A`, `B`. Файлы `*_stageNN.py` — исторические наборы, они актуальны и поддерживаются.

## Проверки CI

```bash
python -m tools.ci_checks all
```

| Проверка | Что делает |
|---|---|
| `syntax` | компилирует все Python-файлы (`compile`) |
| `imports` | импортирует каждый модуль (`bot`, `core`, `database`, `modules`, `playerok`, `tools`, `main`) |
| `architecture` | запрещает ORM, прямые импорты Playerok из `modules/`, `database`/`playerok`/`modules` из `bot/handlers/`, `bot` из `core/`; SQL в `UserScope` должен быть литералом с `user_id`; mock обязан реализовать порты |
| `secrets` | нет отслеживаемых `.env`/`*.secret`/`*.db`/`*.session`/ключей и строк, похожих на токены |
| `js` | `node --check` для каждого JS-файла Mini App |
| `migrations` | пустая БД, повторный migrate, integrity, foreign keys, пошаговое применение, backup/restore |

`.github/workflows/ci.yml` запускает это плюс `pytest` на Python 3.11 и 3.12, `node --check`
в отдельном job и установку `requirements.txt` на чистой среде.

## Уровни проверок Playerok

Важно не выдавать один уровень за другой:

| Уровень | Что проверяет | Где |
|---|---|---|
| unit | логика без сети: парсинг, статусы, правила | `tests/test_*` |
| mock | адаптер и модули против `playerok/mock.py` | `tests/test_mock_playerok.py` |
| contract | формы ответов/ошибок адаптера и соответствие портам | `tests/test_playerok_client.py`, `tests/test_ports_contract.py` |
| integration | БД + сервис + фейковый клиент | `tests/test_miniapp_*`, `tests/test_bot_service.py` |
| live smoke | реальный аккаунт Playerok | `python -m tools.diagnose_playerok_live` (read-only, вручную) |

`tests/test_diagnose_playerok_live.py` проверяет только конфигурационную часть скрипта.
Зелёный набор тестов **не** означает, что функция проверена на реальном Playerok.

## Что добавлять к каждому исправлению

1. Регрессионный тест на исходный дефект (падал бы до исправления).
2. Тест на граничный случай безопасности (чужой пользователь, чужой аккаунт, пустое значение).
3. Для нового метода Playerok — тест адаптера на маппинг полей и ошибок + реализация в mock.

## Полезные команды

```bash
python tools/healthcheck.py                                  # здоровье базы
python -m tools.ci_checks js                                  # синтаксис всех модулей Mini App
python -m pytest -q tests/test_restore_backup.py             # восстановление на копиях
python -m pytest -q tests/test_miniapp_jobs_store.py         # устойчивость заданий
```
