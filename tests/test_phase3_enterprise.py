"""Phase 3 enterprise infrastructure tests:
- Config wiring, production fail-fast validation, trusted proxies
- Opt-in Mission Control Dashboard
- Custom /ready readiness checks (pass, fail, exception, timeout)
- Distributed RedisTokenBucketLimiter + @rate_limit
- Distributed AsyncRedisCacheStore + CacheFacade
- Distributed PostgresTaskStorage (SKIP LOCKED) + multi-worker TaskQueue
- Multi-worker WebSocketManager + RedisPubSubBroker
- ObservabilityMiddleware (W3C traceparent, Prometheus /metrics, auth, low-cardinality labels)
"""

from __future__ import annotations

import asyncio
import fnmatch
import re
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from gobstopper import (
    AsyncRedisCacheStore,
    CacheFacade,
    Config,
    CORSConfig,
    Gobstopper,
    MemoryCacheStore,
    ObservabilityMiddleware,
    PostgresTaskStorage,
    RedisPubSubBroker,
    RedisTokenBucketLimiter,
    SecurityConfig,
    TaskPriority,
    TaskQueue,
    TaskStatus,
    WebSocketManager,
    rate_limit,
)
from gobstopper.http.request import Request
from gobstopper.middleware.observability import parse_traceparent
from gobstopper.testing import TestClient

# ---------------------------------------------------------------------------
# 1. Config wiring & Production fail-fast
# ---------------------------------------------------------------------------


def test_production_config_fails_fast_without_secret_key():
    cfg = Config(env="production", security=SecurityConfig(secret_key=None))
    with pytest.raises(ValueError, match="Production configuration validation failed"):
        Gobstopper(config=cfg)


def test_production_config_fails_fast_on_wildcard_cors_with_credentials():
    cfg = Config(
        env="production",
        security=SecurityConfig(secret_key="x" * 32),
        cors=CORSConfig(enabled=True, allow_origins=["*"], allow_credentials=True),
    )
    with pytest.raises(ValueError, match="Production configuration validation failed"):
        Gobstopper(config=cfg)


def test_config_trusted_proxies_wired_to_request_client_ip():
    cfg = Config(
        env="production",
        security=SecurityConfig(
            secret_key="x" * 32,
            trust_forwarded_headers=True,
            trusted_proxies=["10.0.0.0/8"],
        ),
    )
    app = Gobstopper(config=cfg)

    # Untrusted peer (192.0.2.9) -> ignore X-Forwarded-For
    untrusted_scope = SimpleNamespace(
        method="GET",
        path="/ip",
        query_string="",
        headers={"x-forwarded-for": "203.0.113.5"},
        client=("192.0.2.9", 54321),
    )
    req_untrusted = Request(untrusted_scope, None)  # type: ignore[arg-type]
    req_untrusted.app = app
    assert req_untrusted.client_ip == "192.0.2.9"

    # Trusted proxy peer (10.0.0.5 in 10.0.0.0/8) -> honor X-Forwarded-For
    trusted_scope = SimpleNamespace(
        method="GET",
        path="/ip",
        query_string="",
        headers={"x-forwarded-for": "203.0.113.5"},
        client=("10.0.0.5", 54321),
    )
    req_trusted = Request(trusted_scope, None)  # type: ignore[arg-type]
    req_trusted.app = app
    assert req_trusted.client_ip == "203.0.113.5"


# ---------------------------------------------------------------------------
# 2. Opt-in Mission Control Dashboard
# ---------------------------------------------------------------------------


def test_dashboard_is_opt_in_when_not_debug(monkeypatch):
    monkeypatch.delenv("GOBSTOPPER_DASHBOARD_TOKEN", raising=False)
    app = Gobstopper(debug=False)

    client = TestClient(app, raise_server_errors=False)
    resp = client.get("/_gobstopper/routes")
    assert resp.status == 404

    # Enabling explicitly mounts the dashboard (403 without token when debug=False)
    app_enabled = Gobstopper(debug=False, enable_dashboard=True)
    client2 = TestClient(app_enabled, raise_server_errors=False)
    resp2 = client2.get("/_gobstopper/routes")
    assert resp2.status == 403


