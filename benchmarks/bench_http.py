"""In-process RSGI hot-path microbenchmark suite for Gobstopper.

Measures pure framework overhead per request (requests/sec and µs/req) against
a raw RSGI baseline so every optimization can be verified deterministically.

Run with:
    .venv/bin/python benchmarks/bench_http.py
"""

from __future__ import annotations

import asyncio
import statistics
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import msgspec

from gobstopper import (
    CORSMiddleware,
    Gobstopper,
    RequestIDMiddleware,
)
from gobstopper.middleware.rust_static import RustStaticMiddleware


class BenchProtocol:
    """Minimal zero-overhead RSGI protocol stub matching Granian's interface."""

    __slots__ = ("_body", "status", "headers", "body")

    def __init__(self, body: bytes = b""):
        self._body = body
        self.status = 0
        self.headers = None
        self.body = b""

    async def __call__(self) -> bytes:
        return self._body

    def response_str(self, status: int, headers, body: str) -> None:
        self.status = status
        self.headers = headers
        self.body = body

    def response_bytes(self, status: int, headers, body: bytes) -> None:
        self.status = status
        self.headers = headers
        self.body = body

    def response_file(self, status: int, headers, path: str) -> None:
        self.status = status
        self.headers = headers
        self.body = path

    def response_file_range(self, status: int, headers, path: str, start: int, end: int) -> None:
        self.status = status
        self.headers = headers
        self.body = path


class BenchHeaders:
    """Mimics Granian's Rust RSGIHeaders case-insensitive wrapper."""

    __slots__ = ("_data",)

    def __init__(self, data: dict[str, str]):
        self._data = {k.lower(): v for k, v in data.items()}

    def get(self, key: str, default=None):
        return self._data.get(key.lower(), default)

    def __getitem__(self, key: str):
        return self._data[key.lower()]

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key.lower() in self._data

    def items(self):
        return self._data.items()

    def keys(self):
        return self._data.keys()


class ItemIn(msgspec.Struct):
    id: int
    name: str
    price: float
    tags: list[str]


async def raw_rsgi_json(scope, protocol):
    protocol.response_bytes(
        200,
        [("content-type", "application/json")],
        msgspec.json.encode({"hello": "world", "ok": True}),
    )


async def bench_case(name: str, fn, iterations: int = 20_000, rounds: int = 5):
    # Warmup
    for _ in range(500):
        await fn()

    samples_rps = []
    for _ in range(rounds):
        t0 = time.perf_counter()
        for _ in range(iterations):
            await fn()
        elapsed = time.perf_counter() - t0
        samples_rps.append(iterations / elapsed)

    med_rps = statistics.median(samples_rps)
    us_per_req = 1_000_000.0 / med_rps
    print(f"{name:<36} {med_rps:>11,.0f} req/s   ({us_per_req:>6.2f} µs/req)")
    return med_rps


