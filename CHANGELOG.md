# Changelog

## [0.6.2] - 2026-12-14

### Fixed

- **Base Install Optional Dependency Guard (`gobstopper.eda.surreal_store`)**: Guarded top-level `surrealdb` and `surrealengine` imports in `SurrealEventStore` behind `try / except ImportError` so base installs (`pip install gobstopper` without `[eda]`) import cleanly with zero optional dependencies, raising a clear `ImportError("Install with: pip install 'gobstopper[eda]'")` only if `SurrealEventStore` is instantiated.
- **Regression Test (`tests/test_base_install_imports.py`)**: Added an isolated-interpreter test blocking all 14 optional extras (`surrealdb`, `surrealengine`, `duckdb`, `jinja2`, `click`, `pyecharts`, `psutil`, `aiohttp`, `redis`, `asyncpg`, `opentelemetry`, `sentry_sdk`, `anyio`, `httpx`) to guarantee base `import gobstopper`, app startup, `TestClient`, OpenAPI, and MCP never regress on optional dependencies.

## [0.6.1] - 2026-12-12

Native RSGI `sentry-sdk` integration (`gobstopper[sentry]`) plus code quality, reliability, and security polish from full SonarQube analysis (**0 Bugs, 0 Vulnerabilities, 0 Code Smells, 0 Security Hotspots** — all **A** ratings).

### Added

- **Native RSGI Sentry SDK Integration (`gobstopper.middleware.sentry`, `gobstopper[sentry]`)**:
  - Added `SentryMiddleware` (exported from `gobstopper` and `gobstopper.middleware`) with per-request `isolation_scope()` (plus v1 `push_scope()` fallback), `sentry-trace`/`baggage` distributed tracing (`continue_trace` + low-cardinality `http.server` transactions keyed by `request.url_rule`), automatic header/PII redaction (`send_default_pii=False` by default), and smart capture of unhandled exceptions + 5xx `HTTPException`s (ignoring 4xx responses, client disconnects, and `CancelledError`).
  - Added `init_sentry(...)` one-liner setup helper, `capture_task_exception(...)` background task error reporter, and optional `sentry = ["sentry-sdk>=2.0.0"]` extra in `pyproject.toml`.

### Fixes & Improvements

- **MCP Embedding Pipeline (`gobstopper.extensions.mcp.embedding`)**: Replaced remaining deprecated `datetime.utcnow()` calls with timezone-aware `datetime.now(timezone.utc)` and tracked background pipeline tasks in `KnowledgeMCP._background_tasks` with done-callback cleanup to prevent premature GC.
- **Task Queue (`gobstopper.tasks.queue`)**: Re-raised `asyncio.CancelledError` cleanly in `_worker()` and replaced `asyncio.sleep()` polling in `_worker()` and `_heartbeat_loop()` with `asyncio.wait_for(event.wait(), timeout=...)` for instant shutdown wakeup.
- **Cache SWR (`gobstopper.cache`)**: Retained strong references to stale-while-revalidate background refresh tasks in `CacheFacade._bg_tasks` with done-callback cleanup.
- **Schema & OpenAPI (`gobstopper.core.schemas`, `gobstopper.extensions.openapi`)**: Eliminated backtracking regexes in `parse_docstring_sections()` with linear line-by-line parsing and simplified `DataclassesAdapter.to_json_schema()` and `TypedDictAdapter.to_json_schema()` to single-return cycle-safe flows.
- **Template Validator (`gobstopper.templates.validator`)**: Enabled `Environment(autoescape=True)` and replaced super-linear backtracking regexes with bounded linear scans.
- **HTTP Request (`gobstopper.http.request`)**: Simplified redundant identical-branch conditionals in `json()`, `form()`, and `multipart()`.
- **CLI (`gobstopper.cli.main`)**: Replaced hardcoded `"8.8.8.8"` in `detect_local_ip()` with `socket.getaddrinfo(socket.gethostname(), ...)` and optional `GOBSTOPPER_PROBE_HOST` fallback.
- **Examples, Templates & Tooling**: Updated example apps (`example_mcp_app.py`, `example_app.py`, `reproduce_error.py`), benchmarks (`bench_granian_live.py` async subprocesses), CSS (`static/css/main.css`), HTML accessibility (`templates/base.html`), added verified SHA-384 SRI hashes to CDN scripts (`dashboard.html`, `examples/templates/charts_*.html`), added `sonar-project.properties`, and added `pytest-cov` to dev dependencies.

## [0.6.0] - 2026-12-12

Enterprise hardening, Rust Core v2 rewrite, bare-metal RSGI hot-path performance, distributed multi-worker backends, OpenAPI 3.1/3.2 + typed HTTP primitives, and latest MCP (`2025-11-25` / `2026-07-28`) support.

### Security Hardening (P0/P1)

- **Sessions & Cookies**:
  - Enforced strict session ID format validation (`^[A-Za-z0-9_-]{16,128}$`), `is_relative_to()` path containment, and atomic `0o600` temp-file writes in `FileSessionStorage`.
  - Bounded `MemorySessionStorage` with LRU eviction (`max_sessions=10_000`) and validated SQL table identifiers in `PostgresSessionStorage`.
  - Defaulted `SecurityMiddleware` to `sign_session_id=True`, fail-closed in `ENV=production` without `secret_key`, eliminated session fixation, fixed cookie rotation in `regenerate_session_id()`, and added nested session mutation detection via `msgspec` snapshots.
