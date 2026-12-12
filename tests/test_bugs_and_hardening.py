"""Phase 1 Crash-Bug & Hardening Regression Tests for Gobstopper."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gobstopper import (
    Gobstopper,
    RequestIDMiddleware,
    SSEStream,
    TokenBucketLimiter,
    WebSocket,
    WebSocketManager,
    format_sse,
)
from gobstopper.extensions.mcp.auth import AuthContext, ComponentAuth, MCPAuth
from gobstopper.extensions.mcp.server import MCP, Resource
from gobstopper.testing import TestClient
from gobstopper.utils.idempotency import use_idempotency


def test_request_id_middleware_works_with_slots_and_sanitizes_input():
    app = Gobstopper(__name__)
    app.add_middleware(RequestIDMiddleware(), priority=100)

    @app.get("/id")
    async def get_id(request):
        return {"id": request.id, "request_id": request.request_id}

    with TestClient(app) as client:
        r_good = client.get("/id", headers={"X-Request-ID": "trace-abc-123"})
        assert r_good.status == 200
        assert r_good.json() == {"id": "trace-abc-123", "request_id": "trace-abc-123"}
        assert r_good.headers["x-request-id"] == "trace-abc-123"

        # Unsafe header value with braces/newlines is replaced with a fresh UUID
        r_bad = client.get("/id", headers={"X-Request-ID": "{inject}\r\nX-Evil: 1"})
        assert r_bad.status == 200
        assert "{inject}" not in r_bad.headers["x-request-id"]


@pytest.mark.asyncio
async def test_websocket_manager_broadcast_handles_disconnects_and_prunes_rooms():
    mgr = WebSocketManager()

    class _FakeWS:
        def __init__(self, fail=False):
            self.fail = fail
            self.sent = []

        async def send_text(self, msg: str):
            if self.fail:
                raise ConnectionError("closed")
            self.sent.append(msg)

    ws_good = _FakeWS(fail=False)
    ws_dead = _FakeWS(fail=True)
    mgr.add_connection("c1", ws_good)
    mgr.add_connection("c2", ws_dead)
    mgr.join_room("c1", "room1")
    mgr.join_room("c2", "room1")

    # Previously raised RuntimeError: Set changed size during iteration
    await mgr.broadcast_to_room("room1", "hello")
    assert ws_good.sent == ["hello"]
    assert "c2" not in mgr.connections
    assert "c2" not in mgr.rooms["room1"]

    # Removing last member prunes the empty room
    mgr.remove_connection("c1")
    assert "room1" not in mgr.rooms


@pytest.mark.asyncio
async def test_websocket_send_text_large_message_uses_send_str():
    class _FakeTransport:
        def __init__(self):
            self.str_frames = []
            self.bytes_frames = []

        async def send_str(self, data: str):
            self.str_frames.append(data)

        async def send_bytes(self, data: bytes):
            self.bytes_frames.append(data)

    class _FakeProto:
        async def accept(self):
            return _FakeTransport()

    ws = WebSocket(SimpleNamespace(path="/ws"), _FakeProto())
    await ws.accept()

    big_utf8 = "🍬" * 20_000  # ~80KB UTF-8 (> 64KB chunk size)
    await ws.send_text(big_utf8)
    assert ws.transport.str_frames == [big_utf8]
    assert ws.transport.bytes_frames == []


def test_sse_stream_preserves_event_stream_content_type():
    async def gen():
        yield format_sse(event="ping", data="hello")

    stream = SSEStream(gen())
    assert stream.headers["content-type"] == "text/event-stream; charset=utf-8"

    with pytest.raises(ValueError):
        format_sse(event="bad\nevent", data="x")


def test_mcp_auth_context_and_rbac_enforcement():
    # Previously crashed at import / instantiation due to mutable default set()
    ctx1 = AuthContext()
    ctx2 = AuthContext()
    ctx1.roles.add("admin")
    assert "admin" not in ctx2.roles

    app = Gobstopper(__name__)
    mcp = MCP(app, name="enterprise")
    auth = MCPAuth(secret_key="m" * 40)
    rbac = ComponentAuth(auth)

    @mcp.tool()
    @rbac.require_tool("secret_op", "admin")
    async def secret_op(x: int) -> int:
        return x * 2

    mcp.mount(app, path="/mcp", enable_docs=False, auth=auth, component_auth=rbac)

    user_token = auth.generate_token("u1", roles={"viewer"})
    admin_token = auth.generate_token("a1", roles={"admin"})

    with TestClient(app) as client:
        # Unauthenticated -> 401
        r_unauth = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert r_unauth.status == 401

        # Authenticated viewer calling admin tool -> 403
        r_forbid = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {user_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "secret_op", "arguments": {"x": 5}},
            },
        )
        assert r_forbid.status == 403

        # Admin succeeds -> 200
        r_ok = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "secret_op", "arguments": {"x": 5}},
            },
        )
        assert r_ok.status == 200
        assert r_ok.json()["result"]["content"][0]["text"] == "10"

        # Non-dict JSON-RPC payload -> 400 (no AttributeError crash)
        r_bad = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {admin_token}"},
            json=[1, 2, 3],
        )
        assert r_bad.status == 400


def test_mcp_resource_template_escapes_dots():
    res = Resource(
        uri="file://v1.0/items/{item_id}",
        name="item",
        description="",
        mime_type="application/json",
        handler=lambda item_id: item_id,
        is_template=True,
    )
    assert res.matches("file://v1.0/items/42") == {"item_id": "42"}
    assert res.matches("file://v1X0/items/42") is None


def test_mount_works_with_non_mapping_rsgi_scope():
    parent = Gobstopper("parent")
    sub = Gobstopper("sub")

    @sub.get("/ping")
    async def ping(request):
        return {"sub": True, "path": request.path}

    parent.mount("/api/v1", sub)

    with TestClient(parent) as client:
        r = client.get("/api/v1/ping")
        assert r.status == 200
        assert r.json() == {"sub": True, "path": "/ping"}


def test_failing_middleware_is_not_invoked_twice():
    app = Gobstopper(__name__)
    calls = 0

    def broken_mw(request, next_handler):
        nonlocal calls
        calls += 1
        raise RuntimeError("boom")

    app.add_middleware(broken_mw)

    @app.get("/x")
    async def x(request):
        return {"ok": True}

    with TestClient(app, raise_server_errors=False) as client:
        r = client.get("/x")
        assert r.status == 500
        assert calls == 1


def test_health_ready_reflects_draining_state():
    app = Gobstopper(__name__)

    with TestClient(app, raise_server_errors=False) as client:
        assert client.get("/health").status == 200
        assert client.get("/ready").status == 200

        # Simulate graceful shutdown draining
        app._accepting_requests = False
        assert client.get("/ready").status == 503


def test_dashboard_auth_and_json_403(monkeypatch):
    monkeypatch.setenv("GOBSTOPPER_DASHBOARD_TOKEN", "super-secret-token")
    app = Gobstopper(__name__, debug=False)

    with TestClient(app) as client:
        r_denied = client.get("/_gobstopper/routes")
        assert r_denied.status == 403
        # Must be valid JSON (previously returned Python dict repr!)
        assert r_denied.json() == {"error": "Unauthorized"}

        r_ok = client.get(
            "/_gobstopper/routes",
            headers={"Authorization": "Bearer super-secret-token"},
        )
        assert r_ok.status == 200
        assert isinstance(r_ok.json(), list)


def test_rate_limiter_bounds_memory_and_idempotency_scopes_users():
    limiter = TokenBucketLimiter(rate=10, capacity=2, max_buckets=5)
    for i in range(50):
        limiter.allow(f"ip-{i}")
    assert len(limiter._buckets) <= 5

    app = Gobstopper(__name__)
    counter = {"n": 0}

    @app.post("/pay")
    @use_idempotency(ttl_seconds=60)
    async def pay(request):
        counter["n"] += 1
        return {"charge": counter["n"], "user": request.headers.get("authorization")}

    with TestClient(app) as client:
        # User A sends key "k1"
        r_a1 = client.post(
            "/pay",
            headers={"Idempotency-Key": "k1", "Authorization": "Bearer userA"},
        )
        r_a2 = client.post(
            "/pay",
            headers={"Idempotency-Key": "k1", "Authorization": "Bearer userA"},
        )
        assert r_a1.json() == r_a2.json()
        assert counter["n"] == 1

        # User B sending the same key "k1" MUST NOT receive User A's response!
        r_b = client.post(
            "/pay",
            headers={"Idempotency-Key": "k1", "Authorization": "Bearer userB"},
        )
        assert r_b.json()["user"] == "Bearer userB"
        assert r_b.json()["charge"] == 2
