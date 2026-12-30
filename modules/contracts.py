"""Контракты будущих функциональных модулей.

Интерфейсы не зависят от Telegram и Playerok API напрямую: в них передаётся
проверенный пользовательский контекст и клиент через адаптер.
"""
from __future__ import annotations

from typing import Any, Protocol
from core.permissions import UserContext
from modules.operations_health import OperationsHealthSnapshot
from playerok.ports import PlayerokReadPort, PlayerokWritePort


class StatisticsModule(Protocol):
    async def get_summary(self, ctx: UserContext, period: str = "30d") -> dict[str, Any]: ...


class ExcelModule(Protocol):
    async def export(self, ctx: UserContext, kind: str) -> bytes: ...
    async def import_file(self, ctx: UserContext, payload: bytes, kind: str) -> dict[str, Any]: ...


class ReconciliationModule(Protocol):
    async def reconcile(self, ctx: UserContext, client: PlayerokReadPort, source: bytes) -> dict[str, Any]: ...


class ProfitModule(Protocol):
    async def get_report(self, ctx: UserContext, period: str = "30d") -> dict[str, Any]: ...
    async def set_cost_price(self, ctx: UserContext, deal_id: int, cost_price: float) -> None: ...


class AutoRepliesModule(Protocol):
    async def handle_incoming(self, ctx: UserContext, client: PlayerokWritePort, message: dict[str, Any]) -> bool: ...
    async def handle_paid(self, ctx: UserContext, client: PlayerokWritePort, deal: dict[str, Any],
                          *, new_order: bool = False) -> str: ...


class AutoDeliveryModule(Protocol):
    async def deliver(self, ctx: UserContext, client: PlayerokWritePort, deal: dict[str, Any]) -> dict[str, Any]: ...


class AutomationModule(Protocol):
    async def run_due(self, ctx: UserContext, client: PlayerokReadPort) -> int: ...
    async def set_enabled(self, ctx: UserContext, task_id: int, enabled: bool) -> None: ...


class ListingDraftModule(Protocol):
    def create(self, ctx: UserContext, connection_id: int, source_item_id: str, secret_ref: str) -> Any: ...
    def fingerprint(self, payload: dict[str, Any]) -> str: ...


class OperationsHealthModule(Protocol):
    async def snapshot(self, ctx: UserContext) -> OperationsHealthSnapshot: ...


class RecoveryModule(Protocol):
    async def recover(self, ctx: UserContext, client: PlayerokWritePort, *, startup: bool = False) -> dict[str, Any]: ...


class ExternalPlugin(Protocol):
    """Общий контракт подключаемого сервиса; секреты и внешние HTTP детали остаются в адаптере."""
    key: str
    async def health(self, ctx: UserContext) -> dict[str, Any]: ...
    async def execute(self, ctx: UserContext, action: str, payload: dict[str, Any], operation_key: str) -> dict[str, Any]: ...
