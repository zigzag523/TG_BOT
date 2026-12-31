"""One-use clean shutdown receipts. Trust the local user's private home, not imported smoke folders."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from pathlib import Path

RESUME = "PA_ISOLATED_MOCK_UI_RESUME"


def _identity(path: Path, *, directory=False):
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe isolated session path.")
    return info.st_dev, info.st_ino


def _digest(path: Path):
    identity = _identity(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if identity != (info.st_dev, info.st_ino):
            raise ValueError("Session file changed.")
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        return digest.hexdigest()


def _receipt(root):
    # Outside the supplied directory so copying a folder cannot authorize it.
    return root.with_name("." + root.name + ".resume-v1")


def _signature(root, payload, *, create=False):
    from playerok.mock_ui import read_private_test_file

    # A local test-only signing key, never passed to the bot or kept in the session.
    path = root.parent / ".tg-mock-ui-signing-v1"
    if create:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(secrets.token_hex(32))
    key = read_private_test_file(path, limit=64)
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("Invalid local test signing key.")
    return hmac.digest(bytes.fromhex(key), payload.encode("ascii"), "sha256").hex()


def _files(root: Path):
    directory = root / "secrets"
    _identity(directory, directory=True)
    secret, = directory.iterdir()
    if not re.fullmatch(r"[0-9a-f]{32}\.secret", secret.name):
        raise ValueError("Unexpected isolated credential.")
    return root / "smoke.sqlite3", root / "smoke.env", secret


def _layout(root: Path):
    allowed = {".tg-mock-ui", "smoke.sqlite3", "smoke.env", "secrets", "backups"}
    if any(p.name not in allowed for p in root.iterdir()):
        # In particular never recover from an unverified journal, WAL or SHM.
        raise ValueError("Unexpected isolated session files.")
    backups = root / "backups"
    backup_id = None
    if backups.exists() or backups.is_symlink():
        backup_id = _identity(backups, directory=True)
        for path in backups.iterdir():
            _identity(path)
            if not re.fullmatch(r"assistant-[0-9]{8}T[0-9]{6}Z.db", path.name):
                raise ValueError("Unexpected backup.")
    files = _files(root)
    return [str(root), _identity(root, directory=True), backup_id,
            [(p.name, _identity(p), p.lstat().st_ctime_ns) for p in files]]


def verify_session(root: Path, *, consume=False):
    from playerok.mock_ui import read_private_test_file

    receipt = _receipt(root)
    saved = read_private_test_file(receipt, limit=2048)
    signature, payload = saved.split("\n", 1)
    if not signature.isascii() or not hmac.compare_digest(signature, _signature(root, payload)):
        raise ValueError("Invalid session signature.")
    # Check file identities before even reading the DB, env or encrypted credential.
    layout = json.dumps(_layout(root))
    if not payload.startswith(layout + "\n"):
        raise ValueError("Session layout changed.")
    if payload != layout + "\n" + json.dumps(list(map(_digest, _files(root)))):
        raise ValueError("Unverified isolated session.")
    if consume:
        # Only one child can claim a clean shutdown. Never fall back to a fresh seed.
        receipt.unlink()


class SmokeSession:
    """Track the actual seeded database and immutable inputs until manager shutdown."""

    def __init__(self, root: Path, owner: int, ref: str):
        from bootstrap_env import parse_env
        from playerok.mock_ui import read_private_test_file, reusable_test_settings

        self.root = root
        db, env, secret = _files(root)
        settings = reusable_test_settings(root)
        raw = read_private_test_file(env)
        values = parse_env(raw)
        if (int(settings["OWNER_TELEGRAM_ID"]) != owner or secret.stem != ref
                or set(values) != set(settings) | {"LICENSE_PEPPER", "PA_SECRET_ENCRYPTION_KEY"}
                or raw != "".join(f"{k}={v}\n" for k, v in values.items())
                or not re.fullmatch(r"[a-zA-Z0-9_-]{43}", values["LICENSE_PEPPER"])
                or not re.fullmatch(r"[a-zA-Z0-9_-]{43}=", values["PA_SECRET_ENCRYPTION_KEY"])):
            raise ValueError("Unexpected isolated settings.")
        self.database = _identity(db)
        self.inputs = [_digest(env), _digest(secret)]

    def finish(self):
        layout = _layout(self.root)
        db, env, secret = _files(self.root)
        if self.database != _identity(db) or self.inputs != [_digest(env), _digest(secret)]:
            raise ValueError("Isolated session changed.")
        data = json.dumps(layout) + "\n" + json.dumps([_digest(db), *self.inputs])
        data = _signature(self.root, data, create=True) + "\n" + data
        fd = os.open(_receipt(self.root), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(data)
