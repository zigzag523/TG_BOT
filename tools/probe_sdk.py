"""Показывает, какие методы и параметры РЕАЛЬНО есть в установленной PlayerokAPI (токен не нужен).
Запуск: python -m tools.probe_sdk   — пришлите вывод целиком. Нужен, чтобы сверить вызовы бота с библиотекой."""
from __future__ import annotations

import importlib
import inspect
import pkgutil
import re

WANT = re.compile(r"(Items?|Deals?|Chats?|Account|Listener|Games?|Categor|Obtain|Field|User|Methods)", re.I)


def main() -> int:
    try:
        import PlayerokAPI
    except ImportError:
        print("PlayerokAPI не установлена: pip install -r requirements.txt")
        return 1
    try:
        from importlib.metadata import version
        print("PlayerokAPI", version("PlayerokAPI"))
    except Exception:   # noqa: BLE001
        print("PlayerokAPI (версия не определена)")
    seen: set[str] = set()
    for info in pkgutil.walk_packages(PlayerokAPI.__path__, "PlayerokAPI."):
        try:
            module = importlib.import_module(info.name)
        except Exception:   # noqa: BLE001
            continue
        for name, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != module.__name__ or not WANT.search(name) or f"{module.__name__}.{name}" in seen:
                continue
            seen.add(f"{module.__name__}.{name}")
            rows = []
            for meth, fn in inspect.getmembers(cls, inspect.isfunction):
                if meth.startswith("_") and meth != "__init__":
                    continue
                try:
                    rows.append(f"  {meth}{inspect.signature(fn)}")
                except (TypeError, ValueError):
                    rows.append(f"  {meth}(?)")
            if rows:
                print(f"\n[{module.__name__}.{name}]")
                print("\n".join(rows[:40]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
