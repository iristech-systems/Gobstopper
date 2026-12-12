"""
Simple in-memory token-bucket rate limiter and middleware helpers.

Usage example:
    from gobstopper.utils.rate_limiter import TokenBucketLimiter, rate_limit

    limiter = TokenBucketLimiter(rate=5, capacity=10)  # 5 tokens/sec, burst 10

    @app.get('/limited')
    @rate_limit(limiter, key=lambda req: req.client_ip)
    async def limited(request):
        return {'ok': True}
"""
from __future__ import annotations

import functools
import inspect
import sys
import threading
import time
from collections import OrderedDict
from typing import Callable, Any, Optional

from ..http.problem import problem

_GIL_DISABLED: bool = bool(
    hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled()
)


_REDIS_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])

local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local last = tonumber(data[2])
if tokens == nil or last == nil then
    tokens = capacity
    last = now
end

local elapsed = math.max(0, now - last)
tokens = math.min(capacity, tokens + elapsed * rate)

local allowed = 0
if tokens >= cost then
    tokens = tokens - cost
    allowed = 1
end

redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, ttl)
return allowed
"""


class RedisTokenBucketLimiter:
    """Distributed atomic token-bucket rate limiter backed by Redis/Valkey Lua script.

    Safe across multiple Granian workers and multiple Kubernetes replicas.
    Accepts any ``redis.asyncio.Redis``-compatible client supporting ``eval``.
    """

    def __init__(
        self,
        client: Any,
        rate: float,
        capacity: int,
        *,
        key_prefix: str = "gobstopper:rl:",
        fail_open: bool = True,
    ):
        self.client = client
        self.rate = float(rate)
        self.capacity = int(capacity)
        self.key_prefix = key_prefix
        self.fail_open = fail_open
        self._ttl = max(2, int((self.capacity / self.rate) * 2) + 1) if self.rate > 0 else 60

    async def allow(self, key: str, cost: float = 1.0) -> bool:
        redis_key = f"{self.key_prefix}{key}"
        try:
            res = await self.client.eval(
                _REDIS_TOKEN_BUCKET_LUA,
                1,
                redis_key,
                self.rate,
                self.capacity,
                time.time(),
                float(cost),
                self._ttl,
            )
            return bool(int(res))
        except Exception:
            return self.fail_open


class TokenBucketLimiter:
    def __init__(self, rate: float, capacity: int, max_buckets: int = 100_000):
        """
        rate: tokens added per second
        capacity: maximum number of tokens (burst)
        max_buckets: maximum tracked keys to bound memory under high-cardinality traffic
        """
        self.rate = float(rate)
        self.capacity = int(capacity)
        self.max_buckets = max(1, int(max_buckets))
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._lock: threading.Lock | None = threading.Lock() if _GIL_DISABLED else None
        # maps key -> (tokens, last_ts)

    def _now(self) -> float:
        return time.monotonic()

    def _refill(self, tokens: float, last: float) -> tuple[float, float]:
        now = self._now()
        elapsed = max(0.0, now - last)
        tokens = min(self.capacity, tokens + elapsed * self.rate)
        return tokens, now

    def _evict_if_needed(self, now: float) -> None:
        if len(self._buckets) < self.max_buckets:
            return
        # First drop buckets that are completely refilled (idle >= capacity / rate)
        idle_cutoff = (self.capacity / self.rate) if self.rate > 0 else 60.0
        stale = [
            k for k, (_, last) in self._buckets.items()
            if (now - last) >= idle_cutoff
        ]
        for k in stale:
            self._buckets.pop(k, None)
        while len(self._buckets) >= self.max_buckets:
            self._buckets.popitem(last=False)

    def allow(self, key: str, cost: float = 1.0) -> bool:
        lock = self._lock
        if lock is not None:
            lock.acquire()
        try:
            now = self._now()
            existing = self._buckets.get(key)
            if existing is None:
                self._evict_if_needed(now)
                tokens, last = float(self.capacity), now
            else:
                tokens, last = existing
                self._buckets.move_to_end(key)

            elapsed = max(0.0, now - last)
            tokens = min(self.capacity, tokens + elapsed * self.rate)
            if tokens >= cost:
                tokens -= cost
                self._buckets[key] = (tokens, now)
                return True
            else:
                self._buckets[key] = (tokens, now)
                return False
        finally:
            if lock is not None:
                lock.release()


_PERIOD_SECONDS = {"second": 1, "minute": 60, "hour": 3600}


def _parse_rate_limit(spec: str) -> TokenBucketLimiter:
    """Parse a ``"N/period"`` string into a :class:`TokenBucketLimiter`."""
    try:
        n_str, period = spec.split("/", 1)
        n = int(n_str.strip())
        seconds = _PERIOD_SECONDS[period.strip().lower()]
    except (ValueError, KeyError):
        raise ValueError(
            f"Invalid rate limit spec {spec!r}. "
            "Expected 'N/period' where period is second, minute, or hour."
        )
    return TokenBucketLimiter(rate=n / seconds, capacity=n)


def rate_limit(
    limiter: TokenBucketLimiter | RedisTokenBucketLimiter,
    key: Optional[Callable[[Any], str]] = None,
    cost: float = 1.0,
):
    """Decorator factory supporting both in-memory and async Redis rate limiters."""
    def decorator(handler):
        @functools.wraps(handler)
        async def wrapper(request, *args, **kwargs):
            k = key(request) if key else request.client_ip
            allowed = limiter.allow(k, cost=cost)
            if inspect.isawaitable(allowed):
                allowed = await allowed
            if not allowed:
                return problem("Too Many Requests", 429, retry_after="1")
            return await handler(request, *args, **kwargs)
        return wrapper
    return decorator
