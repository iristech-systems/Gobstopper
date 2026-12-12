"""MCP Middleware for cross-cutting concerns (logging, rate limiting, caching, error handling).

Wired directly into ``MCPServer.handle_request()`` via ``server.add_middleware(...)``.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import msgspec


@dataclass
class MiddlewareContext:
    """Context passed through MCP middleware chains."""

    method: str
    params: dict[str, Any]
    source: str = "client"
    auth: Any = None

    @property
    def tool_name(self) -> str | None:
        if self.method == "tools/call":
            return self.params.get("name")
        return None

    @property
    def resource_uri(self) -> str | None:
        if self.method == "resources/read":
            return self.params.get("uri")
        return None


MiddlewareHandler = Callable[[MiddlewareContext, Callable[[], Any]], Any]


class MCPRequestLogger:
    """Middleware for logging MCP requests with latency."""

    def __init__(self, logger: Any = None, log_level: str = "info") -> None:
        self.logger = logger
        self.log_level = log_level

    async def __call__(
        self, context: MiddlewareContext, next_handler: Callable[[], Any]
    ) -> Any:
        start = time.perf_counter()
        if self.logger:
            getattr(self.logger, self.log_level)(
                f"MCP {context.method} tool={context.tool_name} uri={context.resource_uri}"
            )
        try:
            result = await next_handler()
            if self.logger:
                duration = time.perf_counter() - start
                self.logger.info(f"MCP {context.method} completed in {duration:.3f}s")
            return result
        except Exception as e:
            if self.logger:
                duration = time.perf_counter() - start
                self.logger.error(
                    f"MCP {context.method} failed after {duration:.3f}s: {e}"
                )
            raise


class MCPRateLimiter:
    """Bounded sliding-window rate limiter for MCP tool calls (per tool or per caller)."""

    def __init__(
        self,
        calls_per_minute: int = 60,
        calls_per_hour: int = 1000,
        *,
        max_keys: int = 10_000,
        key_fn: Callable[[MiddlewareContext], str] | None = None,
    ) -> None:
        self.calls_per_minute = calls_per_minute
        self.calls_per_hour = calls_per_hour
        self.max_keys = max(1, max_keys)
        self.key_fn = key_fn
        self._minute_buckets: OrderedDict[str, list[float]] = OrderedDict()
        self._hour_buckets: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = asyncio.Lock()

    async def __call__(
        self, context: MiddlewareContext, next_handler: Callable[[], Any]
    ) -> Any:
        if context.method != "tools/call":
            return await next_handler()

        tool_name = context.tool_name or ""
        if self.key_fn is not None:
            bucket_key = self.key_fn(context)
        elif context.auth is not None and getattr(context.auth, "user_id", None):
            bucket_key = f"{context.auth.user_id}:{tool_name}"
        else:
            bucket_key = tool_name

        now = time.monotonic()

        async with self._lock:
            if bucket_key not in self._minute_buckets and len(self._minute_buckets) >= self.max_keys:
                self._minute_buckets.popitem(last=False)
            if bucket_key not in self._hour_buckets and len(self._hour_buckets) >= self.max_keys:
                self._hour_buckets.popitem(last=False)

            minute_bucket = [
                t for t in self._minute_buckets.get(bucket_key, ()) if now - t < 60.0
            ]
            if len(minute_bucket) >= self.calls_per_minute:
                self._minute_buckets[bucket_key] = minute_bucket
                raise ValueError(
                    f"Rate limit exceeded for tool '{tool_name}' ({self.calls_per_minute} calls/minute)"
                )

            hour_bucket = [
                t for t in self._hour_buckets.get(bucket_key, ()) if now - t < 3600.0
            ]
            if len(hour_bucket) >= self.calls_per_hour:
                self._hour_buckets[bucket_key] = hour_bucket
                raise ValueError(
                    f"Rate limit exceeded for tool '{tool_name}' ({self.calls_per_hour} calls/hour)"
                )

            minute_bucket.append(now)
            hour_bucket.append(now)
            self._minute_buckets[bucket_key] = minute_bucket
            self._hour_buckets[bucket_key] = hour_bucket
            self._minute_buckets.move_to_end(bucket_key)
            self._hour_buckets.move_to_end(bucket_key)

        return await next_handler()


class MCPCache:
    """Bounded LRU TTL cache for MCP tool calls and resource reads.

    Uses canonical ``msgspec.json`` key hashing so nested dicts/lists never raise ``TypeError``.
    """

    def __init__(self, ttl: int = 300, *, max_entries: int = 1024) -> None:
        self.ttl = ttl
        self.max_entries = max(1, max_entries)
        self._cache: OrderedDict[str, tuple[Any, float]] = OrderedDict()
        self._lock = asyncio.Lock()

    def _make_key(self, context: MiddlewareContext) -> str:
        user_scope = (
            getattr(context.auth, "user_id", None)
            if context.auth is not None
            else None
        )
        raw = msgspec.json.encode(
            {"u": user_scope, "m": context.method, "p": context.params},
            order="sorted",
        )
        return hashlib.sha256(raw).hexdigest()

    async def __call__(
        self, context: MiddlewareContext, next_handler: Callable[[], Any]
    ) -> Any:
        if context.method not in ("tools/call", "resources/read"):
            return await next_handler()

        key = self._make_key(context)
        now = time.monotonic()

        async with self._lock:
            entry = self._cache.get(key)
            if entry is not None:
                result, expires = entry
                if now < expires:
                    self._cache.move_to_end(key)
                    return result
                self._cache.pop(key, None)

        result = await next_handler()

        # Do not cache error tool results
        if isinstance(result, dict) and result.get("isError"):
            return result

        async with self._lock:
            if key not in self._cache and len(self._cache) >= self.max_entries:
                self._cache.popitem(last=False)
            self._cache[key] = (result, now + self.ttl)
            self._cache.move_to_end(key)

        return result


class MCPErrorHandler:
    """Middleware for converting unhandled exceptions into consistent MCP responses."""

    def __init__(self, mask_details: bool = True) -> None:
        self.mask_details = mask_details

    async def __call__(
        self, context: MiddlewareContext, next_handler: Callable[[], Any]
    ) -> Any:
        try:
            return await next_handler()
        except Exception as e:
            msg = "Internal error" if self.mask_details else str(e)
            if context.method == "tools/call":
                return {"content": [{"type": "text", "text": msg}], "isError": True}
            raise


class MiddlewareChain:
    """Executes an ordered list of MCP middleware around a final handler."""

    def __init__(self, middlewares: list[MiddlewareHandler] | None = None) -> None:
        self._middlewares: list[MiddlewareHandler] = list(middlewares or ())

    def add(self, middleware: MiddlewareHandler) -> MiddlewareChain:
        self._middlewares.append(middleware)
        return self

    async def execute(
        self, context: MiddlewareContext, handler: Callable[[], Any]
    ) -> Any:
        async def final() -> Any:
            return await handler()

        call_next = final
        for mw in reversed(self._middlewares):

            def _wrap(
                m: MiddlewareHandler, nxt: Callable[[], Any]
            ) -> Callable[[], Any]:
                async def _step() -> Any:
                    return await m(context, nxt)

                return _step

            call_next = _wrap(mw, call_next)

        return await call_next()


__all__ = [
    "MiddlewareContext",
    "MiddlewareHandler",
    "MCPRequestLogger",
    "MCPRateLimiter",
    "MCPCache",
    "MCPErrorHandler",
    "MiddlewareChain",
]