- **CORS, Static Files & HTTP Protocol**:
  - Rejected `CORSMiddleware(origins=["*"], allow_credentials=True)`, prevented credential leaks to disallowed origins, and added `Vary: Origin`.
  - Closed sibling-directory prefix bypasses, symlink escapes, and percent-encoded path traversal across `StaticFileMiddleware`, `RustStaticMiddleware`, `RustStaticHandler`, and `send_from_directory`.
  - Moved `msgspec.Struct` body decoding and path coercion *after* middleware (`LimitsMiddleware`, CSRF, auth) and `before_request` hooks.
  - Enforced streaming chunked `max_body_bytes`, iterative `max_json_depth`, CRLF header injection guards on `set_cookie`/`redirect`, `Content-Disposition` filename sanitization, open-redirect blocking (`//evil.com`) on trailing-slash 308s, sensitive header redaction in 500 logs, and non-debug exception suppression.
- **XSS & Injection**:
  - Removed unsafe Jinja2 `tojson` override; blocked `javascript:`/unsafe schemes and `</script>` breakouts in `Datastar.redirect` and `script_tag`.
  - Hardened Mission Control Dashboard with constant-time `hmac.compare_digest`, Bearer/`X-Gobstopper-Token` header auth, `JSONResponse` 403s, and DOM escaping; made dashboard opt-in by default when `debug=False`.
  - Fixed Loguru format-string injection on `request_id` via `patcher` + `{extra[request_id]}` and added `GOBSTOPPER_LOG_FORMAT=json`.
- **MCP Security**:
  - Fixed P0 auth bypass where `attach_mcp_docs` overwrote `GET /mcp` with an unauthenticated manifest route; moved manifest to `{path}/manifest.json` and guarded `/ui` and `/manifest.json` with the same auth & RBAC checks.
  - Added mandatory `Origin` header validation (DNS rebinding protection -> `403`).
  - Escaped all HTML/JS outputs in `docs.py` and extended `ComponentAuth` RBAC to URI templates, `prompts/get`, and `*/list` filtering.

### Rust Core v2 & RSGI Performance

- **Rust Core v2 (`rust/gobstopper_core_rs/`, PyO3 0.24, PEP 703 `gil_used = false`)**:
  - Upgraded to PyO3 `0.24` with `#[pymodule(gil_used = false)]` for **free-threaded Python (`3.13t` / `3.14t`)** compatibility, plus zero-overhead `_GIL_DISABLED` locking on `ObservabilityMiddleware` and `TokenBucketLimiter` and `is_gil_free_ready()` probe.
  - Stripped legacy crates (`tera`, `tokio`, `notify`, `dashmap`, `regex`, `serde`, `serde_json`, `pythonize`), removed `src/json.rs`, and enabled thin LTO.
  - Rewrote `routing.rs` with O(1) per-method static `HashMap` lookup (including `QUERY` fast slot), backtracking typed dynamic trie (`int`/`float`/`uuid`/`date`/`str`/`path`), zero-allocation byte validators, working `<path:rest>` tail wildcards, and segment-level percent decoding (blocking `%2F` smuggling).
  - Rewrote `static_files.rs` with canonical root containment, GIL-free (`py.allow_threads`) disk I/O + SHA-256 ETags, bounded FIFO cache across both `serve()` and `serve_adv()`, and RFC `Accept-Encoding` `q=0` handling.
  - Added GIL-free Rust response compression (`CompressionMiddleware`: `zstd` / `br` / `gzip` / `deflate` with RFC 9110 `q=` negotiation and large-body thread offload).
  - Added GIL-free SIMD `memchr` multipart/form-data parser (`parse_multipart` / `parse_multipart_async`) with `max_parts` & `max_header_bytes` DoS guards (~10.8 GB/s on 10 MB uploads).
  - Added GIL-free pre-allocation RFC 8259 JSON nesting depth scanner (`check_json_depth`) wired into `Request.json()` / `get_json()` before `msgspec` allocates (~904 MB/s).
  - Added GIL-free Rust crypto helpers (`gobstopper.utils.crypto`: `sha256_hex`, `hmac_sha256_hex`, constant-time `hmac_sha256_verify`, and OWASP Argon2id `hash_password`/`verify_password` + async wrappers).
- **Zero-Overhead RSGI Hot Path**:
  - Pre-compiled per-route RSGI dispatch pipelines and switched `__rsgi__` to synchronous coroutine delegation.
  - Standardized `Request`, `Response`, `RouteHandler`, sessions, cache, and tasks on `__slots__` and `msgspec.json`.
  - In-process benchmarks: Static JSON **1.31M+ req/s** (`0.76 µs/req`, ~11× faster), Static text **1.50M req/s**, `<int>` **736k req/s**, POST `msgspec.Struct` **506k req/s**, `RustStaticMiddleware` **208k req/s** (22× faster).
  - Live Granian RSGI HTTP/1.1 (1 worker, uvloop, 32 conns): **85.5k req/s** (**99.9% of bare-metal Granian**).
