"""GIL-free dynamic HTTP response compression middleware (Zstandard, Brotli, Gzip, Deflate).

Uses Gobstopper's Rust Core (``gobstopper._core.compress_bytes`` and
``negotiate_encoding``) to compress HTTP responses completely off the Python GIL.
Large responses (>= ``thread_offload_bytes``) are additionally offloaded to a
worker thread so the asyncio event loop remains responsive during multi-megabyte
compression. Gracefully falls back to stdlib ``gzip`` if Rust Core is unavailable.
"""

from __future__ import annotations

import asyncio
import gzip
from collections.abc import Iterable
from typing import Any

from ..http.response import FileResponse, Response, StreamResponse

try:
    from .._core import compress_bytes as _rs_compress_bytes
    from .._core import negotiate_encoding as _rs_negotiate_encoding
except ImportError:  # pragma: no cover - pure Python fallback
    _rs_compress_bytes = None
    _rs_negotiate_encoding = None

_INCOMPRESSIBLE_PREFIXES: tuple[str, ...] = (
    "image/",
    "video/",
    "audio/",
    "font/",
)
_INCOMPRESSIBLE_TYPES: frozenset[str] = frozenset(
    {
        "application/gzip",
        "application/x-gzip",
        "application/zip",
        "application/x-bzip2",
        "application/x-xz",
        "application/zstd",
        "application/pdf",
        "application/octet-stream",
        "text/event-stream",
    }
)


def _py_negotiate_gzip(accept_encoding: str) -> str | None:
    for item in accept_encoding.split(","):
        parts = item.split(";")
        tok = parts[0].strip().lower()
        if tok not in ("gzip", "*"):
            continue
        q = 1.0
        for p in parts[1:]:
            ps = p.strip().lower()
            if ps.startswith("q="):
                try:
                    q = float(ps[2:])
                except ValueError:
                    q = 0.0
        if q > 0.0:
            return "gzip"
    return None


def _append_vary(headers: dict[str, str], value: str) -> None:
    existing_key = None
    for k in headers:
        if k.lower() == "vary":
            existing_key = k
            break
    if existing_key is None:
        headers["Vary"] = value
        return
    current = headers[existing_key]
    tokens = [t.strip().lower() for t in current.split(",")]
    if value.lower() not in tokens and "*" not in tokens:
        headers[existing_key] = f"{current}, {value}"


class CompressionMiddleware:
    """HTTP response compression middleware backed by GIL-free Rust zstd/brotli/gzip.

    Example::

        from gobstopper.middleware import CompressionMiddleware

        app.add_middleware(
            CompressionMiddleware(minimum_size=1024, encodings=("zstd", "br", "gzip")),
            priority=70,
        )
    """

    def __init__(
        self,
        *,
        minimum_size: int = 1024,
        encodings: Iterable[str] = ("zstd", "br", "gzip"),
        level: int = 0,
        thread_offload_bytes: int = 65_536,
    ) -> None:
        self.minimum_size = max(0, int(minimum_size))
        self.encodings: list[str] = [e.lower() for e in encodings]
        self.level = int(level)
        self.thread_offload_bytes = max(1, int(thread_offload_bytes))

    @staticmethod
    def _is_compressible_type(content_type: str) -> bool:
        mime = content_type.split(";", 1)[0].strip().lower()
        if not mime:
            return True
        if mime in _INCOMPRESSIBLE_TYPES:
            return False
        return not mime.startswith(_INCOMPRESSIBLE_PREFIXES)

    async def __call__(self, request: Any, next_handler: Any) -> Any:
        response = await next_handler(request)

        # Skip streaming (SSE), zero-copy FileResponse, or non-Response objects
        if not isinstance(response, Response) or isinstance(
            response, StreamResponse | FileResponse
        ):
            return response

        if response.status in (204, 304) or response.status < 200:
            return response

        # Do not double-compress responses with an existing Content-Encoding
        if any(k.lower() == "content-encoding" for k in response.headers):
            return response

        accept_encoding = request.headers.get("accept-encoding", "")
        if not accept_encoding:
            return response

        if _rs_negotiate_encoding is not None:
            chosen = _rs_negotiate_encoding(accept_encoding, self.encodings)
        elif "gzip" in self.encodings:
            chosen = _py_negotiate_gzip(accept_encoding)
        else:
            chosen = None

        if not chosen:
            return response

        # Always add Vary: Accept-Encoding when encoding negotiation applies
        ctype = ""
        for k, v in response.headers.items():
            if k.lower() == "content-type":
                ctype = v
                break
        if not self._is_compressible_type(ctype):
            return response

        raw_body = (
            response.body.encode("utf-8")
            if isinstance(response.body, str)
            else response.body
        )
        if not isinstance(raw_body, bytes | bytearray) or len(raw_body) < self.minimum_size:
            return response

        if _rs_compress_bytes is not None:
            if len(raw_body) >= self.thread_offload_bytes:
                compressed = await asyncio.to_thread(
                    _rs_compress_bytes, raw_body, chosen, self.level
                )
            else:
                compressed = _rs_compress_bytes(raw_body, chosen, self.level)
        else:
            lvl = self.level if 1 <= self.level <= 9 else 5
            compressed = await asyncio.to_thread(gzip.compress, raw_body, lvl)

        # Only ship compressed bytes if they actually shrink the payload
        if len(compressed) >= len(raw_body):
            return response

        response.body = compressed
        response.headers["Content-Encoding"] = chosen
        response.headers["Content-Length"] = str(len(compressed))
        _append_vary(response.headers, "Accept-Encoding")
        return response


__all__ = ["CompressionMiddleware"]
