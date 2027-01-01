"""Fail-closed recovery fence for supported database restores.

External provider/marketplace side effects are not rolled back by SQLite.
An external marker protects the replace/crash interval; an embedded marker
protects the restored database if it is moved or backed up again.
Neither proves reconciliation, and no automatic clearing is supported.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import uuid


QUARANTINE_APPLICATION_ID = 0x54474251  # TG_BOT restore quarantine, reserved DB header marker.


class RestoreQuarantined(RuntimeError):
    def __init__(self):
        super().__init__("База в карантине после восстановления: автоматизации и операции остановлены до сверки выдач и закупок. См. docs/BACKUP_RESTORE.md.")


def marker_path(db_path: Path | str) -> Path:
    return Path(str(Path(db_path).resolve()) + ".restore-quarantine")


def _sidecar_exists(db_path: Path | str) -> bool:
    try:
        marker_path(db_path).lstat()
        return True  # also a symlink or malformed marker: never assume safe
    except FileNotFoundError:
        return False


def _has_embedded_marker(conn: sqlite3.Connection, *, check_schema: bool = True) -> bool:
    # SQLite's application_id is persisted in the database header and copied by
    # the backup API. Checking it avoids a schema SELECT on every transaction.
    if conn.execute("PRAGMA application_id").fetchone()[0] == QUARANTINE_APPLICATION_ID:
        return True
    return check_schema and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='restore_quarantine' LIMIT 1"
    ).fetchone() is not None


def assert_no_sidecar(db_path: Path | str) -> None:
    if str(db_path) != ":memory:" and _sidecar_exists(db_path):
        raise RestoreQuarantined()


def assert_unquarantined(db_path: Path | str, conn: sqlite3.Connection | None = None) -> None:
    if str(db_path) == ":memory:":
        return
    assert_no_sidecar(db_path)
    if conn is not None:
        if _has_embedded_marker(conn, check_schema=False):
            raise RestoreQuarantined()
        return
    path = Path(db_path).resolve()
    if not path.exists():
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as read:
        if _has_embedded_marker(read):
            raise RestoreQuarantined()


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def file_digest(path: Path) -> str:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise RestoreQuarantined()
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def rollback_source(db_path: Path) -> Path:
    """Only the exact safety copy pinned before this restore, never an arbitrary backup."""
    marker = marker_path(db_path)
    if not stat.S_ISREG(marker.lstat().st_mode) or marker.stat().st_size > 4096:
        raise RestoreQuarantined()
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        name, digest = data["safety_copy"], data["safety_sha256"]
        if (not isinstance(name, str) or Path(name).name != name
                or not name.startswith(db_path.name + ".pre-restore-")
                or not isinstance(digest, str) or len(digest) != 64):
            raise RestoreQuarantined()
    except (KeyError, TypeError, ValueError):
        raise RestoreQuarantined() from None
    source = db_path.parent / name
    if file_digest(source) != digest:
        raise RestoreQuarantined()
    return source


def mark_staged_restore(temp: Path, db_path: Path, safety_copy: Path | None) -> Path:
    """Prepare embedded+external fences before the restored DB replaces the live path."""
    generation = uuid.uuid4().hex
    conn = sqlite3.connect(str(temp))
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=FULL")
        if _has_embedded_marker(conn):
            raise RestoreQuarantined()
        conn.execute("CREATE TABLE restore_quarantine(generation TEXT PRIMARY KEY NOT NULL)")
        conn.execute("INSERT INTO restore_quarantine VALUES (?)", (generation,))
        conn.execute("PRAGMA application_id = 1413956177")  # QUARANTINE_APPLICATION_ID
        conn.commit()
    finally:
        conn.close()
    with temp.open("rb") as f:
        os.fsync(f.fileno())
    safety_digest = None
    if safety_copy is not None:
        with safety_copy.open("rb") as source:
            os.fsync(source.fileno())
        safety_digest = file_digest(safety_copy)
    marker = marker_path(db_path)
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    # A partial marker must still block startup if writing/fsync fails.
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"generation": generation, "safety_copy": safety_copy.name if safety_copy else None,
                   "safety_sha256": safety_digest}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(marker.parent)
    return marker