- **Non-Blocking Async I/O**:
  - Added `FileStorage.save_async()`, hardened `secure_filename()`, offloaded DuckDB `TaskStorage` via `asyncio.to_thread` + `RLock` + `commit()` fix, bounded `MemoryCacheStore` LRU + async singleflight, bounded `TokenBucketLimiter`, and user-scoped `idempotency` with per-key `asyncio.Lock`.
  - Fixed `RequestIDMiddleware` `__slots__` crash, `_apply_middleware` double-invocation, `mount()` RSGI scope proxy, WebSocket `broadcast_to_room` set-iteration race + `send_text` >64KB UTF-8 frame corruption, and `SSEStream` content-type overwrite.

### Enterprise Infrastructure & Observability

- **Slim Core Dependencies (`pyproject.toml`)**: Moved non-core deps (`aiohttp`, `anyio`, `pyecharts`, `psutil`, `surrealengine`, `click`) into optional extras (`dashboard`, `eda`, `otel`, `reload`, `cli`); added `markupsafe>=2.1.0`.
- **Production Config & Readiness**: Wired `Config` into `Gobstopper(config=...)` with fail-fast `CRITICAL:` validation in `env="production"`, `trust_forwarded_headers`/`trusted_proxies`, and concurrent `app.add_readiness_check(name, fn, timeout=...)` probes on `/ready`.
- **Distributed Multi-Worker Backends**:
  - `RedisTokenBucketLimiter` (atomic Lua script + `fail_open`) and async-aware `@rate_limit()`.
  - `AsyncRedisCacheStore` (`msgspec.json` + `SCAN` prefix invalidation) and native async L2 awaiting in `CacheFacade`.
  - `PostgresTaskStorage` (`asyncpg` + `SELECT ... FOR UPDATE SKIP LOCKED`) with multi-worker `TaskQueue` support (`is_distributed=True`).
  - `RedisPubSubBroker` for cross-worker `WebSocketManager` room and global broadcasts.
- **`ObservabilityMiddleware`**: Built-in W3C `traceparent` parsing/propagation (`request.trace_id`/`request.span_id`), optional OpenTelemetry SERVER spans, optional structured JSON access logs, and zero-dep low-cardinality Prometheus `/metrics` (`gobstopper_http_requests_total`, duration histogram, in-flight gauge).
- **CI & Test Suite**: Added 67-test `pytest` suite (`tests/`) and Python 3.10–3.13 + Rust Core v2 GitHub Actions workflow (`.github/workflows/ci.yml`).

### Shared Schema Engine, Typed HTTP Primitives & OpenAPI 3.1/3.2

- Added shared JSON Schema 2020-12 `SchemaEngine` (`gobstopper.core.schemas`) backed by `msgspec.json.schema_components` (cycle-safe recursive models, `msgspec.Meta`, `rename`, `UNSET`, `datetime`/`UUID`/`Decimal`/`Path`/`IPv4/IPv6`/`set`/`tuple` `prefixItems`, `Annotated`, `NotRequired`, `bool`-safe `Literal`/`Enum`).
- Added typed HTTP parameter descriptors (`Query`, `Header`, `Cookie`, `Path`, `Body`) for single-source-of-truth runtime 422 Problem Details validation and OpenAPI schema generation, plus `<float:...>` converter and `@app.query(...)` (OpenAPI 3.2 `QUERY`).
- Upgraded OpenAPI extension to 3.1 / 3.2: automatic signature/body/return/docstring introspection, merged path parameters, unique `operationId`s, internal-route exclusion in `auto` mode, streaming `itemSchema` (`@response(..., item_model=...)`), `webhooks`, `jsonSchemaDialect`, security scheme builders, `PROBLEM_DETAILS_SCHEMA`, and HTML-escaped **Scalar** (`/scalar`), ReDoc, and Elements UIs.

### MCP Latest & Greatest (`2025-11-25` / `2026-07-28`)

- Upgraded `MCPServer` and Streamable HTTP transport to negotiate `2026-07-28`, `2025-11-25`, `2025-06-18`, `2025-03-26`, and `2024-11-05`.
- Added `2026-07-28` Stateless Core (`MCP-Protocol-Version`, `Mcp-Method`, `_meta` version negotiation), Streamable HTTP `POST` JSON/SSE progress & log streaming, `GET` SSE stream, `DELETE` session close, and `202 Accepted` for JSON-RPC notifications.
- Unified MCP `inputSchema` & `outputSchema` on `SchemaEngine` with dual `structuredContent` + text `content`, `ToolAnnotations`, `Icon`, rich content primitives (`TextContent`, `ImageContent`, `AudioContent`, `ResourceLink`, `EmbeddedResource`), binary resource `blob`s, `MCPContext` (`auth`, `report_progress`, `log`, `elicit`, `elicit_url`, `sample`), `ping`, `resources/templates/list`, `logging/setLevel`, `completion/complete`, and cursor pagination.
- Added OAuth 2.1 / RFC 9728 Protected Resource Metadata (`/.well-known/oauth-protected-resource`), RFC 8707 audience checks, `WWW-Authenticate` `401`/`403` challenges, opt-in MCP Tasks extension (`mcp.enable_tasks()`), and OpenAPI-to-MCP route projection (`mcp.expose_routes(app)`).
- Wired `MiddlewareChain`, `Provider`s, and `Transform`s into `MCPServer`; fixed `MCPCache` nested-argument hashing and `MCPRateLimiter` messages; rewrote `STDIOTransport` on a persistent asyncio event loop; made `MCPClient` non-blocking with SSE parsing.

