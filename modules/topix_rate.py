"""Process-local shared Topix admission: 20 API reads per key per rolling 60s.

The official provider limit includes every documented limited endpoint.
Avoid sleeping in web requests; an exhausted local budget returns 429 instead.
"""
from collections import deque
import hashlib
import threading
import time

_LIMIT, _WINDOW, _KEY_CAP = 20, 60.0, 4096
_LOCK = threading.Lock()
_clock = time.monotonic
_BUCKETS: dict[str, deque[float]] = {}


class TopixRateLimited(ValueError):
    pass


async def admit_topix_read(key: str) -> None:
    fingerprint = hashlib.sha256(key.encode("utf-8")).hexdigest()
    with _LOCK:
        now = _clock()
        # Prune inactive keys, never discard a live rate window to make room.
        for item, bucket in list(_BUCKETS.items()):
            while bucket and bucket[0] <= now - _WINDOW:
                bucket.popleft()
            if not bucket:
                del _BUCKETS[item]
        bucket = _BUCKETS.get(fingerprint)
        if bucket is None:
            if len(_BUCKETS) >= _KEY_CAP:
                raise TopixRateLimited("topix_rate_capacity")
            bucket = _BUCKETS[fingerprint] = deque()
        if len(bucket) >= _LIMIT:
            raise TopixRateLimited("topix_rate_limited")
        bucket.append(now)
