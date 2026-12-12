# Gobstopper Web Framework 🍬

> *"Like Willy Wonka's Everlasting Gobstopper — a simple wrapper that delivers a complete multi-course meal."*

An **enterprise-grade, Rust-accelerated async web framework** built natively for **Granian's RSGI** interface. Gobstopper combines Flask-like ergonomics with bare-metal RSGI throughput (**~99.9% of raw Granian**), defense-in-depth security defaults, **OpenAPI 3.1 / 3.2**, **Model Context Protocol (MCP `2026-07-28`)**, and horizontal multi-worker Redis & PostgreSQL backends.

---

## ⚡ Performance (v0.6.0 Verified Benchmarks)

### Live Granian RSGI HTTP/1.1 (`benchmarks/bench_granian_live.py`)
Single worker, `uvloop`, 32 concurrent keep-alive connections, macOS ARM64, Python 3.12:

| Endpoint | Throughput | p99 Latency | vs. Raw Granian |
| --- | ---: | ---: | ---: |
| **Raw Granian RSGI `/json`** (bare-metal ceiling) | **85,623 req/s** | 0.54 ms | 100.0% |
| **Gobstopper `/json`** (static JSON) | **85,501 req/s** | 0.55 ms | **99.9%** |
| **Gobstopper `/users/<int:id>`** (Rust Core v2) | **85,579 req/s** | 0.55 ms | **99.9%** |
| **Gobstopper `/items/<uuid:uid>`** (Rust Core v2) | **84,972 req/s** | 0.56 ms | **99.2%** |
| **Gobstopper `POST /echo`** (`msgspec.Struct` decode) | **81,568 req/s** | 0.61 ms | **95.3%** |

### In-Process RSGI Hot Path (`benchmarks/bench_http.py`)

| Scenario | Throughput | Latency / req |
| --- | ---: | ---: |
| Static plaintext (zero middleware) | **1,502,743 req/s** | 0.67 µs |
| Static JSON (zero middleware) | **1,309,740 req/s** | 0.76 µs |
| Dynamic `<int:id>` route (Rust Core v2) | **736,097 req/s** | 1.36 µs |
| `POST` `msgspec.Struct` validation | **505,639 req/s** | 1.98 µs |
| Dynamic `<uuid:uid>` route (Rust Core v2) | **445,190 req/s** | 2.25 µs |
| Static JSON + 2 middleware (compiled chain) | **408,845 req/s** | 2.45 µs |
| `RustStaticMiddleware` (1.2 KB, GIL-free cached) | **208,252 req/s** | 4.80 µs |

### GIL-Free Rust Core Primitives (`gobstopper._core`, `gil_used = false`)

| Operation (off the GIL via `py.allow_threads`) | Latency | Throughput |
| --- | ---: | ---: |
| `zstd` compression (100 KB JSON → 0.08 KB) | **0.009 ms** | **10.9 GB/s** |
| `br` Brotli compression (100 KB JSON → 0.07 KB) | **0.094 ms** | **1.03 GB/s** |
| `gzip` compression (100 KB JSON → 0.43 KB) | **0.101 ms** | **960 MB/s** |
| Pre-allocation JSON depth guard (100 KB JSON) | **0.108 ms** | **904 MB/s** |
| SIMD `memchr` multipart upload parser (10 MB) | **0.925 ms** | **10.8 GB/s** |

---

## 🆕 Highlights in 0.6.0