## [0.5.0] - 2026-04-18

### Security + HTTP hardening

- Hardened request body-size enforcement paths to consistently apply configured limits.
- Tightened forwarded-header trust handling with CIDR-aware trusted-proxy checks and safer X-Forwarded-For resolution.
- Improved forwarded `proto` and `host` validation to reduce spoofing risk from untrusted hops.
- Fixed session/cookie invalidation behavior and fallback cookie merge paths, including canonical `Set-Cookie` handling.

### Cache architecture (new)

- Added a formal cache contract in `gobstopper.cache`:
  - `CacheEntry`, `CacheStore`
  - `MemoryCacheStore` (L1)
  - `SurrealCacheStore` (L2)
  - `CacheFacade` with key versioning and feature flags
- Added singleflight request coalescing for cache misses to avoid duplicate recomputation under load.
- Added stale-while-revalidate flow with background refresh support and timeout fallback behavior in `get_or_set`.
- Added EDA-driven invalidation hooks on `entity.updated`, `entity.deleted`, and `schema.bump` events.
- Added L2 fail-open behavior and stale-overwrite/TOCTOU protections for safer concurrent cache writes.
- Added `cache_from_env(...)` and `app.init_cache_from_env()` for environment-driven cache initialization.
- Enforced remote Surreal credentials for cache L2 (`ws/wss/http/https` requires token or username/password).
- Deployment note: Surreal embedded/local mode should be treated like DuckDB-style local storage for concurrency planning (single-worker recommended for writes); multi-worker deployments should use remote Surreal for shared writable L2.

### Datastar + HTML ergonomics

- Added first-class Datastar response composition API:
  - `DatastarResponse`
  - `datastar_response(...)`
  - `Datastar.redirect(url)`
- Added `Request.datastar(...)` and `Request.datastar_dict(...)` for ergonomic Datastar payload responses.
- Hardened Datastar SSE transport encoding:
  - removed destructive whitespace collapsing
  - preserved multiline content safely for SSE framing
  - added CRLF validation for selector and script source fields
- Added trusted raw fragment helpers to `gobstopper.html`:
  - `raw_html(...)`
  - `raw_js(...)`
  - `raw_css(...)`
- Added guardrails in HTML Datastar helper attrs for unsupported forms:
  - `on_keydown(..., key=...)` now raises `ValueError`
  - `signals(..., merge=False)` now raises `ValueError`

### OpenAPI + routing improvements

- Added blueprint-scoped OpenAPI support:
  - `attach_openapi_blueprint(app, blueprint, ...)`
  - per-scope spec/docs endpoints
- Extended `attach_openapi(...)` with path and scope controls:
  - `path`, `redoc_path`, `elements_path`
  - `include_mode="opt_in|auto"`
  - `include_blueprints`, `include_prefixes`
- Added optional OpenAPI validation pass:
  - `validate_spec=True`
  - `strict_validation=True`
  - warning capture via `OpenAPIState.last_validation_warnings`
- Added OpenAPI cache invalidation when new HTTP/WebSocket routes are registered.
- Improved schema adapters for Optional/Union, including direct `NoneType -> {"type": "null"}` mapping.

### EDA + migration + tasks

- Added EDA module, dispatcher/store interfaces, in-memory store, Surreal store, and app lifecycle integration.
- Added and validated EDA operational commands:
  - `gobstopper eda dlq-list`
  - `gobstopper eda dlq-requeue`
  - `gobstopper eda replay`
- Added `gobstopper migrate duckdb-to-surreal` for tasks-first migration testing:
  - supports `--dry-run` and `--execute`
  - optional `--verify` target presence check
  - optional `--report` JSON artifact
  - configurable target via `--to-surreal`, `--namespace`, `--database`, `--table`
- Improved dead-letter replay/requeue diagnostics with explicit reason codes:
  - `not_found`
  - `topic_mismatch`
  - `group_mismatch`
  - `not_dead_lettered`

### CLI + runtime ergonomics

- Added module entrypoint support via `python -m gobstopper ...` (`src/gobstopper/__main__.py`).
- Improved CLI guidance when Click is unavailable and promoted `click` to core dependencies.
- Added in-process task supervision API:
  - `app.tasks.spawn(...)`
  - `app.spawn_task(...)`
- Supervised tasks are tracked and cancelled during graceful shutdown.

### Request / response APIs

- Added content negotiation helpers on `Request`:
  - `request.accepts(media_type)`
  - `request.best_match(offers, default=None)`