# ---------------------------------------------------------------------------
# 3. Custom /ready readiness checks
# ---------------------------------------------------------------------------


def test_readiness_checks_pass_fail_exception_and_timeout():
    app = Gobstopper()
    app.add_readiness_check("cache", lambda: True)

    async def db_ok():
        return True

    app.add_readiness_check("db", db_ok)

    client = TestClient(app, raise_server_errors=False)
    r_ok = client.get("/ready")
    assert r_ok.status == 200
    body = r_ok.json()
    assert body["status"] == "ok"
    assert body["checks"]["cache"] == "ok"
    assert body["checks"]["db"] == "ok"

    # Failing + raising + timing-out checks
    app2 = Gobstopper()
    app2.add_readiness_check("ok_dep", lambda: True)
    app2.add_readiness_check("down_dep", lambda: False)

    async def boom():
        raise RuntimeError("connection refused")

    async def slow():
        await asyncio.sleep(1.0)
        return True

    app2.add_readiness_check("boom_dep", boom)
    app2.add_readiness_check("slow_dep", slow, timeout=0.05)

    client2 = TestClient(app2, raise_server_errors=False)
    r_fail = client2.get("/ready")
    assert r_fail.status == 503
    body = r_fail.json()
    assert body["status"] == "degraded"
    assert body["checks"]["ok_dep"] == "ok"
    assert body["checks"]["down_dep"] == "failed"
    assert body["checks"]["boom_dep"] == "error: RuntimeError"
    assert body["checks"]["slow_dep"].startswith("timeout")


# ---------------------------------------------------------------------------
# 4. Distributed RedisTokenBucketLimiter + @rate_limit
# ---------------------------------------------------------------------------