- **Rust Core v2 & Free-Threaded Python (`gil_used = false`)**: PyO3 `0.24` extension ready for PEP 703 free-threaded Python (`3.13t`/`3.14t`), with O(1) static + backtracking typed dynamic trie router (`int`/`float`/`uuid`/`date`/`str`/`path` + `QUERY`), GIL-free SHA-256 static serving, GIL-free `CompressionMiddleware` (`zstd`/`br`/`gzip`), SIMD multipart upload parser, pre-allocation JSON depth DoS scanner, and GIL-free OWASP Argon2id / HMAC-SHA256 crypto helpers.
- **Zero-Overhead RSGI Dispatch**: Pre-compiled per-route middleware & handler pipelines dispatched synchronously from `__rsgi__`, standardized on `__slots__` and `msgspec.json`.
- **Enterprise Security Lockdown**: Signed cookies by default (`sign_session_id=True`), fail-closed production `Config` validation, CIDR-aware `trusted_proxies`, streaming `max_body_bytes` & iterative `max_json_depth`, canonical symlink-safe static serving, CRLF/XSS/DNS-rebinding defenses, and opt-in Mission Control Dashboard.
- **Typed HTTP Primitives & OpenAPI 3.1 / 3.2**: Single-source-of-truth `Query`, `Header`, `Cookie`, `Path`, `Body` descriptors with runtime RFC 9457 (`422`) validation, shared JSON Schema 2020-12 `SchemaEngine`, `QUERY` HTTP method, streaming `itemSchema` (SSE / JSONL), `webhooks`, and built-in **Scalar**, ReDoc, and Stoplight Elements UIs.
- **Latest MCP (`2025-11-25` & `2026-07-28`)**: Stateless Core + Streamable HTTP (JSON & SSE progress/log streaming), auto-generated `inputSchema`/`outputSchema` + `structuredContent`, `ToolAnnotations`, `MCPContext`, OAuth 2.1 + RFC 9728 Protected Resource Metadata, `Origin` DNS-rebinding defense, opt-in MCP Tasks extension, and `mcp.expose_routes(app)` OpenAPI-to-MCP projection.
- **Multi-Worker Distributed Backends**: `RedisTokenBucketLimiter` (atomic Lua), `AsyncRedisCacheStore` (L2 + `SCAN` invalidation), `PostgresTaskStorage` (`SELECT ... FOR UPDATE SKIP LOCKED`), and `RedisPubSubBroker` for cross-worker WebSockets.
- **Built-in Observability & Error Tracking**: `ObservabilityMiddleware` (W3C `traceparent`, optional OpenTelemetry SERVER spans, structured JSON access logs, low-cardinality Prometheus `/metrics`) and native RSGI `SentryMiddleware` (`gobstopper[sentry]`) with per-request isolated scopes, distributed `sentry-trace`/`baggage` tracing, and redacted request headers.

---

## 📦 Installation

Gobstopper keeps its core dependency footprint minimal (`granian`, `msgspec`, `loguru`, `markupsafe`, `uvloop`/`winloop`) and gates specialized features behind optional extras:

```bash
# Core framework (RSGI + Rust Core + OpenAPI + MCP + Observability)
uv add gobstopper

# Multi-worker enterprise stack (Redis + PostgreSQL + OpenTelemetry)
uv add "gobstopper[redis,postgres,otel]"

# Full batteries-included stack
uv add "gobstopper[all]"
```

| Extra | Packages | Use Case |
| --- | --- | --- |
| `redis` | `redis>=5.0` | Distributed sessions, rate limiter, L2 cache, WebSocket Pub/Sub |
| `postgres` | `asyncpg>=0.29` | Distributed `SKIP LOCKED` task queue & SQL sessions |
| `otel` | `opentelemetry-api>=1.25` | OpenTelemetry SERVER spans in `ObservabilityMiddleware` |
| `sentry` | `sentry-sdk>=2.0` | Native RSGI error tracking & distributed tracing (`SentryMiddleware`) |
| `templates` | `jinja2>=3.1` | Async Jinja2 template rendering |
| `tasks` | `duckdb>=0.9` | Local single-node embedded persistent task queue |
| `cli` | `click>=8.0` | `gobstopper run`, `init`, `generate`, and migration CLI |
| `dashboard` | `pyecharts`, `psutil`, `aiohttp` | Opt-in Mission Control UI (`/_gobstopper`) |
| `charts` | `pyecharts>=2.0` | Server-side chart builders |
| `eda` | `surrealengine>=1.0.1` | SurrealDB event store & L2 cache |
| `reload` | `granian[reload]>=2.7` | Development hot-reload server |
| `dev` | `pytest`, `ruff`, `mypy`, `maturin`, `httpx` | Testing, linting, and building Rust Core v2 |