- Added `Request.bind(model, source="auto|json|form|multipart|query")` for typed request binding.
- Optimized `Response` header handling with case-insensitive index and RSGI header tuple caching.

### Naming + templates

- Updated runtime env configuration to prefer `GOBSTOPPER_*` names with legacy `WOPR_*` fallback.
- Updated remaining CLI/template naming references from `wopr[...]` and `wopr_tasks...` to Gobstopper naming.
- Replaced the legacy production error template with a modern Gobstopper-branded non-debug page while preserving debug diagnostics.

### Notes

- `0.5.0` is intentionally kept unreleased while these changes are integrated and verified as a single major pre-1.0 cut.
- Existing decorator-based OpenAPI mode remains default (`include_mode="opt_in"`) for backward compatibility.
- Granian/Gobstopper can still deliver high throughput on a single worker, but shared writable cache/event backends in multi-worker production should be networked services rather than embedded local stores.

## [0.4.2] - 2026-04-04

### Lifecycle + MCP + DX Fixes

#### Granian-native RSGI lifecycle hooks
- Added native RSGI lifecycle integration via `__rsgi_init__` and `__rsgi_del__` in `Gobstopper`.
- Startup/shutdown now run through Granian worker lifecycle instead of the previous SIGTERM workaround path.
- Added idempotent shutdown guards to avoid duplicate shutdown execution.

#### Primary-worker startup helper
- Added `@app.on_startup_primary` for one-time startup tasks (DB seeding, model preload, singleton worker startup) in multi-worker setups.
- Uses the existing worker-selection semantics from `should_run_background_workers()`.

#### SecurityMiddleware CSRF bypass API (trusted machine endpoints)
- Added CSRF exemption controls for non-browser trusted calls:
  - `csrf_exempt_paths`
  - `csrf_exempt_prefixes`
  - `csrf_trusted_headers`
  - `csrf_exempt_predicate`
- Added fluent runtime helpers:
  - `exempt_csrf_path()`
  - `exempt_csrf_prefix()`
  - `trust_csrf_header()`
  - `exempt_csrf_when()`

#### Datastar / gobstopper.html ergonomics + typing
- Added typed fragment support in Datastar extension (`FragmentLike = str | HasHtml | Renderable`).
- Added `Datastar.normalize_fragment(...)` and `Datastar.merge_many(...)` helpers.
- Added `fragment(...)` ergonomic alias for `Datastar.merge_fragments(...)`.
- Improved `gobstopper.html.datastar` typing with `DatastarAttrs` and recursive `JSONValue` aliases.

#### Router capability detection cleanup
- Router capability checks are now cached once at app init (`_router_supports_params`, `_router_supports_allowed_methods`).
- Removed repeated per-request exception-based version probing in route matching and allowed-method detection paths.

#### MCP protocol + transport hardening
- Added `MCPServer.handle_request(...)` for mounted HTTP MCP compatibility.
- Fixed MCP transport error-path import bug (`JSONResponse` scoping issue).
- Updated `initialize` response shape to MCP-compatible fields (`protocolVersion`, `capabilities`, `serverInfo`, `instructions`).
- Added/updated MCP docs attachment and UI flow for mounted endpoints.

#### Example app updates
- Removed the MCP-to-OpenAPI bridge endpoints from `example_mcp_app.py`.
- Updated demo search behavior to match query against both title and text for realistic tool-flow testing.

## [0.4.1] - 2026-03-14

### ✨ Test Client, Graceful Shutdown, Per-Route Rate Limiting

#### `TestClient` — In-Process Test Client
- New `gobstopper.testing.TestClient` drives the app's RSGI entry point directly; no real Granian server is needed.
- Use as a context manager: `on_startup` hooks fire on `__enter__`, `on_shutdown` hooks fire on `__exit__`.
- Supports `.get()`, `.post()`, `.put()`, `.patch()`, `.delete()` with `json=`, `data=` (form), `headers=`, and `params=` kwargs.
- `TestResponse` exposes `.status`, `.headers`, `.body`, `.json()`, `.text()`, `.get_cookie(name)`.
- `raise_server_errors=True` (default) turns 5xx responses into `AssertionError` so tests fail loudly.
- Import: `from gobstopper.testing import TestClient` — kept separate from the default star-export to avoid pulling test code into production paths.

#### Graceful Shutdown on SIGTERM
- `app.shutdown()` (which drains in-flight requests, runs `@on_shutdown` hooks, cancels `@app.repeat()` tasks, and drains the task queue) is now called automatically when the Granian worker receives SIGTERM.
- A `signal.signal(SIGTERM, ...)` handler is registered inside `_ensure_startup_complete()` after startup hooks succeed. Silently skipped when called from a non-main thread (as Granian worker threads require).
- CLI `proc.wait(timeout=5)` extended to `WOPR_SHUTDOWN_TIMEOUT + 3` seconds (default 13 s) so the parent process gives workers enough time to finish draining before `SIGKILL`.

