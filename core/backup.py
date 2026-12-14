"""Плановые резервные копии базы с ротацией. Секреты (secret_store, .env) копируются отдельно вручную."""
from __future__ import annotations

import errno
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from database.engine import Database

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