---

## 🚀 Quick Start: Typed API + OpenAPI 3.2 + Scalar

```python
from typing import Annotated
import msgspec
from gobstopper import Body, Gobstopper, Header, Path, Query
from gobstopper.extensions.openapi import attach_openapi, response


class CreateOrder(msgspec.Struct):
    sku: Annotated[str, msgspec.Meta(min_length=2, max_length=64)]
    qty: Annotated[int, msgspec.Meta(ge=1, le=1000)]


class OrderOut(msgspec.Struct):
    order_id: str
    org_id: int
    sku: str
    qty: int


class OrderEvent(msgspec.Struct):
    kind: str
    order_id: str


app = Gobstopper(__name__)

# Mounts /openapi.json, /scalar, /redoc, and /elements
attach_openapi(
    app,
    title="Orders API",
    version="1.0.0",
    openapi="3.2.0",
    include_mode="auto",
)


@app.post("/orgs/<int:org_id>/orders")
async def create_order(
    request,
    org_id: Annotated[int, Path(ge=1, description="Organization ID")],
    payload: Annotated[CreateOrder, Body(description="Order payload")],
    dry_run: Annotated[bool, Query(description="Validate without persisting")] = False,
    tenant: Annotated[str, Header(alias="X-Tenant-ID", min_length=2)] = "default",
) -> OrderOut:
    """Create a new order for an organization."""
    return OrderOut(order_id="ord_001", org_id=org_id, sku=payload.sku, qty=payload.qty)


@app.query("/orders/search")
async def search_orders(request, filters: CreateOrder) -> list[OrderOut]:
    """OpenAPI 3.2 safe & idempotent QUERY search with typed body."""
    return []


@app.get("/orders/stream")
@response(200, description="Live order SSE stream", item_model=OrderEvent)
async def stream_orders(request):
    """Documents individual SSE events via OpenAPI 3.2 itemSchema."""
    ...
```

Run with Granian:

```bash
granian --interface rsgi --loop uvloop --workers 4 --no-access-log app:app
# or via CLI:
gobstopper run app:app -w 4
```

---

## 🤖 Model Context Protocol (MCP `2026-07-28` & `2025-11-25`)

Gobstopper ships a native RSGI MCP server with **Stateless Core (`2026-07-28`)**, **Streamable HTTP** (JSON + SSE progress/log streaming), **structured outputs** (`outputSchema` + `structuredContent`), **OAuth 2.1 / RFC 9728 Protected Resource Metadata**, mandatory `Origin` DNS-rebinding defense, and an **OpenAPI-to-MCP route bridge**:

```python
import msgspec
from gobstopper import Gobstopper
from gobstopper.extensions.mcp import (
    MCP,
    MCPContext,
    OAuthBearerAuth,
    OAuthProtectedResourceConfig,
)


class TicketSummary(msgspec.Struct):
    ticket_id: str
    priority: str
    status: str


app = Gobstopper(__name__)
mcp = MCP(app, name="support-mcp", title="Support MCP Server")


@mcp.tool(title="Lookup Ticket", read_only=True, idempotent=True)
async def get_ticket(ticket_id: str, ctx: MCPContext) -> TicketSummary:
    """Fetch a support ticket by ID."""
    await ctx.report_progress(0.5, total=1.0, message="Querying database")
    return TicketSummary(ticket_id=ticket_id, priority="high", status="open")


# Optional: project typed Gobstopper HTTP routes directly as MCP tools
mcp.expose_routes(app, prefixes=["/orgs"])

# Optional: enable MCP Tasks extension for long-running tool calls
mcp.enable_tasks(app.task_queue)

# Optional: OAuth 2.1 + RFC 9728 /.well-known/oauth-protected-resource
prm = OAuthProtectedResourceConfig(
    resource="https://api.example.com/mcp",
    authorization_servers=["https://idp.example.com"],
    scopes_supported=["mcp:read", "mcp:write"],
)
oauth = OAuthBearerAuth(verify_jwt_fn, resource_config=prm, required_scopes={"mcp:read"})

# Mount Streamable HTTP (POST/GET/DELETE) on the same Granian RSGI server
mcp.mount(app, path="/mcp", auth=oauth, allowed_origins=["https://app.example.com"])
```