#### Per-Route Rate Limiting
- `@app.get("/path", rate_limit="20/minute")` — rate-limit a single route inline without a manual `TokenBucketLimiter` object.
- `rate_limit_by="ip"` (default) keys by client IP; `rate_limit_by="global"` shares a single bucket across all callers.
- Period strings: `second`, `minute`, `hour` (e.g. `"5/second"`, `"100/hour"`).
- All HTTP method decorators (`get`, `post`, `put`, `patch`, `delete`, `options`) accept the new kwargs via `**kwargs` pass-through.
- `_parse_rate_limit(spec)` helper added to `gobstopper.utils.rate_limiter` for programmatic use.
- 429 responses use RFC 7807 Problem Details (`application/problem+json`) consistent with the rest of the framework.

## [0.4.0] - 2026-03-14

### ✨ Framework Enhancements

#### `@app.repeat(interval)` — Recurring Background Tasks
- New decorator that registers an async function to run on a fixed interval (seconds).
- Tasks start automatically on first request (alongside startup hooks) and are cancelled gracefully on shutdown.
- Example: `@app.repeat(30)` calls the function every 30 seconds.
- Multiple repeat tasks are supported; each runs as an independent `asyncio.Task`.

#### `RequestIDMiddleware` — Request ID Threading
- New `gobstopper.middleware.RequestIDMiddleware` (also exported from `gobstopper`).
- Echoes an incoming `X-Request-ID` header if present; generates a UUID4 otherwise.
- Sets `request.request_id` and adds the header to every response.
- Recommended priority: 100 (outermost).

#### Health / Readiness Endpoints
- `GET /health` — liveness probe: always 200 if the process is alive; returns `{"status": "ok", "version": "..."}`.
- `GET /ready` — readiness probe: checks optional subsystems (task queue); returns 200 or 503 with `{"status": "ok"|"degraded", "checks": {...}}`.
- Registered automatically (`health_check=True` default on `Gobstopper`). Opt out with `Gobstopper(__name__, health_check=False)`.

#### `url_for` in Jinja2 Templates
- `app.init_templates()` now registers `url_for` as a Jinja2 global. Use `{{ url_for("handler_name", id=5) }}` in any template without importing anything extra.

#### Routes Table in `/_gobstopper` Dashboard
- New `GET /_gobstopper/routes` endpoint returns the full route registry as JSON.
- Dashboard HTML now includes a **"🗺️ Registered Routes"** card with method badges (colour-coded: GET=blue, POST=green, PUT=orange, DELETE=red, PATCH=yellow, WS=purple), path, handler name, and blueprint.
- Routes are loaded once on page load, not polled.

### Architecture: DSL-first, Tera removed

- **DSL (`gobstopper.html`) is now the primary rendering approach** — zero-overhead `__str__()` rendering with full Python expressiveness.
- **Jinja2** remains fully supported for file-based templates.
- **Rust/Tera template engine removed** — the cffi round-trip (Python→Rust→Python) added latency without measurable benefit at realistic template sizes. The Rust *router* and *static file handler* are unaffected.

#### Removed

- `src/gobstopper/templates/rust_engine.py` — deleted
- `rust/gobstopper_core_rs/src/template_engine.rs` — deleted
- `rust/gobstopper_core_rs/src/template_streaming.rs` — deleted
- `rust/gobstopper_core_rs/src/template_watcher.rs` — deleted
- `RUST_AVAILABLE`, `RustTemplateEngineWrapper`, `get_template_engine`, `render_template`, `render_string`, `reset_template_engine` removed from `gobstopper.templates`

#### Changed

- **`TemplateRenderError`** moved to `gobstopper.templates.engine` (was `gobstopper.templates.rust_engine`). Jinja2 syntax and undefined errors are now raised as `TemplateRenderError` with `lineno` set, so Prism error pages remain rich.
- **`app.init_templates()`**: `use_rust`, `enable_streaming`, `enable_hot_reload` parameters removed. Now constructs a `TemplateEngine` directly.
- **`app.render_template()`**: `stream` parameter removed. Single code path using Jinja2.
- **`app.render_string()`**: Rust branch removed.
- Prism error page labels updated from "Tera Template Engine" to "Jinja2 Template Engine".

## [0.3.9] - 2026-03-14

### ⭐ Datastar RC.8 + Pro Support

- **Datastar RC.8**: Bumped all CDN references from `1.0.0-RC.7` to `v1.0.0-RC.8` across all examples and documentation.
- **`Datastar.script_tag(pro_src=None)`**: New helper that generates the correct `<script type="module">` tag for either the free CDN bundle or a self-hosted Datastar Pro bundle. Pass `pro_src="/static/js/datastar-pro.js"` to switch to Pro with no other changes.
- **`gobstopper.html.datastar_pro`**: New module providing Python DSL helpers for all Datastar Pro attributes and action expressions:
    - **Attributes**: `animate`, `custom_validity`, `match_media`, `on_raf`, `on_resize`, `persist`, `query_string`, `replace_url`, `rocket`, `scroll_into_view`, `view_transition`
    - **Action expressions** (return strings for use in other attributes): `clipboard`, `fit`, `intl`
    - `rocket()` validates the required kebab-case component name at import time — catches `"mycounter"` vs `"my-counter"` errors before they hit the browser.

### 🛠️ Datastar SSE Fixes

