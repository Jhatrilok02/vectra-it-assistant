"""Rate limiting keyed by employee id (SSO) or, without SSO, by client IP.

- RateLimiter: in-process sliding window. Correct for one process only.
- RedisRateLimiter: fixed one-minute window shared by every worker and replica
  (INCR + EXPIRE in one round trip). If Redis is unreachable it falls back to the local
  limiter (still limited, never unlimited) and logs the degradation.
"""
from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from threading import Lock

log = logging.getLogger(__name__)


class RateLimiter:
    def __init__(self, limit: int, window_s: float = 60.0):
        self.limit = limit
        self.window = window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def allow(self, key: str, now: float | None = None) -> tuple[bool, float]:
        """Returns (allowed, retry_after_seconds)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] >= self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False, self.window - (now - q[0])
            q.append(now)
            if len(self._hits) > 50_000:  # bound memory under abuse
                for k in [k for k, v in self._hits.items() if not v][:10_000]:
                    del self._hits[k]
            return True, 0.0


class RedisRateLimiter:
    def __init__(self, url: str, limit: int, window_s: int = 60, prefix: str = "vectra:rl"):
        import redis

        self.limit, self.window, self.prefix = limit, int(window_s), prefix
        self._redis = redis.Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5)
        self._fallback = RateLimiter(limit, window_s)
        self._degraded = False

    def allow(self, key: str, now: float | None = None) -> tuple[bool, float]:
        now = time.time() if now is None else now
        bucket = int(now // self.window)
        rkey = f"{self.prefix}:{key}:{bucket}"
        try:
            pipe = self._redis.pipeline()
            pipe.incr(rkey)
            pipe.expire(rkey, self.window * 2)
            count, _ = pipe.execute()
            if self._degraded:
                log.warning("rate_limiter_redis_recovered")
                self._degraded = False
        except Exception as exc:  # noqa: BLE001
            if not self._degraded:
                log.error("rate_limiter_redis_unavailable", extra={"exc_type": type(exc).__name__})
                self._degraded = True
            return self._fallback.allow(key)
        if count > self.limit:
            return False, (bucket + 1) * self.window - now
        return True, 0.0