For local clients (Claude Desktop, Cursor, VS Code), use the persistent single-loop async STDIO transport:

```python
if __name__ == "__main__":
    mcp.run(transport="stdio")
```

---

## 🛡️ Enterprise Production Setup

### Config Fail-Fast, Security, Observability & Readiness

```python
import os
from gobstopper import (
    CompressionMiddleware,
    Config,
    CORSConfig,
    CORSMiddleware,
    Gobstopper,
    LimitsMiddleware,
    ObservabilityMiddleware,
    RequestIDMiddleware,
    SecurityConfig,
    SecurityMiddleware,
    hash_password_async,
    verify_password_async,
)

cfg = Config(
    env="production",
    security=SecurityConfig(
        secret_key=os.environ["APP_SECRET_KEY"],  # Fail-fast if missing in production
        trust_forwarded_headers=True,
        trusted_proxies=["10.0.0.0/8"],
    ),
    cors=CORSConfig(
        enabled=True,
        allow_origins=["https://app.example.com"],
        allow_credentials=True,
    ),
)

app = Gobstopper(__name__, config=cfg)

# Outermost -> innermost middleware priorities
app.add_middleware(RequestIDMiddleware(), priority=100)
obs = ObservabilityMiddleware(service_name="orders-api", access_log=True)
app.add_middleware(obs, priority=95)
obs.mount_metrics(app, path="/metrics", auth_token=os.environ.get("METRICS_TOKEN"))

# Optional native RSGI Sentry integration (pip install "gobstopper[sentry]")
# app.add_middleware(init_sentry(dsn=os.environ["SENTRY_DSN"], traces_sample_rate=0.2), priority=96)

app.add_middleware(LimitsMiddleware(max_body_bytes=2_000_000, timeout_s=15.0), priority=90)
app.add_middleware(
    CORSMiddleware(origins=["https://app.example.com"], allow_credentials=True),
    priority=85,
)
app.add_middleware(
    SecurityMiddleware(secret_key=cfg.security.secret_key, enable_csrf=True),
    priority=80,
)
app.add_middleware(
    CompressionMiddleware(minimum_size=1024, encodings=("zstd", "br", "gzip")),
    priority=70,
)


# Custom async/sync dependency probes exposed on GET /ready (with timeouts)
app.add_readiness_check("postgres", check_pg_pool, timeout=2.0)
app.add_readiness_check("redis", check_redis_ping, timeout=1.0)
```

### Multi-Worker Distributed Backends (Redis & PostgreSQL)

All horizontal state primitives work across multi-worker Granian deployments and Kubernetes replicas:

```python
from gobstopper import (
    AsyncRedisCacheStore,
    CacheFacade,
    MemoryCacheStore,
    PostgresTaskStorage,
    RedisPubSubBroker,
    RedisTokenBucketLimiter,
    TaskQueue,
    WebSocketManager,
    rate_limit,
)

# 1. Atomic distributed rate limiting (Redis Lua token bucket)
limiter = RedisTokenBucketLimiter(redis_client, rate=20, capacity=40, fail_open=True)

@app.get("/api/search")
@rate_limit(limiter, key=lambda req: req.client_ip)
async def search(request):
    return {"results": []}

# 2. L1 Memory + L2 Async Redis cache with singleflight & SCAN invalidation
cache = CacheFacade(
    l1=MemoryCacheStore(max_entries=10_000),
    l2=AsyncRedisCacheStore(redis_client),
    cache_enabled=True,
    cache_l2_enabled=True,
)

# 3. Multi-worker PostgreSQL task queue (SELECT ... FOR UPDATE SKIP LOCKED)
pg_tasks = PostgresTaskStorage(asyncpg_pool, table="public.app_tasks")
queue = TaskQueue(enabled=True, storage_factory=lambda: pg_tasks)

# 4. Cross-worker WebSocket broadcasts via Redis Pub/Sub
ws_manager = WebSocketManager()
ws_manager.attach_broker(RedisPubSubBroker(redis_client))
```