- **Newline normalisation in `Datastar.merge_fragments()`**: Multi-line HTML fragments are now collapsed to a single SSE `data:` line automatically. The `_merge_single_line` monkey-patch that apps had to copy is no longer needed and can be removed.
- **`MergeMode` renamed for clarity**: `REPLACE_ELEMENT` and `REPLACE_CONTENT` are now the canonical names for what were `OUTER` and `INNER`. The old names are kept as deprecated aliases — existing code continues to work without changes.
- **`__html__` protocol**: `merge_fragments()` now calls `__html__()` on non-string fragments (e.g. htpy elements) before string conversion, consistent with the rest of the framework.

### 🧰 Request / Response Helpers

- **`request.get_str(key, default="")`**: New method on `Request` that always returns a plain string from query parameters. Eliminates the `request.args.get("key", [""])[0]` boilerplate and the `_get_str_param()` helpers that were being written in every app.
- **`get_str(mapping, key, default="")`** in `gobstopper.http.helpers` (also exported from `gobstopper`): The same normalisation for any `dict[str, list[str]]` — covers both `request.args` and `await request.form()`.

### 📖 gobstopper.html DSL

- **Hazardous names documentation**: `gobstopper.html` now has a prominent module docstring listing every name that shadows a Python built-in (`input`, `map`, `object`) or common loop variable (`a`, `b`, `i`, `p`, `q`, `s`), with recommended import patterns (namespace import → named import → wildcard) and a complete element reference.

### ⚠️ Developer Warnings

- **Tailwind CDN + Datastar SSE**: `SecurityMiddleware(datastar_enabled=True)` now emits a startup warning explaining that Tailwind's CDN/JIT build silently drops styles for CSS classes that appear only in SSE-injected fragments (never in the initial HTML). Workarounds (full Tailwind build, pre-render, safelist) are included in the warning message.

## [0.3.8] - 2026-02-19

### 🦀 Deep Template Diagnostics
- **Error Chain Traversal**: The Rust template engine now traverses the full error source chain to identify the specific root cause of rendering failures.
- **Improved Line/Column Extraction**: Enhanced line and column number extraction to find details hidden in nested Tera errors.
- **Detailed Cause Reporting**: The Error Prism now displays the full "Cause" stack for template errors, making it clear which filter, include, or expression failed.

## [0.3.7] - 2026-02-19

### 🦀 Improved Template Error Reporting
- **Structured Rust Errors**: Switched to structured JSON-encoded error reporting from the Rust-powered template engine (Tera). Errors now include precise line and column information.
- **Enhanced Python Wrapper**: The `RustTemplateEngineWrapper` now decodes structured Rust errors and raises a detailed `TemplateRenderError` exception.
- **Beautiful Error Prism**: Improved the Error Prism (500 error page) to display template code snippets with the problematic line highlighted for template rendering errors.
- **Bug Fix**: Added the missing `render_string` method to `Gobstopper` class and `TemplateEngine` for consistency across engines.


## [0.3.6] - 2026-02-16

### 🪟 Windows Support

- **Platform-Specific Event Loops**: Added automatic platform detection for event loops. Windows users now get `winloop` by default for ~5x performance improvement over the default Windows asyncio event loop, while Linux/macOS users continue using `uvloop`.
- **Smart Defaults**: Changed default `--loop` from `uvloop` to `auto`, enabling automatic platform detection without manual configuration.

## [0.3.5] - 2026-02-16

### 🐛 Critical Bug Fixes

- **Datastar/HTMX Compatibility**: Fixed `data-*` attribute handling to preserve underscores in modifiers (e.g., `data-on:submit__prevent`, `data-on:click__stop`, `data-on:input__debounce_500ms`). Previously, all underscores were converted to hyphens, breaking Datastar RC.7+ and HTMX modifier functionality.
- **SSE Stability**: Added graceful handling for `RSGIProtocolClosed` exceptions when clients disconnect from SSE streams. This eliminates excessive error logging and prevents server instability under high connection churn. Client disconnections are now logged at debug level only.

## [0.3.4] - 2026-02-10

### 🚀 Charts & HTML DSL
- **Native Rendering**: Implemented the `__html__` protocol for all `Chart` objects, allowing them to be rendered directly within the `htpy` DSL (e.g., `div[chart]`).
- **Fluent HTML Attributes**: Added `**kwargs` support to all chart factory methods and builders. You can now pass standard HTML attributes like `id`, `class_`, and `style` directly to charts for seamless styling.
- **Standalone Snippets**: Rendered charts now output as clean HTML snippets rather than full documents, making them perfectly suited for embedding in layouts.

## [0.3.3] - 2026-02-10

### 🚀 Mission Control & UI
- **Dashboard Overhaul**: Implemented a premium "Glassmorphism" aesthetic with blurred backdrops and vibrant accents.
- **Typography**: Integrated the **Inter** font family for a professional, high-end feel.
- **Improved Hierarchy**: Redesigned the dashboard layout with a full-width **System Health** summary and side-by-side charts.

