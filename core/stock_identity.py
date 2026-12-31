"""One-time stock verification. Sign only the exact text that goes into SecretStore."""
from __future__ import annotations

import hmac
import json
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from core.secret_store import EncryptedFileSecretStore, SecretStoreError


class StockImportError(ValueError):
    """Public, fixed error codes only. Never include input, refs or tags."""


@dataclass(frozen=True)
class StockLot:
    """One seller declaration per import. Version 2 adds explicit expiry control."""
    unit_cost_minor: int | None = None
    expiry_kind: str | None = None
    expires_at: str | None = None

    def __post_init__(self):
        if self.expiry_kind == "utc":
            stamp = self.expires_at
            if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", stamp):
                raise StockImportError("invalid_stock_expiry")
            try:
                datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                raise StockImportError("invalid_stock_expiry") from None
        elif self.expiry_kind not in (None, "unknown", "never") or self.expires_at is not None:
            raise StockImportError("invalid_stock_expiry")
        cost = self.unit_cost_minor
        if cost is not None and (type(cost) is not int or not 0 <= cost <= 9_999_999_999):
            raise StockImportError("invalid_stock_cost")

    @classmethod
    def parse(cls, value: object) -> StockLot:
        if isinstance(value, dict) and type(value.get("version")) is int and value["version"] == 2:
            if (set(value) != {"version", "currency", "unit_cost", "expiry_kind", "expires_at", "enable_expiry"}
                    or value["enable_expiry"] is not True or value["expiry_kind"] is None):
                raise StockImportError("invalid_stock_expiry")
            cost = cls.parse(dict(version=1, currency=value["currency"], unit_cost=value["unit_cost"]))
            return cls(cost.unit_cost_minor, value["expiry_kind"], value["expires_at"])
        if (not isinstance(value, dict) or set(value) != {"version", "currency", "unit_cost"}
                or type(value["version"]) is not int or value["version"] != 1 or value["currency"] != "RUB"):
            raise StockImportError("invalid_stock_cost")
        amount = value["unit_cost"]
        if amount is None:
            return cls()
        if not isinstance(amount, str) or not re.fullmatch(r"[0-9]{1,8}(?:[.,][0-9]{1,2})?", amount):
            raise StockImportError("invalid_stock_cost")
        whole, _, fraction = amount.replace(",", ".").partition(".")
        return cls(int(whole) * 100 + int(fraction.ljust(2, "0")))


@dataclass(repr=False)
class StockBatch:
    user_id: int
    account_id: str
    template_ref: str
    require_selected: bool
    store: EncryptedFileSecretStore
    values: list[str]
    lot: StockLot = StockLot()
    reauthorize: Callable[[], None] | None = None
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