---

## 🔄 Additional Batteries Included

- **Datastar SSE & HTML**: `Datastar`, `datastar_response`, `SSEStream`, and vendored `gobstopper.html` builder (`raw_html`, `raw_js`, `raw_css`).
- **Async File Uploads**: `await file.save_async(path)` with hardened `secure_filename()` and zero-copy `FileResponse` / `send_from_directory`.
- **Event-Driven Architecture (EDA)**: `EventDispatcher`, `InMemoryEventStore`, `SurrealEventStore`, and CLI DLQ replay commands (`gobstopper eda dlq-list|dlq-requeue|replay`).
- **Opt-In Mission Control Dashboard**: Enable in development (`debug=True`) or explicitly (`Gobstopper(enable_dashboard=True)` / `GOBSTOPPER_DASHBOARD_TOKEN=...`) at `/_gobstopper`.

---

## 🏗️ Project Layout

```text
rust/gobstopper_core_rs/   # Rust Core v2 (PyO3 router + GIL-free static handler)
src/gobstopper/
├── core/                  # Gobstopper app, Blueprint, health, schemas (JSON Schema 2020-12)
├── http/                  # Request, Response, Routing, Params (Query/Header/Cookie/Path/Body), SSE
├── middleware/            # Security, CORS, Limits, RequestID, Observability, Static, RustStatic
├── extensions/
│   ├── openapi/           # OpenAPI 3.1/3.2 generator, adapters, Scalar/ReDoc/Elements UIs
│   ├── mcp/               # MCP 2026-07-28 server, Streamable HTTP, STDIO, OAuth 2.1, client
│   ├── datastar.py        # Datastar SSE helpers
│   └── charts/            # Pyecharts builders
├── sessions/              # Signed Memory, File, Redis, and PostgreSQL session stores
├── tasks/                 # TaskQueue, DuckDB storage, PostgreSQL SKIP LOCKED storage
├── websocket/             # WebSocket connection, WebSocketManager, RedisPubSubBroker
├── eda/                   # Event dispatcher, stores, and bridges
├── cache.py               # L1 Memory + L2 Async Redis / Surreal CacheFacade
└── testing.py             # Synchronous RSGI TestClient
tests/                     # 67-test security, Rust Core v2, GIL-free, enterprise, OpenAPI & MCP suite
benchmarks/                # In-process RSGI & live Granian HTTP/1.1 benchmarks
```

---

## 🧪 Testing, Linting & Building from Source

```bash
# Sync dev environment
uv sync --extra dev --extra templates

# Build Rust Core v2 release extension into .venv
uv run maturin develop --release

# Run the full test suite (67 tests)
uv run pytest -v

# Lint
uv run ruff check tests/ src/gobstopper/core/schemas.py src/gobstopper/http/params.py \
  src/gobstopper/middleware/observability.py src/gobstopper/tasks/postgres_storage.py \
  src/gobstopper/extensions/openapi/ src/gobstopper/extensions/mcp/

# Run benchmarks
uv run python benchmarks/bench_http.py
uv run python benchmarks/bench_granian_live.py
```

---

## 📄 License & Links

- **License**: MIT — see [LICENSE](LICENSE)
- **Changelog**: [CHANGELOG.md](CHANGELOG.md)
- **Repository**: https://github.com/iristech-systems/Gobstopper
- **Documentation**: https://iristech-systems.github.io/Gobstopper-Docs/
- **PyPI**: https://pypi.org/project/gobstopper