class _FakeEvalRedis:
    """In-memory async Redis stub executing token-bucket math for ``eval``."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self._state: dict[str, tuple[float, float]] = {}

    async def eval(self, script, numkeys, key, rate, capacity, now, cost, ttl):
        if self.fail:
            raise ConnectionError("redis unavailable")
        tokens, last = self._state.get(key, (float(capacity), float(now)))
        elapsed = max(0.0, float(now) - last)
        tokens = min(float(capacity), tokens + elapsed * float(rate))
        if tokens >= float(cost):
            tokens -= float(cost)
            self._state[key] = (tokens, float(now))
            return 1
        self._state[key] = (tokens, float(now))
        return 0


def test_redis_rate_limiter_enforces_burst_and_fail_policy():
    redis = _FakeEvalRedis()
    limiter = RedisTokenBucketLimiter(redis, rate=0.01, capacity=2)
    app = Gobstopper()

    @app.get("/limited")
    @rate_limit(limiter, key=lambda _req: "tenant-1")
    async def limited(request):
        return {"ok": True}

    client = TestClient(app, raise_server_errors=False)
    assert client.get("/limited").status == 200
    assert client.get("/limited").status == 200
    r3 = client.get("/limited")
    assert r3.status == 429

    # Fail-open vs fail-closed when Redis errors
    down = _FakeEvalRedis(fail=True)
    assert asyncio.run(
        RedisTokenBucketLimiter(down, rate=1, capacity=1, fail_open=True).allow("k")
    ) is True
    assert asyncio.run(
        RedisTokenBucketLimiter(down, rate=1, capacity=1, fail_open=False).allow("k")
    ) is False


# ---------------------------------------------------------------------------
# 5. Distributed AsyncRedisCacheStore + CacheFacade
# ---------------------------------------------------------------------------


class _FakeAsyncRedisKV:
    def __init__(self):
        self._store: dict[str, bytes] = {}

    async def get(self, key: str):
        return self._store.get(key)

    async def set(self, key: str, value: bytes, ex: int | None = None):
        self._store[key] = value if isinstance(value, bytes) else value.encode("utf-8")

    async def delete(self, *keys: str):
        for k in keys:
            self._store.pop(k, None)

    async def scan(self, cursor: int = 0, match: str = "*", count: int = 200):
        matched = [k for k in list(self._store.keys()) if fnmatch.fnmatch(k, match)]
        return 0, matched


@pytest.mark.asyncio
async def test_async_redis_cache_store_and_facade_roundtrip():
    redis = _FakeAsyncRedisKV()
    l2 = AsyncRedisCacheStore(redis, key_prefix="test:cache:")

    worker_a = CacheFacade(
        l1=MemoryCacheStore(),
        l2=l2,
        cache_enabled=True,
        cache_l2_enabled=True,
    )
    worker_b = CacheFacade(
        l1=MemoryCacheStore(),
        l2=l2,
        cache_enabled=True,
        cache_l2_enabled=True,
    )

    await worker_a.async_set("users:42", {"name": "Ada"}, ttl=60.0)
    await worker_a.async_set("users:43", {"name": "Grace"}, ttl=60.0)
    await worker_a.async_set("orders:1", {"total": 99}, ttl=60.0)

    # Worker B has empty L1; reads through L2 and warms L1
    hit = await worker_b.async_get("users:42")
    assert hit == {"name": "Ada"}
    assert worker_b.l1.get("users:42") is not None

    # async_get_or_set uses loader once
    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        return {"computed": 123}

    v1 = await worker_b.async_get_or_set("calc:1", loader, ttl=60.0)
    v2 = await worker_a.async_get_or_set("calc:1", loader, ttl=60.0)
    assert v1 == {"computed": 123}
    assert v2 == {"computed": 123}
    assert calls == 1

    # Prefix invalidation clears L1 + L2 matching keys only
    removed = await worker_a.async_invalidate_prefix("users:")
    assert removed >= 2
    assert await worker_b.async_get("users:43") is None
    assert await worker_b.async_get("orders:1") == {"total": 99}


# ---------------------------------------------------------------------------
# 6. PostgresTaskStorage (SKIP LOCKED) + multi-worker TaskQueue
# ---------------------------------------------------------------------------


class _FakeAsyncPGPool:
    """In-memory asyncpg pool stub validating SQL and emulating SKIP LOCKED claims."""

    def __init__(self):
        self.rows: dict[str, dict[str, Any]] = {}
        self.executed_sql: list[str] = []

    @asynccontextmanager
    async def acquire(self):
        yield _FakeAsyncPGConn(self)


class _FakeAsyncPGConn:
    def __init__(self, pool: _FakeAsyncPGPool):
        self._pool = pool

    async def execute(self, sql: str, *args):
        self._pool.executed_sql.append(sql)
        if "INSERT INTO" in sql:
            row = {
                "id": args[0],
                "name": args[1],
                "category": args[2],
                "priority": args[3],
                "status": args[4],
                "created_at": args[5],
                "started_at": args[6],
                "completed_at": args[7],
                "elapsed_seconds": args[8],
                "result": args[9],
                "error": args[10],
                "retry_count": args[11],
                "max_retries": args[12],
                "attempt": args[13],
                "max_attempts": args[14],
                "idempotency_key": args[15],
                "not_before": args[16],
                "next_attempt_at": args[17],
                "lease_owner": args[18],
                "lease_expires_at": args[19],
                "claimed_at": args[20],
                "last_heartbeat_at": args[21],
                "args": args[22],
                "kwargs": args[23],
                "progress": args[24],
                "progress_message": args[25],
            }
            self._pool.rows[row["id"]] = row
            return "INSERT 0 1"
        if "SET lease_expires_at" in sql:
            return "UPDATE 1"
        if "SET status = 'retry'" in sql:
            return "UPDATE 0"
        if "DELETE FROM" in sql:
            return "DELETE 0"
        return "OK"

    async def fetchrow(self, sql: str, *args):
        self._pool.executed_sql.append(sql)
        if "WHERE id = $1" in sql:
            return self._pool.rows.get(args[0])
        if "WHERE idempotency_key = $1" in sql:
            for r in self._pool.rows.values():
                if r["idempotency_key"] == args[0]:
                    return r
            return None
        if "FOR UPDATE SKIP LOCKED" in sql:
            category, now, worker_id, lease_expires = args
            candidates = [
                r
                for r in self._pool.rows.values()
                if r["category"] == category and r["status"] in ("pending", "retry")
            ]
            if not candidates:
                return None
            candidates.sort(key=lambda r: (-r["priority"], r["created_at"]))
            chosen = candidates[0]
            chosen["status"] = "started"
            chosen["started_at"] = chosen["started_at"] or now
            chosen["lease_owner"] = worker_id
            chosen["lease_expires_at"] = lease_expires
            chosen["claimed_at"] = now
            chosen["last_heartbeat_at"] = now
            return chosen
        return None

    async def fetch(self, sql: str, *args):
        self._pool.executed_sql.append(sql)
        return list(self._pool.rows.values())


def test_postgres_task_storage_rejects_unsafe_table_name():
    with pytest.raises(ValueError, match="Unsafe SQL table identifier"):
        PostgresTaskStorage(_FakeAsyncPGPool(), table="tasks; DROP TABLE users")


@pytest.mark.asyncio
async def test_postgres_task_storage_runs_in_non_primary_worker(monkeypatch):
    # Simulate Granian non-primary worker process (worker ID 3)
    monkeypatch.setenv("GRANIAN_WORKER_ID", "3")
    monkeypatch.delenv("GOBSTOPPER_FORCE_WORKERS", raising=False)

    # Local (non-distributed) storage should still refuse non-primary worker enqueue
    class _LocalDummyStorage:
        def save_task(self, t):
            pass

    local_q = TaskQueue(enabled=True, storage_factory=lambda: _LocalDummyStorage())

    @local_q.register_task("ping")
    async def _local_ping():
        return "pong"

    with pytest.raises(RuntimeError, match="Cannot queue tasks from non-main worker"):
        await local_q.add_task("ping")

    # Distributed PostgresTaskStorage bypasses the single-worker DuckDB guard!
    pool = _FakeAsyncPGPool()
    pg_storage = PostgresTaskStorage(pool, table="public.app_tasks")
    await pg_storage.ensure_schema()

    q = TaskQueue(enabled=True, storage_factory=lambda: pg_storage)

    @q.register_task("double", category="math")
    async def double(x: int) -> int:
        return x * 2

    task_id = await q.add_task("double", "math", TaskPriority.HIGH, 0, 21)
    await q.start_workers("math", worker_count=1)

    try:
        deadline = time.monotonic() + 2.0
        info = None
        while time.monotonic() < deadline:
            info = await q.get_task_info(task_id)
            if info and info.status == TaskStatus.SUCCESS:
                break
            await asyncio.sleep(0.02)

        assert info is not None
        assert info.status == TaskStatus.SUCCESS
        assert info.result == 42
        assert any("FOR UPDATE SKIP LOCKED" in s for s in pool.executed_sql)
    finally:
        await q.shutdown()


# ---------------------------------------------------------------------------
# 7. Multi-worker WebSocketManager + RedisPubSubBroker
# ---------------------------------------------------------------------------


class _FakePubSubChannel:
    def __init__(self):
        self._subscribers: list[asyncio.Queue] = []

    def pubsub(self):
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.append(q)
        return _FakePubSubReader(q, self._subscribers)

    async def publish(self, channel: str, data: bytes):
        for q in list(self._subscribers):
            await q.put({"type": "message", "channel": channel, "data": data})


class _FakePubSubReader:
    def __init__(self, queue: asyncio.Queue, registry: list[asyncio.Queue]):
        self._queue = queue
        self._registry = registry

    async def subscribe(self, channel: str):
        return None

    async def unsubscribe(self, channel: str):
        if self._queue in self._registry:
            self._registry.remove(self._queue)

    async def close(self):
        return None

    async def listen(self):
        while True:
            item = await self._queue.get()
            yield item


class _FakeWS:
    def __init__(self):
        self.sent: list[str] = []

    async def send_text(self, message: str):
        self.sent.append(message)


@pytest.mark.asyncio
async def test_websocket_manager_redis_pubsub_cross_worker_broadcast():
    bus = _FakePubSubChannel()
    worker1 = WebSocketManager()
    worker2 = WebSocketManager()

    worker1.attach_broker(RedisPubSubBroker(bus, channel="test:ws"))
    worker2.attach_broker(RedisPubSubBroker(bus, channel="test:ws"))

    ws1 = _FakeWS()
    ws2 = _FakeWS()
    worker1.add_connection("c1", ws1)  # type: ignore[arg-type]
    worker1.join_room("c1", "lobby")
    worker2.add_connection("c2", ws2)  # type: ignore[arg-type]
    worker2.join_room("c2", "lobby")

    await worker1.start_broker()
    await worker2.start_broker()
    try:
        await worker1.broadcast_to_room("lobby", "hello from worker 1")
        await asyncio.sleep(0.05)
        assert ws1.sent == ["hello from worker 1"]
        assert ws2.sent == ["hello from worker 1"]

        await worker2.broadcast_to_all("global notice")
        await asyncio.sleep(0.05)
        assert ws1.sent[-1] == "global notice"
        assert ws2.sent[-1] == "global notice"
    finally:
        await worker1.stop_broker()
        await worker2.stop_broker()


# ---------------------------------------------------------------------------
# 8. ObservabilityMiddleware (W3C traceparent + Prometheus /metrics)
# ---------------------------------------------------------------------------


def test_parse_traceparent_validation():
    tid = "4bf92f3577b34da6a3ce929d0e0e4736"
    sid = "00f067aa0ba902b7"
    assert parse_traceparent(f"00-{tid}-{sid}-01") == (tid, sid, "01")
    # Invalid / all-zero / version ff rejected
    assert parse_traceparent(None) is None
    assert parse_traceparent("not-a-trace") is None
    assert parse_traceparent(f"00-{'0'*32}-{sid}-01") is None
    assert parse_traceparent(f"00-{tid}-{'0'*16}-01") is None
    assert parse_traceparent(f"ff-{tid}-{sid}-01") is None


def test_observability_middleware_traceparent_and_prometheus_metrics():
    app = Gobstopper()
    obs = ObservabilityMiddleware(service_name="enterprise-test", access_log=False)
    app.add_middleware(obs, priority=95)
    obs.mount_metrics(app, path="/metrics", auth_token="prom-secret")

    @app.get("/users/<int:user_id>")
    async def get_user(request, user_id: int):
        return {
            "user_id": user_id,
            "trace_id": request.trace_id,
            "span_id": request.span_id,
        }

    incoming_tid = "4bf92f3577b34da6a3ce929d0e0e4736"
    incoming_parent = "00f067aa0ba902b7"
    incoming_tp = f"00-{incoming_tid}-{incoming_parent}-01"

    client = TestClient(app, raise_server_errors=False)
    # 1. Request without traceparent -> generates valid W3C traceparent
    r1 = client.get("/users/1")
    assert r1.status == 200
    tp1 = r1.headers.get("traceparent", "")
    assert re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-01", tp1)
    data1 = r1.json()
    assert data1["trace_id"] == tp1.split("-")[1]
    assert data1["span_id"] == tp1.split("-")[2]

    # 2. Request with valid traceparent -> preserves trace_id, mints new span_id
    r2 = client.get("/users/2", headers={"traceparent": incoming_tp})
    assert r2.status == 200
    tp2 = r2.headers.get("traceparent", "")
    assert tp2.startswith(f"00-{incoming_tid}-")
    assert tp2.split("-")[2] != incoming_parent
    assert r2.json()["trace_id"] == incoming_tid

    # 3. /metrics rejects missing/wrong token
    r_unauth = client.get("/metrics")
    assert r_unauth.status == 401

    # 4. /metrics returns Prometheus exposition format with route template (low cardinality)
    r_prom = client.get(
        "/metrics", headers={"Authorization": "Bearer prom-secret"}
    )
    assert r_prom.status == 200
    assert "text/plain; version=0.0.4" in r_prom.headers.get("content-type", "")
    prom_text = r_prom.text()
    assert (
        'gobstopper_http_requests_total{method="GET",route="/users/<int:user_id>",status="200"} 2'
        in prom_text
    )
    assert (
        'gobstopper_http_request_duration_seconds_count{method="GET",route="/users/<int:user_id>"} 2'
        in prom_text
    )
    # Raw user IDs must never appear as metric labels (cardinality protection)
    assert "/users/1" not in prom_text
    assert "/users/2" not in prom_text
    # /metrics itself is excluded from counters
    assert 'route="/metrics"' not in prom_text
    assert "gobstopper_http_requests_in_flight 0" in prom_text
