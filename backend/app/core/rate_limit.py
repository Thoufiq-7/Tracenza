"""Token-bucket rate limiter backed by Redis when available, with thread-safe in-memory fallback."""

import logging
import threading
import time

from app.core.config import IS_WORKERS, settings
from app.core.redis import redis_client

logger = logging.getLogger(__name__)

_LUA_TOKEN_BUCKET = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local data = redis.call('HMGET', key, 'tokens', 'last')
local tokens = tonumber(data[1])
local last = tonumber(data[2])
if tokens == nil or last == nil then
    tokens = capacity
    last = now
else
    tokens = math.min(capacity, tokens + (now - last) * refill)
    last = now
end
if tokens < 1 then
    redis.call('HSET', key, 'tokens', tokens, 'last', last)
    redis.call('EXPIRE', key, ttl)
    return 0
end
redis.call('HSET', key, 'tokens', tokens - 1, 'last', last)
redis.call('EXPIRE', key, ttl)
return 1
"""


class TokenBucket:
    def __init__(self, capacity: int, refill_per_second: float, name: str = "login"):
        self.capacity = capacity
        self.refill = refill_per_second
        self.name = name
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def _use_redis(self) -> bool:
        return (
            redis_client is not None
            and not IS_WORKERS
            and settings.ENVIRONMENT.lower() != "test"
        )

    def allow(self, key: str) -> bool:
        if self._use_redis():
            try:
                ttl = max(int(self.capacity / max(self.refill, 1e-6)) + 60, 120)
                allowed = redis_client.eval(
                    _LUA_TOKEN_BUCKET,
                    1,
                    f"ratelimit:{self.name}:{key}",
                    self.capacity,
                    self.refill,
                    time.time(),
                    ttl,
                )
                return bool(int(allowed))
            except Exception as e:
                if settings.is_production:
                    logger.warning(f"Redis rate limiter unavailable ({e}); using local fallback.")

        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.capacity), now))
            tokens = min(self.capacity, tokens + (now - last) * self.refill)
            if tokens < 1:
                self._buckets[key] = (tokens, now)
                return False
            self._buckets[key] = (tokens - 1, now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
        if self._use_redis():
            try:
                keys = list(redis_client.scan_iter(match=f"ratelimit:{self.name}:*"))
                if keys:
                    redis_client.delete(*keys)
            except Exception:
                pass


# 10 attempts, then one more every 30 seconds
login_limiter = TokenBucket(capacity=10, refill_per_second=1 / 30, name="login")