async def main():
    print("=" * 68)
    print("Gobstopper RSGI Hot-Path Benchmark (in-process, single worker)")
    print("=" * 68)

    # 0. Raw RSGI ceiling
    scope_json = SimpleNamespace(
        proto="http",
        method="GET",
        path="/json",
        query_string="",
        headers=BenchHeaders({"host": "localhost", "accept": "application/json"}),
        client=("127.0.0.1", 12345),
    )
    proto = BenchProtocol()
    await bench_case("0. Raw RSGI JSON (ceiling)", lambda: raw_rsgi_json(scope_json, proto))

    # Build app without middleware
    app = Gobstopper("bench", debug=False, health_check=False)

    @app.get("/json")
    async def get_json(request):
        return {"hello": "world", "ok": True}

    @app.get("/text")
    async def get_text(request):
        return "Hello, World!"

    @app.get("/users/<int:user_id>")
    async def get_user(request, user_id: int):
        return {"user_id": user_id}

    @app.get("/orders/<uuid:order_id>")
    async def get_order(request, order_id):
        return {"order_id": str(order_id)}

    @app.post("/items")
    async def create_item(request, item: ItemIn):
        return {"id": item.id, "name": item.name}

    await app._ensure_startup_complete()

    # 1. Static JSON route
    await bench_case("1. Static JSON (no mw)", lambda: app.__rsgi__(scope_json, proto))

    # 2. Static text route
    scope_text = SimpleNamespace(
        proto="http",
        method="GET",
        path="/text",
        query_string="",
        headers=BenchHeaders({"host": "localhost"}),
        client=("127.0.0.1", 12345),
    )
    await bench_case("2. Static text (no mw)", lambda: app.__rsgi__(scope_text, proto))

    # 3. Dynamic int route
    scope_int = SimpleNamespace(
        proto="http",
        method="GET",
        path="/users/123456",
        query_string="",
        headers=BenchHeaders({"host": "localhost"}),
        client=("127.0.0.1", 12345),
    )
    await bench_case("3. Dynamic <int> route", lambda: app.__rsgi__(scope_int, proto))

    # 4. Dynamic UUID route
    scope_uuid = SimpleNamespace(
        proto="http",
        method="GET",
        path="/orders/550e8400-e29b-41d4-a716-446655440000",
        query_string="",
        headers=BenchHeaders({"host": "localhost"}),
        client=("127.0.0.1", 12345),
    )
    await bench_case("4. Dynamic <uuid> route", lambda: app.__rsgi__(scope_uuid, proto))

    # 5. POST JSON msgspec.Struct validation
    post_body = msgspec.json.encode(
        {"id": 99, "name": "Widget", "price": 19.99, "tags": ["a", "b"]}
    )
    scope_post = SimpleNamespace(
        proto="http",
        method="POST",
        path="/items",
        query_string="",
        headers=BenchHeaders(
            {"host": "localhost", "content-type": "application/json"}
        ),
        client=("127.0.0.1", 12345),
    )
    proto_post = BenchProtocol(post_body)
    await bench_case("5. POST msgspec.Struct", lambda: app.__rsgi__(scope_post, proto_post))

    # 6. App with 2 enterprise middleware (RequestID + CORS)
    app_mw = Gobstopper("bench_mw", debug=False, health_check=False)
    app_mw.add_middleware(RequestIDMiddleware(), priority=100)
    app_mw.add_middleware(
        CORSMiddleware(origins=["https://app.example.com"], allow_credentials=True),
        priority=90,
    )

    @app_mw.get("/json")
    async def get_json_mw(request):
        return {"hello": "world", "ok": True}

    await app_mw._ensure_startup_complete()
    scope_mw = SimpleNamespace(
        proto="http",
        method="GET",
        path="/json",
        query_string="",
        headers=BenchHeaders(
            {
                "host": "localhost",
                "origin": "https://app.example.com",
                "x-request-id": "req-1234567890",
            }
        ),
        client=("127.0.0.1", 12345),
    )
    await bench_case("6. Static JSON + 2 middleware", lambda: app_mw.__rsgi__(scope_mw, proto))

    # 7. RustStaticMiddleware serving a small cached asset
    with TemporaryDirectory() as tmp:
        static_dir = Path(tmp)
        (static_dir / "app.12345678.js").write_text("console.log('gobstopper');" * 50)
        app_static = Gobstopper("bench_static", debug=False, health_check=False)
        app_static.add_middleware(RustStaticMiddleware(str(static_dir), url_prefix="/static"))
        await app_static._ensure_startup_complete()
        scope_static = SimpleNamespace(
            proto="http",
            method="GET",
            path="/static/app.12345678.js",
            query_string="",
            headers=BenchHeaders({"host": "localhost"}),
            client=("127.0.0.1", 12345),
        )
        await bench_case(
            "7. RustStaticMiddleware (1.2KB)",
            lambda: app_static.__rsgi__(scope_static, proto),
            iterations=5_000,
        )


if __name__ == "__main__":
    asyncio.run(main())
