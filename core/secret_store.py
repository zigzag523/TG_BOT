"""Зашифрованное файловое хранилище секретов (токены Playerok клиентов).

Один секрет = один файл <32 hex>.secret, внутри Fernet-токен (AES-128-CBC + HMAC-SHA256).
В шифруемую оболочку вместе с секретом кладётся user_id владельца: даже если ссылку подменить
в базе, чужой секрет не отдастся (SecretOwnershipError). Имя файла проверяется регулярным
выражением — выйти из каталога через ссылку нельзя. Файлы 0600, каталог 0700, запись атомарная.

Ключи: PA_SECRET_ENCRYPTION_KEY — один или несколько ключей Fernet через запятую. Первый
шифрует, остальные только расшифровывают; так ключ можно менять без потери данных
(добавить новый первым, вызвать reencrypt_all(), затем убрать старый).
Ключ хранится ОТДЕЛЬНО от каталога секретов и базы: утечка одного без другого ничего не раскрывает.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import uuid
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class SecretStoreError(Exception): ...
class SecretNotFound(SecretStoreError): ...
class SecretOwnershipError(SecretStoreError): ...
class SecretCorrupted(SecretStoreError): ...


class EncryptedFileSecretStore:
    _REF_RE = re.compile(r"^[0-9a-f]{32}$")

    def __init__(self, directory: Path | str, encryption_keys: str | bytes):
        raw = encryption_keys.decode("ascii") if isinstance(encryption_keys, bytes) else str(encryption_keys or "")
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if not parts:
            raise ValueError("Не задан ключ шифрования секретов (PA_SECRET_ENCRYPTION_KEY).")
        try:
            self._cipher = MultiFernet([Fernet(p.encode("ascii")) for p in parts])
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise ValueError("PA_SECRET_ENCRYPTION_KEY должен содержать корректные ключи Fernet.") from exc
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass
        self._lock = threading.RLock()

    def _path(self, ref: str) -> Path:
        if not isinstance(ref, str) or not self._REF_RE.fullmatch(ref):
            raise SecretNotFound("Секрет не найден.")
        return self.directory / f"{ref}.secret"

    def _write(self, target: Path, encrypted: bytes) -> None:
        fd, temp_name = tempfile.mkstemp(prefix=".secret-", dir=self.directory)
        temp_path = Path(temp_name)
        try:
            os.chmod(temp_path, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, target)
            os.chmod(target, 0o600)
        except BaseException:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    @staticmethod
    def _envelope(user_id: int, secret: str) -> bytes:
        return json.dumps({"user_id": user_id, "secret": secret}, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")

    def put(self, user_id: int, secret: str) -> str:
        if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
            raise ValueError("Некорректный владелец секрета.")
        if not isinstance(secret, str) or not secret:
            raise ValueError("Секрет не должен быть пустым.")
        ref = uuid.uuid4().hex
        with self._lock:
            self._write(self._path(ref), self._cipher.encrypt(self._envelope(user_id, secret)))
        return ref

    def _read(self, ref: str) -> dict:
        path = self._path(ref)
        try:
            encrypted = path.read_bytes()
        except FileNotFoundError:
            raise SecretNotFound("Секрет не найден.") from None
        try:
            payload = json.loads(self._cipher.decrypt(encrypted).decode("utf-8"))
            if (not isinstance(payload, dict) or not isinstance(payload.get("user_id"), int)
                    or not isinstance(payload.get("secret"), str)):
                raise ValueError("invalid payload")
            return payload
        except (InvalidToken, UnicodeDecodeError, ValueError):   # JSONDecodeError — подкласс ValueError
            raise SecretCorrupted("Секрет повреждён или ключ шифрования не подходит.") from None

    def get(self, ref: str, user_id: int) -> str:
        with self._lock:
            payload = self._read(ref)
        if payload["user_id"] != user_id:
            raise SecretOwnershipError("Нет доступа к этому секрету.")
        return payload["secret"]

    def delete(self, ref: str, user_id: int) -> None:
        with self._lock:
            if self._read(ref)["user_id"] != user_id:
                raise SecretOwnershipError("Нет доступа к этому секрету.")
            self._path(ref).unlink()

    def _secret_files(self) -> list[Path]:
        return [path for path in sorted(self.directory.glob("*.secret"))
                if self._REF_RE.fullmatch(path.stem)]

    def reencrypt_all(self, *, dry_run: bool = False) -> int:
        """Перешифровывает все секреты текущим (первым) ключом. Возвращает число файлов.

        Ротация выполняется в два прохода: сначала каждый файл проверяется (расшифровывается
        одним из известных ключей и разбирается как корректная оболочка), и только если
        проходят все, выполняется запись. Так один повреждённый или зашифрованный неизвестным
        ключом файл не оставит хранилище частично перешифрованным: смесь ключей опаснее,
        чем понятная ошибка.
        """
        with self._lock:
            files = self._secret_files()
            broken: list[str] = []
            for path in files:
                try:
                    payload = json.loads(self._cipher.decrypt(path.read_bytes()).decode("utf-8"))
                    if (not isinstance(payload, dict) or not isinstance(payload.get("user_id"), int)
                            or not isinstance(payload.get("secret"), str)):
                        broken.append(path.stem)
                except (InvalidToken, UnicodeDecodeError, ValueError):
                    broken.append(path.stem)
            if broken:
                raise SecretCorrupted(
                    "Ротация остановлена: часть секретов не расшифровывается (файлов: "
                    f"{len(broken)}). Ничего не изменено. Проверьте PA_SECRET_ENCRYPTION_KEY."
                )
            if dry_run:
                return len(files)
            for path in files:
                self._write(path, self._cipher.rotate(path.read_bytes()))
            return len(files)


def storage_hardening_warnings(config) -> list[str]:
    """Non-destructive startup warnings when the key and encrypted store share a folder.

    Existing installations keep working with the legacy ``PA_SECRET_ENCRYPTION_KEY`` in
    ``.env``; operators are told how to move to a private key file without rotating or
    rewriting existing secrets.
    """
    warnings: list[str] = []
    db_parent = Path(config.db_path).expanduser().resolve().parent
    store_path = Path(config.secret_store_path).expanduser().resolve()
    key_file = getattr(config, "secret_encryption_key_file", None)
    if key_file is None:
        warnings.append(
            "PA_SECRET_ENCRYPTION_KEY берётся из окружения/.env; для продакшена задайте "
            "PA_SECRET_ENCRYPTION_KEY_FILE (0600) вне каталога проекта, базы и secret_store."
        )
    else:
        key_path = Path(key_file).expanduser().resolve()
        if key_path.parent == db_parent or key_path.is_relative_to(store_path):
            warnings.append(
                "PA_SECRET_ENCRYPTION_KEY_FILE находится в каталоге базы/проекта; "
                "держите ключ отдельно от assistant.db и secret_store."
            )
    if store_path == db_parent or store_path.is_relative_to(db_parent):
        warnings.append(
            "Каталог secret_store находится рядом с базой/проектом; при копировании папки "
            "или архива зашифрованные секреты уедут вместе с БД."
        )
    return warnings


def create_secret_store(config) -> EncryptedFileSecretStore:
    if not config.secret_encryption_key:
        raise RuntimeError("Не задан PA_SECRET_ENCRYPTION_KEY.")
    return EncryptedFileSecretStore(config.secret_store_path, config.secret_encryption_key)
