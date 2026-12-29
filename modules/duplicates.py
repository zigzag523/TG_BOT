"""Сверка по логинам и поиск дублей среди собственных карточек (только чтение).

Логин берётся из описания карточки по меткам «Логин/Login/E-mail/Почта/Username». Пароли не читаются и нигде не
сохраняются; в отчётах логин показывается маской.
"""
from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from typing import Awaitable, Callable

from core.connections import ClientAuthError, ClientError, ClientRateLimited

LOGIN_RE = re.compile(r"(?im)^\s*(?:логин|login|e-?mail|email|почта|username)\s*[:=\-–—]\s*([^\s,;]{3,64})")
MAX_DETAILS = 150
DETAIL_CONCURRENCY = 3
DETAIL_PROGRESS_EVERY = 5


def extract_login(description: str | None) -> str | None:
    m = LOGIN_RE.search(str(description or ""))
    return m.group(1).casefold() if m else None


def mask_login(login: str) -> str:
    return login[0] + "***" if len(login) <= 4 else login[:2] + "***" + login[-1]


def _norm_name(name: str) -> str:
    return re.sub(r"\W+", " ", str(name or "").casefold()).strip()


async def fetch_details(client, items: list[dict], cap: int = MAX_DETAILS, pause: float = 0.0,
                        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                        progress: Callable[[str], Awaitable[None]] | None = None) -> tuple[list[dict], bool]:
    """Карточки с описанием и логином; описание из list_my_items повторно не запрашивается.

    Дополнительные чтения выполняются небольшими группами. Для настоящего Playerok их
    общий темп дополнительно ограничивает единая очередь PlayerokClient.
    """
    truncated = len(items) > cap
    candidates = items[:cap]
    out: list[dict] = []
    pending: list[dict] = []
    for item in candidates:
        description = item.get("description")
        if isinstance(description, str) and description.strip():
            out.append({**item, "login": extract_login(description)})
        else:
            pending.append(item)

    if progress:
        await progress(
            f"🔎 Товаров для сверки: {len(candidates)} · описание уже есть: {len(out)} · "
            f"нужно запросить: {len(pending)}"
        )

    semaphore = asyncio.Semaphore(max(1, min(DETAIL_CONCURRENCY, len(pending) or 1)))
    next_index = completed = 0
    stopped = False
    auth_error: ClientAuthError | None = None
    results: list[dict | None] = [None] * len(pending)
    lock = asyncio.Lock()

    async def worker() -> None:
        nonlocal next_index, completed, stopped, truncated, auth_error
        while True:
            async with lock:
                if stopped or next_index >= len(pending):
                    return
                index = next_index
                next_index += 1
            item = pending[index]
            try:
                async with semaphore:
                    full = await client.get_item(str(item["id"]))
                if full.get("quantity") is not None:
                    item = {**item, "quantity": full["quantity"]}
                results[index] = {**item, "login": extract_login(full.get("description"))}
            except ClientAuthError as error:
                auth_error = error
                stopped = True
            except ClientRateLimited:
                truncated = True
                stopped = True
            except ClientError:
                truncated = True
            finally:
                completed += 1
                if pause > 0:
                    await sleep(pause)
                if progress and (completed % DETAIL_PROGRESS_EVERY == 0 or completed == len(pending) or stopped):
                    await progress(
                        f"🔎 Проверено описаний {len(out) + completed} из {len(candidates)} "
                        "для поиска дублей по логину…"
                    )

    if pending:
        await asyncio.gather(*(worker() for _ in range(min(DETAIL_CONCURRENCY, len(pending)))))
    if auth_error is not None:
        raise auth_error
    out.extend(row for row in results if row is not None)
    if completed < len(pending):
        truncated = True
    return out, truncated


def find_duplicates(items: list[dict]) -> dict:
    """items: id, name, price, status, login?. Группы: по логину (сильный признак) и по названию+цене (возможные)."""
    by_login, by_name = defaultdict(list), defaultdict(list)
    for it in items:
        if it.get("login"):
            by_login[it["login"]].append(it)
        if it.get("quantity") is None:
            by_name[(_norm_name(it.get("name")), str(it.get("price")))].append(it)
    shown = lambda g: [{"id": x["id"], "status": x.get("status", ""), "name": str(x.get("name") or "")[:45]} for x in g]
    return {"by_login": [{"login": mask_login(k), "items": shown(v)} for k, v in by_login.items() if len(v) > 1],
            "by_name_price": [{"name": k[0][:45], "price": k[1], "items": shown(v)}
                              for k, v in by_name.items() if k[0] and len(v) > 1]}


def match_by_login(source: list[dict], missing_ids: set[str], candidates: list[dict]) -> list[dict]:
    """Строки файла, чей ID пропал, ↔ новые карточки с тем же логином (карточку пересоздали, ID сменился).
    Неоднозначность (несколько кандидатов) не разрешается автоматически."""
    cand = defaultdict(list)
    for c in candidates:
        if c.get("login"):
            cand[c["login"]].append(c)
    result = []
    for row in source:
        login = str(row.get("login") or "").casefold()
        if str(row["id"]) not in missing_ids or not login or login not in cand:
            continue
        found = cand[login]
        result.append({"old_id": row["id"], "new_id": found[0]["id"] if len(found) == 1 else None,
                       "login": mask_login(login), "ambiguous": len(found) > 1})
    return result
