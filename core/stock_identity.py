"""One-time stock verification. Sign only the exact text that goes into SecretStore."""
from __future__ import annotations

import hmac
import json
import secrets
from dataclasses import dataclass, field

from core.secret_store import EncryptedFileSecretStore, SecretStoreError


class StockImportError(ValueError):
    """Public, fixed error codes only. Never include input, refs or tags."""


@dataclass(repr=False)
class StockBatch:
    user_id: int
    account_id: str
    template_ref: str
    require_selected: bool
    store: EncryptedFileSecretStore
    values: list[str]
    refs: list[str] = field(default_factory=list, init=False)
    committing: bool = field(default=False, init=False)
    new_key_ref: str | None = field(default=None, init=False)

    def encrypt(self) -> None:
        # Keep slow file writes outside SQLite's writer lock.
        for value in self.values:
            self.refs.append(self.store.put(self.user_id, value))

    def sign(self, existing) -> tuple[bytes, list[bytes]]:
        """Called after scope validation under BEGIN IMMEDIATE, including first use."""
        domain = json.dumps(["customer-stock", 1, self.user_id, self.account_id],
                            separators=(",", ":")).encode() + b"\x00"
        if existing is None:
            key = secrets.token_bytes(32)
            self.new_key_ref = self.store.put(self.user_id, key.hex())
        else:
            try:
                key = bytes.fromhex(self.store.get(existing["key_ref"], self.user_id))
            except (SecretStoreError, OSError, ValueError, TypeError):
                raise StockImportError("stock_key_unavailable") from None
        verifier = hmac.digest(key, domain + b"verify", "sha256")
        if existing is not None and (existing["version"] != 1 or len(key) != 32
                                     or not hmac.compare_digest(verifier, existing["verifier"])):
            raise StockImportError("stock_key_unavailable")
        return verifier, [hmac.digest(key, domain + b"value\x00" + value.encode("utf-8"), "sha256")
                          for value in self.values]

    def discard(self) -> None:
        for ref in self.refs + ([self.new_key_ref] if self.new_key_ref else []):
            try:
                self.store.delete(ref, self.user_id)
            except (SecretStoreError, OSError):
                pass
