# Резервные копии и восстановление

## Что резервируется

| Объект | Как | Куда |
|---|---|---|
| `assistant.db` (SQLite) | автоматически, `make_backup()` | `PA_BACKUP_DIR` (по умолчанию `backups/db`) |
| `secret_store/` (сессии/ключи плагинов) | вручную | отдельный носитель |
| `.env` (`PA_SECRET_ENCRYPTION_KEY`, `LICENSE_PEPPER`, токен) | вручную, менеджер паролей | отдельно от базы |

База без ключа шифрования бесполезна для восстановления доступа к Playerok, а ключ без
базы — тоже. Храните их раздельно.

## Автоматические копии

`main.py` периодически вызывает `core.backup.make_backup()`:

- копия создаётся онлайн-API SQLite (`src.backup(dst)`) — база остаётся консистентной;
- сначала пишется временный файл, проверяется `PRAGMA integrity_check`, затем публикуется
  атомарно (hard-link, на Android shared storage — exclusive lock + `os.replace`);
- старые копии сверх `PA_BACKUP_KEEP` (по умолчанию 14) удаляются;
- имена: `assistant-YYYYMMDDTHHMMSSZ.db`, права `0600`, каталог `0700`;
- если копия за ту же секунду уже существует, создание падает с понятной ошибкой и не
  перезаписывает файл.

## Ручная копия

```bash
python - <<'PY'
from pathlib import Path
from core.backup import make_backup
from database.engine import Database
print(make_backup(Database("assistant.db"), "backups/db", keep=14))
PY
cp -a secret_store backups/secret_store-$(date -u +%Y%m%dT%H%M%SZ)
```

`.env` и ключи копируйте только в защищённое место (не в Git, не в чат).

## Восстановление (проверенная процедура)

1. Остановите бота (`Ctrl+C`). Восстановление при запущенном боте блокируется instance lock.
2. Посмотрите доступные копии:

   ```bash
   python -m tools.restore_backup --list
   ```

3. Выполните восстановление:

   ```bash
   python -m tools.restore_backup --backup backups/db/assistant-20261220T090000Z.db
   ```

   Что делает команда:
   - проверяет копию: открывается, `integrity_check` = ok, есть `schema_migrations`;
   - проверяет, что бот не запущен;
   - сохраняет текущую базу как `assistant.db.pre-restore-<stamp>` (проверенную копию);
   - атомарно заменяет файл базы и удаляет устаревшие `-wal`/`-shm`;
   - повторно проверяет восстановленный файл.

4. Верните `secret_store/` и тот же `PA_SECRET_ENCRYPTION_KEY`, если меняли окружение.
5. Проверьте: `python tools/healthcheck.py` → `OK`, затем запустите бота и откройте `/status`.

Тот же сценарий покрыт автотестами `tests/test_restore_backup.py` (на временных базах) и
шагом `migrations` в CI, где проверяется, что копия открывается и содержит все версии миграций.

## Если восстановление не нужно, но база «странная»

```bash
python tools/healthcheck.py                                  # целостность и миграции
python -m pytest -q tests/test_migration_backup.py           # на копии, не на рабочей БД
```

## Ошибки и что делать

| Сообщение | Причина | Действие |
|---|---|---|
| «Другой экземпляр уже запущен» | бот работает | остановите бота и повторите |
| «не прошла PRAGMA integrity_check» | копия повреждена | выберите другую копию, проверьте носитель |
| «нет таблицы schema_migrations» | это не база бота | проверьте путь к файлу |
| «файл не является базой SQLite» | перепутан файл/архив | распакуйте `.db` из архива |
