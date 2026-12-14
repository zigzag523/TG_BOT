"""Доменные правила создания черновиков Playerok без Telegram/SDK-зависимостей."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from core.permissions import UserContext


@dataclass(frozen=True)
class ListingDraft:
    id: int
    user_id: int
    connection_id: int
    source_item_id: str
    status: str
    playerok_item_id: str | None


def listing_fingerprint(payload: dict[str, Any]) -> str:
    """Отпечаток нормализованного запроса; не содержит обратимо закодированные секреты."""
    photos = payload.get("photos") or []
    photo_hashes = [hashlib.sha256(str(photo).encode("ascii", errors="ignore")).hexdigest() for photo in photos]
    fields = payload.get("data_fields") or []
    # Values may be credentials. Include only schema identifiers in the DB fingerprint.
    field_shapes = []
    for row in fields if isinstance(fields, list) else []:
        if isinstance(row, dict):
            field_shapes.append({key: str(row.get(key) or "") for key in ("id", "fieldId", "label", "type", "input_type")})
    canonical = {
        "game_category_id": str(payload.get("game_category_id") or payload.get("category_id") or ""),
        "obtaining_type_id": str(payload.get("obtaining_type_id") or payload.get("obtaining_id") or ""),
        "name": str(payload.get("name") or "").strip(),
        "price": int(payload.get("price") or 0),
        "description": str(payload.get("description") or "").strip(),
        "options": payload.get("options") or [],
        "data_fields": field_shapes,
        "photos": photo_hashes,
    }
    raw = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ListingDraftManager:
    """Небольшой модуль доменных проверок. Все данные пользователя идут через UserContext.scope."""

    def create(self, ctx: UserContext, connection_id: int, source_item_id: str, secret_ref: str) -> ListingDraft:
        draft_id = ctx.scope.listing_draft_create(connection_id, source_item_id, secret_ref)
        return ListingDraft(draft_id, ctx.user_id, int(connection_id), str(source_item_id or ""), "draft", None)

    def fingerprint(self, payload: dict[str, Any]) -> str:
        return listing_fingerprint(payload)
