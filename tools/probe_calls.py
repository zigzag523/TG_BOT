"""Живая проверка запросов Playerok с вашей машины: какие вызовы дают 403 и почему.
Запуск: python -m tools.probe_calls
Токен вводится скрыто (getpass), нигде не сохраняется и не печатается. Результат можно присылать целиком."""
from __future__ import annotations

import asyncio
import getpass
import re

HEADERS_OURS = {"Apollo-Require-Preflight": "true"}


def _short(error: BaseException) -> str:
    text = " ".join(str(error).split())
    text = re.sub(r"[A-Za-z0-9_\-\.]{40,}", "[скрыто]", text)           # длинные токены/хеши
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    return f"{type(error).__module__}.{type(error).__name__} status={status} :: {text[:260]}"


async def _try(label: str, call) -> object | None:
    try:
        result = await call()
        print(f"  OK    {label}")
        return result
    except Exception as error:   # noqa: BLE001
        print(f"  FAIL  {label}: {_short(error)}")
        return None
    finally:
        await asyncio.sleep(1.5)


def _item_info(item) -> str:
    g = lambda o, a: getattr(o, a, None)     # noqa: E731
    cat, game, ob = g(item, "category"), g(item, "game"), g(item, "obtaining_type")
    return (f"    товар: status={g(item, 'status')} price={g(item, 'price')} raw_price={g(item, 'raw_price')} "
            f"fee_multiplier={g(item, 'fee_multiplier')}\n"
            f"    игра: id={g(game, 'id')} name={g(game, 'name')!r}\n"
            f"    категория: id={g(cat, 'id')} name={g(cat, 'name')!r}\n"
            f"    способ получения: id={g(ob, 'id')} name={g(ob, 'name')!r}")


async def run(token: str, headers: dict | None, title: str) -> None:
    from PlayerokAPI import Account
    print(f"\n=== {title} ===")
    async with Account(token=token, headers=headers) as acc:
        me = await _try("get_me", acc.get_me)
        my_id = str(getattr(me, "id", "") or "")
        await _try("get_balance", acc.get_balance)
        page = await _try("items.search(user_id)", lambda: acc.items.search(user_id=my_id, first=3))
        items = getattr(page, "items", None) or []
        print(f"    найдено товаров на странице: {len(items)}")
        if items:
            print(_item_info(items[0]))
        await _try("items.search(user_id, status=EXPIRED)",
                   lambda: acc.items.search(user_id=my_id, status="EXPIRED", first=1))
        await _try("deals.search()", lambda: acc.deals.search(first=3))
        deals = await _try("deals.search(filter OUT)", lambda: acc.deals.search(filter={"direction": "OUT"}, first=3))
        print(f"    найдено сделок: {len(getattr(deals, 'items', None) or [])}")
        chats = await _try("chats.search()", lambda: acc.chats.search(first=5))
        rows = getattr(chats, "items", None) or []
        print(f"    чатов: {len(rows)}; сделок в чатах: {sum(len(getattr(c, 'deals', None) or []) for c in rows)}")
        profiles = [d for c in rows for d in (getattr(c, "deals", None) or [])]
        for d in profiles[:3]:
            it = getattr(d, "item", None)
            print(f"    сделка из чата: status={getattr(d, 'status', None)} direction={getattr(d, 'direction', None)} "
                  f"created={getattr(d, 'created_at', None)} updated={getattr(d, 'updated_at', None)} "
                  f"item.price={getattr(it, 'price', None)} item.raw_price={getattr(it, 'raw_price', None)}")
        if profiles:
            full = await _try("deals.get(сделка из чата)", lambda: acc.deals.get(profiles[0].id))
            if full is not None:
                full_item = getattr(full, "item", None)
                print(f"    deal: status={getattr(full, 'status', None)} direction={getattr(full, 'direction', None)} "
                      f"created_at={getattr(full, 'created_at', None)} "
                      f"completed_at={getattr(full, 'completed_at', None)} "
                      f"chat_id={'есть' if getattr(full, 'chat_id', None) else 'нет'}")
                print(f"    сделка.item: id={getattr(full_item, 'id', None)} "
                      f"name={getattr(full_item, 'name', None)!r} "
                      f"price={getattr(full_item, 'price', None)} "
                      f"raw_price={getattr(full_item, 'raw_price', None)}")
        if items:
            full_item = await _try("items.get(первый товар)", lambda: acc.items.get(item_id=items[0].id))
            if full_item is not None:
                ob = getattr(full_item, "obtaining_type", None)
                print(f"    способ получения: id={getattr(ob, 'id', None)} name={getattr(ob, 'name', None)!r}")
                for f in (getattr(full_item, "data_fields", None) or [])[:12]:
                    print(f"    поле: id={f.id} label={f.label!r} required={f.required} type={f.type} input={f.input_type}")


async def main() -> None:
    try:
        import PlayerokAPI  # noqa: F401
    except ImportError:
        print("PlayerokAPI не установлена")
        return
    token = getpass.getpass("Токен Playerok (ввод скрыт): ").strip()
    if not token:
        return
    await run(token, dict(HEADERS_OURS), "С заголовками бота (как сейчас)")
    await run(token, None, "Заголовки SDK по умолчанию")
    print("\nГотово. Токен нигде не сохранён.")


if __name__ == "__main__":
    asyncio.run(main())
