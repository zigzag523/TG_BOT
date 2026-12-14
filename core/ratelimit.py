"""Скользящее окно запросов на пользователя (без зависимостей от aiogram)."""
from __future__ import annotations

import time
from collections import OrderedDict, deque
from typing import Callable


class RateLimiter:
    """allow(key) -> True, если за последние `window` секунд было меньше `limit` обращений."""

    def __init__(self, limit: int = 20, window: float = 10.0, clock: Callable[[], float] = time.monotonic,
                 max_keys: int = 50_000):
        if limit < 1 or window <= 0 or max_keys < 1:
            raise ValueError("limit >= 1, window > 0 и max_keys >= 1")
        self.limit, self.window, self.clock, self.max_keys = int(limit), float(window), clock, int(max_keys)
        # OrderedDict хранит ключи в порядке последнего обращения. Это позволяет
        # чистить только самые старые записи и никогда не вытеснять активный счётчик.
        self._hits: OrderedDict[int, deque[float]] = OrderedDict()

    def allow(self, key: int) -> bool:
        now = self.clock()
        hits = self._hits.get(key)
        if hits is None:
            # При заполнении освобождаем только истёкшие записи. Активные ключи не
            # вытесняются: иначе большой поток новых ID мог бы сбрасывать чужие лимиты.
            while len(self._hits) >= self.max_keys:
                oldest_key, oldest_hits = next(iter(self._hits.items()))
                while oldest_hits and now - oldest_hits[0] >= self.window:
                    oldest_hits.popleft()
                if oldest_hits:
                    return False
                self._hits.pop(oldest_key, None)
            hits = deque()
            self._hits[key] = hits
        else:
            self._hits.move_to_end(key)

        while hits and now - hits[0] >= self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True
