"""Эксклюзивная блокировка экземпляра бота на локальном устройстве.

Каталог проекта может находиться на Android shared storage (/storage/emulated/0),
где flock поддерживается не всеми файловыми системами. Поэтому lock хранится
в приватном каталоге HOME Termux/Python, а не рядом с main.py.
"""
from __future__ import annotations

import errno
import os
import tempfile
from pathlib import Path
from typing import TextIO


def _lock_path(filename: str = "instance.lock", project_root: Path | str | None = None) -> Path:
    """Возвращает стабильный путь в приватной файловой системе пользователя.

    Для экземпляра проекта имя включает хэш пути проекта: два независимых
    каталога (например, основной бот и отдельный тестовый/staging) не блокируют
    друг друга, а один и тот же каталог по-прежнему защищён от второго процесса.
    """
    try:
        root = Path.home() / ".cache" / "playerok-assistant"
    except RuntimeError:  # pragma: no cover - unusual embedded Python environment
        root = Path(tempfile.gettempdir()) / f"playerok-assistant-{getattr(os, 'getuid', lambda: 0)()}"

    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        # TMPDIR у Termux находится в приватной области приложения, в отличие
        # от /storage/emulated/0, куда пользователь обычно распаковывает проект.
        root = Path(tempfile.gettempdir()) / f"playerok-assistant-{getattr(os, 'getuid', lambda: 0)()}"
        root.mkdir(parents=True, exist_ok=True)
    if project_root is not None:
        import hashlib

        digest = hashlib.sha256(str(Path(project_root).resolve()).encode("utf-8")).hexdigest()[:12]
        original = Path(filename)
        filename = f"{original.stem}-{digest}{original.suffix}"
    return root / filename


def acquire_instance_lock(project_root: Path, *, filename: str = "instance.lock") -> TextIO:
    """Захватывает межпроцессную блокировку; ОС освободит её при любом завершении.

    Содержимое lock-файла (в том числе устаревший PID) не считается блокировкой:
    решающим является только успешный системный flock.
    """
    try:
        import fcntl  # Linux/Android/Unix
    except ImportError as error:  # pragma: no cover - deployment guard
        raise RuntimeError("Защита от второго экземпляра поддерживается на Linux/Android/Unix.") from error

    lock_path = _lock_path(filename, project_root)
    try:
        handle = lock_path.open("a+", encoding="utf-8")
    except OSError as error:
        raise RuntimeError(
            f"Не удалось открыть файл блокировки ({lock_path}, errno={error.errno}). "
            "Проверьте права на домашний каталог Termux."
        ) from error

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        handle.seek(0)
        owner_info = handle.read(256).strip()
        handle.close()
        if error.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
            owner = owner_info.splitlines()[0] if owner_info else "PID неизвестен"
            raise RuntimeError(
                f"Другой экземпляр Playerok Assistant уже запущен ({owner}). "
                f"Файл блокировки: {lock_path}"
            ) from error
        raise RuntimeError(
            f"Не удалось установить системную блокировку ({lock_path}, errno={error.errno}). "
            "Это ошибка файловой системы/прав доступа, а не подтверждение второго запущенного бота. "
            "Проверьте доступ к приватному каталогу Termux."
        ) from error

    handle.seek(0)
    handle.truncate()
    handle.write(f"pid={os.getpid()}\nproject={project_root.resolve()}\n")
    handle.flush()
    return handle


def acquire_database_lock(db_path: Path | str) -> TextIO:
    """Same database, even via a different project or symlink, has one writer process."""
    return acquire_instance_lock(Path(db_path).resolve(), filename="database.lock")
