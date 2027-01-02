"""Optional #43 SupplierPort view over one manually reviewed mock attempt."""
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import httpx

from .secondary_contracts import poll, quote
from .secondary_models import Item, Order

if TYPE_CHECKING:
    from modules.procurement_sandbox.contracts import Offer, Result


class SecondarySupplier:
    """The caller supplies the RUB preview and any existing manual order ID."""

    def __init__(self, item: Item, order: Order, preview: Offer,
                 transport: httpx.MockTransport, *, reference: str = "", journal=None):
        if (type(transport) is not httpx.MockTransport or preview.currency != "RUB"
                or item.provider != preview.provider or item.source_id != preview.sku
                or order.provider != item.provider or order.source_id != item.source_id
                or (item.provider == "bulkepin" and (
                    not isinstance(item.selection, dict) or item.selection.get("region") != preview.product.region
                    or item.kind != preview.product.kind))
                or type(order.quantity) is not int or order.quantity != 1):
            raise ValueError("invalid_preview")
        self.item = item
        self.order = order
        self.preview = preview
        self.transport = transport
        self.reference = reference
        self.journal = journal

    async def quote(self, sku: str) -> Offer | None:
        if sku != self.preview.sku or self.reference:
            return None
        try:
            reviewed = quote(self.item, self.order, self.transport)
        except ValueError:
            return None
        expiry = self.preview.expires_at
        if reviewed.expires_at:
            expiry = min(expiry, int(reviewed.expires_at.timestamp()))
        return replace(self.preview, confirmed=False, orderable=False, expires_at=expiry)

    async def submit(self, attempt_id: str, offer: Offer) -> Result:
        from modules.procurement_sandbox.contracts import Result

        # No automatic submission, even with caller-forged confirmation flags.
        return Result("UNKNOWN")

    async def status(self, attempt_id: str) -> Result:
        from modules.procurement_sandbox.contracts import Result

        if not self.reference or attempt_id != self.order.operation_id:
            return Result("UNKNOWN")
        result = poll(self.order, self.transport, reference=self.reference, kind=self.item.kind,
                      item=self.item, journal=self.journal)
        if result.partial:
            return Result("UNKNOWN")
        return Result({"delivered": "SUCCESS", "refunded": "REFUNDED"}.get(result.state, "UNKNOWN"))
