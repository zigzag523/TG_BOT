"""Stable provider contract. Implementations stay outside core/domain code."""
from __future__ import annotations

from typing import Any, Protocol
from core.permissions import UserContext


class ProviderPlugin(Protocol):
    key: str
    title: str

    async def health(self, ctx: UserContext) -> dict[str, Any]: ...

    async def execute(self, ctx: UserContext, action: str, payload: dict[str, Any],
                      operation_key: str) -> dict[str, Any]: ...