### 💻 CLI & Developer Experience
- **Process Resilience Feedback**: Added a `🛡️ Respawn on fail` status indicator to the server startup summary for better visibility of Granian's auto-respawn capabilities.
- **Metrics Visibility**: Added clear CLI indicators to show exactly which port Granian metrics are running on (or if they are disabled).
- **Robust Version Checking**: Rewrote the Granian version detection logic to handle multi-digit versions (e.g., v2.10.1) and provide better fallback messaging.
- **Diagnostic Logging**: Added framework-level diagnostic logs for metrics inheritance and startup progress to simplify debugging.

### 🛠️ Stability & Resilience
- **Graceful Startup**: Fixed a critical loop where a missing `duckdb` dependency would cause continuous startup retries. The framework now falls back to non-persistent storage with a clear warning.
- **Persistent Metrics**: Fixed unresponsive CPU Load charts by persisting process handles across requests.
- **Robust Serialization**: Standardized `pyecharts` option serialization to prevent JSON syntax errors in the browser.

### 🧹 Refactoring
- **Standardized Extensions**: Moved `gobstopper.ext.datastar` to `gobstopper.extensions.datastar` to align with the framework's extension architecture.

## [0.3.2] - 2026-02-09
- **Metrics & Polish**: Initial work on Mission Control metrics and diagnostic logs.

## [0.3.1] - 2026-02-07

### 🐛 Bug Fixes
- **Missing Sessions Init**: Restored `src/gobstopper/sessions/__init__.py` which was causing `ImportError` on startup in some environments.
- **Datastar Typing**: Updated `Datastar.merge_fragments` to automatically cast `htpy` components to strings, preventing `TypeError` during rendering.

## [0.3.0] - 2026-02-06

### 🎨 Type-Safe UI & Forms ("The Full Stack Update")
- **htpy Integration (Vendored)**: Integrated `htpy` directly into `src/gobstopper/html` for zero-overhead, Python-only HTML generation. Fixed upstream issues with fast rendering loops.
- **Type-Safe Forms**: New `gobstopper.forms` module providing Django-like forms that are:
    - Truly type-safe (built on `msgspec`)
    - Auto-renderable to HTML (implements `__html__` protocol)
    - Datastar-ready (reactive validation out of the box)
- **Automatic Rendering**: Updated `Response` class to automatically render any object implementing `__html__()` protocol. No more `str()` wrapping needed.
- **Datastar Helpers**: Added `gobstopper.html.datastar` with helper functions (`bind`, `on_click`, `signals`) for type-safe Datastar attribute generation.

### 🛡️ Security & Middleware
- **Security Middleware Upgrades**:
    - Exposed `request.csrf_token` for easy access.
    - Added `datastar_enabled` flag to automatically configure strict CSP headers for Datastar (allowing necessary unsafe-eval/inline-styles for reactivity).
    - Fixed immutable scope modification bugs in session handling.

### 🐛 Fixes
- **Request Tracebacks**: Added direct traceback printing to stdout for unhandled exceptions to bypass logging failures during critical crashes.

### 🚀 New Features ("The Wow Update")
- **Mission Control Dashboard**: built-in dashboard at `/_gobstopper` for real-time system monitoring.
    - **Visuals**: Real-time CPU/Memory charts using `pyecharts`.
    - **Security**: Secure-by-default Token Authentication (`?token=...`).
    - **Insights**: Background task tracking and route inspection.
- **Flash Preview**: `gobstopper run --share` generates a QR code and opens your app to the local network (binds 0.0.0.0 auto-magically).
- **Smart Watcher**: Enhanced generic reloader now watches `templates/`, `.env`, and config files automatically.
- **Error Prism**: Beautiful, interactive 500 error page with stack trace folding, request inspection, and one-click copy.
- **Datastar Integration (POC)**: `gobstopper.ext.datastar` for reactive UI.
    - **htpy Support**: First-class support for `htpy` component rendering.
    - **Streaming**: `Datastar.stream()` helper for easy Server-Sent Events.
    - **Signals**: Strict signal formatting and validation.
- **SDK Generator**: New CLI command `gobstopper sdk` generates robust, typed TypeScript clients for your API instantly. `gobstopper sdk --app app:app --out client.ts`.
- **Streaming Uploads**: Added `request.stream()` to efficiently handle large file uploads without memory bloat.
- **Granian Tuning**: Exposed full control over Granian's performance settings in CLI:
    - `--loop`: Select event loop (`uvloop`, `asyncio`, `auto`).
    - `--ssl-cert`/`--ssl-key`: Native valid SSL support for local development (mkcert recommended).
    - `--access-log`: Toggle access logging.

### 🐛 Bug Fixes & Stability
- **Task Queue Recovery**: Fixed issue where pending DuckDB tasks were lost on server restart. `TaskQueue.recover_tasks()` now restores them.
- **Recursive Error Rendering**: Fixed specific crash in `wopr_error.html` where accessing `request` attributes during a 500 error could trigger a secondary recursion error.
- **RSGI Streaming**: Fixed `StreamResponse` implementation to correctly handle async generators in Granian's RSGI protocol.

### 🛠️ Improvements
- **Logging**: Improved default log formats and added structured error logging for unhandled exceptions.
- **Documentation**: Updated walkthroughs and added future-proofing research for Python-based UI stacks.
