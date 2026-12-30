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


def _lock_path(filename: str = "instance.lock") -> Path:
    """Возвращает стабильный путь в приватной файловой системе пользователя."""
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

    lock_path = _lock_path(filename)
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
