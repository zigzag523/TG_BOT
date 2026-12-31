"""Восстановление chat_id сделки по списку чатов, когда событие/сделка пришли без chat_id.

Не угадываем: чат принимается, только если он однозначно связан со сделкой (по ID сделки) либо единственный чат
с покупателем. Неоднозначность или отсутствие → None, и вызывающий код пропускает отправку.
"""
from __future__ import annotations

MAX_PAGES, PAGE_SIZE = 5, 20


def is_direct_chat(chat: dict, buyer_id: str, seller_id: str) -> bool:
    users = chat.get("user_ids") or []
    return len(users) == 2 and set(users) == {buyer_id, seller_id}


async def resolve_chat_id(client, deal: dict, max_pages: int = MAX_PAGES) -> str | None:
    deal_id, buyer_id = str(deal.get("id") or ""), str(deal.get("buyer_id") or "")
    if not deal_id or not callable(getattr(client, "list_chats", None)):
        return None
    by_buyer: list[str] = []
    cursor, seen = None, set()
    for _ in range(max_pages):
        page = await client.list_chats(cursor, PAGE_SIZE)
        for chat in page.get("items") or []:
            cid = str(chat.get("id") or "")
            if not cid:
                continue
            if deal_id in {str(x) for x in chat.get("deal_ids") or ()}:
                return cid
            if buyer_id and buyer_id in {str(x) for x in chat.get("user_ids") or ()} and cid not in by_buyer:
                by_buyer.append(cid)
        nxt = page.get("end_cursor")
        if not page.get("has_next") or not nxt or nxt in seen or nxt == cursor:
            break
        seen.add(nxt)
        cursor = nxt
    return by_buyer[0] if len(by_buyer) == 1 else None
