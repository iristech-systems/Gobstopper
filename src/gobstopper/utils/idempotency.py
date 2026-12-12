"""
Idempotency helper for POST endpoints.

Provides a simple in-memory TTL store to deduplicate requests based on
an Idempotency-Key header or provided key argument. Suitable for a single
process. For multi-process deployments, use a shared cache (Redis, etc.).
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import time
import threading
from collections import OrderedDict
from typing import Any, Callable, Optional, Tuple


class _TTLCache:
    def __init__(self, max_entries: int = 10_000):
        self._lock = threading.Lock()
        self._data: OrderedDict[str, Tuple[float, Any]] = OrderedDict()
        self.max_entries = max(1, int(max_entries))

    def _sweep_locked(self, now: float) -> None:
        expired = [k for k, (exp, _) in self._data.items() if exp < now]
        for k in expired:
            self._data.pop(k, None)
        while len(self._data) >= self.max_entries:
            self._data.popitem(last=False)

    def set(self, key: str, value: Any, ttl_seconds: float):
        now = time.time()
        expire_at = now + ttl_seconds
        with self._lock:
            if key not in self._data and len(self._data) >= self.max_entries:
                self._sweep_locked(now)
            self._data[key] = (expire_at, value)
            self._data.move_to_end(key)

    def get(self, key: str) -> Optional[Any]:
        now = time.time()
        with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            expire_at, value = item
            if expire_at < now:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return value

    def exists(self, key: str) -> bool:
        return self.get(key) is not None


_memory_cache = _TTLCache()
_inflight_locks: dict[str, asyncio.Lock] = {}


def _request_scope(request: Any) -> str:
    """Scope idempotency keys by caller identity + method + path to prevent cross-user leaks."""
    method = getattr(request, "method", "")
    path = getattr(request, "path", "")
    sid = getattr(request, "session_id", None)
    if sid:
        principal = f"sid:{sid}"
    else:
        auth = request.headers.get("authorization", "") if hasattr(request, "headers") else ""
        if auth:
            principal = "auth:" + hashlib.sha256(auth.encode("utf-8")).hexdigest()[:16]
        else:
            principal = f"ip:{getattr(request, 'client_ip', 'unknown')}"
    return f"{principal}:{method}:{path}"


def use_idempotency(
    ttl_seconds: float = 60.0,
    scope_fn: Optional[Callable[[Any], str]] = None,
):
    """Decorator to enforce idempotency for handlers.

    Reads key from request headers (Idempotency-Key) or request.args["idempotency_key"].
    Keys are scoped by caller identity + HTTP method + path so different users cannot
    collide or read each other's cached responses. Concurrent in-flight duplicates wait
    for the leader rather than double-executing the handler.
    """
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        async def wrapper(request, *args, **kwargs):
            raw_key = request.headers.get('idempotency-key')
            if not raw_key:
                try:
                    raw_key = (request.args.get('idempotency_key') or [''])[0]
                except Exception:
                    raw_key = None
            if not raw_key:
                return await func(request, *args, **kwargs)

            scope = scope_fn(request) if scope_fn else _request_scope(request)
            scoped_key = f"{scope}:{raw_key}"

            cached = _memory_cache.get(scoped_key)
            if cached is not None:
                return cached

            lock = _inflight_locks.setdefault(scoped_key, asyncio.Lock())
            try:
                async with lock:
                    cached = _memory_cache.get(scoped_key)
                    if cached is not None:
                        return cached
                    result = await func(request, *args, **kwargs)
                    _memory_cache.set(scoped_key, result, ttl_seconds)
                    return result
            finally:
                if not lock.locked() and _inflight_locks.get(scoped_key) is lock:
                    _inflight_locks.pop(scoped_key, None)

        return wrapper
    return decorator


def remember_idempotency(key: str, value: Any, ttl_seconds: float = 60.0):
    """Manually store a result for an idempotency key with TTL."""
    _memory_cache.set(key, value, ttl_seconds)


def get_idempotent(key: str) -> Optional[Any]:
    """Get a cached result for a given idempotency key if present and not expired."""
    return _memory_cache.get(key)
