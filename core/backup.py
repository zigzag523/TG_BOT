"""Плановые резервные копии базы с ротацией. Секреты (secret_store, .env) копируются отдельно вручную."""
from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from database.engine import Database
from core.restore_quarantine import (assert_unquarantined, file_digest, mark_staged_restore, marker_path,
                                     rollback_source, sync_directory)

PREFIX = "assistant-"


def make_backup(db: Database, directory: Path | str, keep: int = 14,
                clock=lambda: datetime.now(timezone.utc)) -> Path:
    """Создаёт копию, проверяет её целостность и удаляет старые сверх `keep`."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    stamp = clock().strftime("%Y%m%dT%H%M%SZ")
    dest = directory / f"{PREFIX}{stamp}.db"
    if dest.exists():
        raise FileExistsError(f"Резервная копия уже существует: {dest}")

    # Если свободного места мало, освобождаем его за счёт самых старых копий;
    # при неудачном бэкапе остальные копии не удаляем заранее.
    existing = sorted(directory.glob(f"{PREFIX}*.db"))
    try:
        needed = Path(str(db.path)).stat().st_size
    except OSError:
        needed = 0
    wal = Path(str(db.path) + "-wal")
    try:
        needed += wal.stat().st_size
    except OSError:
        pass
    try:
        free = shutil.disk_usage(directory).free
    except OSError:
        free = None
    required = int(needed * 1.2)
    if free is not None and needed:
        available = free + sum((path.stat().st_size for path in existing
                                if path.exists()), 0)
        if available < required:
            raise RuntimeError(
                f"Недостаточно свободного места для резервной копии: нужно ~{required} байт, доступно {free}."
            )
        while free < required and existing:
            oldest = existing.pop(0)
            try:
                size = oldest.stat().st_size
                oldest.unlink(missing_ok=True)
                free += size
            except OSError:
                break
        if free < required:
            raise RuntimeError(
                f"Недостаточно свободного места для резервной копии: нужно ~{required} байт, доступно {free}."
            )

    # Не показываем частично записанный backup как готовый. Сначала создаём
    # временный файл в той же папке, проверяем SQLite, затем атомарно публикуем.
    fd, temp_name = tempfile.mkstemp(prefix=f".{PREFIX}{stamp}-", suffix=".tmp", dir=directory)
    os.close(fd)
    temp = Path(temp_name)
    temp.unlink(missing_ok=True)  # Database.backup ожидает, что целевого файла ещё нет.
    try:
        db.backup(temp)
        check = sqlite3.connect(str(temp))
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()
        finally:
            check.close()
        if not result or result[0] != "ok":
            raise RuntimeError("Резервная копия не прошла проверку целостности.")
        # hard-link publishes atomically without overwriting a same-second backup.
        # Android shared storage may not support hard-links, so fall back to an
        # exclusive lock + atomic replace on that filesystem.
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        link = getattr(os, "link", None)
        try:
            if link is None:
                raise AttributeError("os.link is unavailable on this platform")
            link(temp, dest)
        except (OSError, AttributeError) as error:
            unsupported = {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV}
            if hasattr(errno, "ENOTSUP"):
                unsupported.add(errno.ENOTSUP)
            if isinstance(error, OSError) and error.errno not in unsupported:
                raise
            # Termux/Android shared storage may not expose hard links.
            # Publish the already-validated temporary DB atomically instead.
            lock_path = directory / f".{dest.name}.lock"
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                if dest.exists():
                    raise FileExistsError(f"Резервная копия уже существует: {dest}")
                os.replace(temp, dest)
            finally:
                os.close(lock_fd)
                lock_path.unlink(missing_ok=True)
        else:
            temp.unlink(missing_ok=True)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise

    old = sorted(directory.glob(f"{PREFIX}*.db"))[:-max(1, keep)]
    for path in old:
        path.unlink(missing_ok=True)
    return dest


def _verify_backup(path: Path) -> None:
    """Резервная копия должна открываться, проходить integrity_check и содержать миграции."""
    if not path.is_file():
        raise FileNotFoundError(f"Резервная копия не найдена: {path}")
    conn = sqlite3.connect(str(path))
    try:
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()
            has_migrations = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
        except sqlite3.DatabaseError as error:
            raise RuntimeError(f"Файл не является базой SQLite ({type(error).__name__}).") from None
        if not result or result[0] != "ok":
            raise RuntimeError("Резервная копия не прошла PRAGMA integrity_check.")
        if not has_migrations:
            raise RuntimeError("В файле нет таблицы schema_migrations: это не база бота.")
    finally:
        conn.close()


def restore_backup(db_path: Path | str, backup_path: Path | str, *,
                   lock_root: Path | None = None, force: bool = False,
                   clock=lambda: datetime.now(timezone.utc)) -> dict:
    """Восстанавливает базу из проверенной копии, сохраняя текущую как .pre-restore.

    Порядок: проверить копию → не дать работать при запущенном боте → сохранить текущую
    базу → атомарно заменить файл → удалить устаревшие -wal/-shm → проверить результат.
    `force=True` разрешает восстановление без проверки блокировки экземпляра (только для
    скриптов/тестов; в CLI по умолчанию выключено).
    """
    from core.instance_lock import acquire_database_lock, acquire_instance_lock

    db_path, backup_path = Path(db_path).resolve(), Path(backup_path).resolve()
    _verify_backup(backup_path)
    assert_unquarantined(backup_path)

    lock_handle = database_lock = None
    if not force:
        try:
            lock_handle = acquire_instance_lock(lock_root or db_path.resolve().parent)
            database_lock = acquire_database_lock(db_path)
        except RuntimeError as error:
            if lock_handle is not None:
                lock_handle.close()
            raise RuntimeError(f"{error}\nОстановите бота перед восстановлением базы.") from None
    try:
        assert_unquarantined(db_path)
        stamp = clock().strftime("%Y%m%dT%H%M%SZ")
        safety_copy: Path | None = None
        if db_path.exists():
            safety_copy = db_path.with_name(f"{db_path.name}.pre-restore-{stamp}")
            fd = os.open(safety_copy, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            safety_conn = sqlite3.connect(str(db_path))
            try:
                target = sqlite3.connect(str(safety_copy))
                try:
                    safety_conn.backup(target)
                finally:
                    target.close()
            finally:
                safety_conn.close()
            _verify_backup(safety_copy)

        db_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{db_path.name}-restore-", dir=db_path.parent)
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as target_stream, backup_path.open("rb") as source:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    target_stream.write(chunk)
                target_stream.flush()
                os.fsync(target_stream.fileno())
            os.chmod(temp, 0o600)
            quarantine = mark_staged_restore(temp, db_path, safety_copy)
            os.replace(temp, db_path)
            sync_directory(db_path.parent)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        for suffix in ("-wal", "-shm"):
            Path(f"{db_path}{suffix}").unlink(missing_ok=True)
        _verify_backup(db_path)
        return {"restored": str(db_path), "source": str(backup_path),
                "safety_copy": str(safety_copy) if safety_copy else None, "quarantine": str(quarantine)}
    finally:
        if database_lock is not None:
            database_lock.close()
        if lock_handle is not None:
            lock_handle.close()


def rollback_restore(db_path: Path | str, *, lock_root: Path | None = None) -> dict:
    """Cancel a quarantined restore by returning to its exact pre-restore safety copy.

    Does not authorize the historical snapshot or assert external reconciliation.
    The marker remains until the previously active DB is durably back in place.
    """
    from core.instance_lock import acquire_database_lock, acquire_instance_lock

    db_path = Path(db_path).resolve()
    with acquire_instance_lock(lock_root or db_path.parent), acquire_database_lock(db_path):
        source = rollback_source(db_path)
        _verify_backup(source)
        assert_unquarantined(source)
        pinned_digest = file_digest(source)
        fd, temp_name = tempfile.mkstemp(prefix=f".{db_path.name}-cancel-restore-", dir=db_path.parent)
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as dst, source.open("rb") as src:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
            # Revalidate the pinned original, not just an internally valid SQLite file.
            if file_digest(temp) != pinned_digest or rollback_source(db_path) != source:
                raise RuntimeError("Предыдущая копия изменилась; отмена восстановления заблокирована.")
            _verify_backup(temp)
            assert_unquarantined(temp)
            os.chmod(temp, 0o600)
            os.replace(temp, db_path)
            sync_directory(db_path.parent)
            for suffix in ("-wal", "-shm"):
                Path(f"{db_path}{suffix}").unlink(missing_ok=True)
            _verify_backup(db_path)
            sync_directory(db_path.parent)
            marker_path(db_path).unlink()
            sync_directory(db_path.parent)
        finally:
            temp.unlink(missing_ok=True)
        return {"restored": str(db_path), "source": str(source)}
