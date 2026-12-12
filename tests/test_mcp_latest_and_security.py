"""Phase B & C tests: MCP security lockdown, Streamable HTTP, 2026-07-28 stateless core,
structured outputs, RFC 9728 OAuth 2.1, middleware/providers/transforms, Tasks, and OpenAPI bridge.
"""

from __future__ import annotations

import asyncio
import base64
from typing import Annotated

import msgspec
import pytest

from gobstopper import Gobstopper, Query
from gobstopper.extensions.mcp import (
    LATEST_PROTOCOL_VERSION,
    MCP,
    ComponentAuth,
    Icon,
    LocalProvider,
    MCPAuth,
    MCPCache,
    MCPClient,
    MCPContext,
    MCPRateLimiter,
    MCPServer,
    Namespace,
    OAuthBearerAuth,
    OAuthProtectedResourceConfig,
    ResourceLink,
    STDIOTransport,
)
from gobstopper.extensions.mcp.client import _parse_sse_messages
from gobstopper.extensions.mcp.docs import mcp_docs_html
from gobstopper.testing import TestClient


class SearchFilter(msgspec.Struct):
    query: Annotated[str, msgspec.Meta(min_length=1)]
    limit: int = 10


class SearchHit(msgspec.Struct):
    id: int
    title: str


class SearchOutput(msgspec.Struct):
    total: int
    hits: list[SearchHit]


# ---------------------------------------------------------------------------
# 1. P0 Security: Auth never bypassed by docs, Origin DNS rebinding, XSS, RBAC
# ---------------------------------------------------------------------------


def test_mcp_docs_does_not_overwrite_auth_and_escapes_xss():
    app = Gobstopper()
    mcp = MCP(app, name="secure-mcp")
    auth = MCPAuth(secret_key="super-secret-key-for-mcp-testing")
    comp_auth = ComponentAuth(auth)

    @mcp.tool(name='evil<script>alert(1)</script>')
    async def evil_tool(x: str) -> str:
        """Desc with <img src=x onerror=alert(1)>"""
        return x

    @mcp.tool()
    @comp_auth.require_tool("admin_op", "admin")
    async def admin_op() -> str:
        return "secret"

    @mcp.resource_template("users://{uid}/secret")
    @comp_auth.require_resource("users://{uid}/secret", "admin")
    async def user_secret(uid: str) -> dict:
        return {"uid": uid, "secret": "top-secret"}

    @mcp.prompt()
    @comp_auth.require_prompt("admin_prompt", "admin")
    def admin_prompt(topic: str) -> str:
        return f"Admin prompt for {topic}"

    # Explicitly enable docs WITH auth -> docs MUST NOT bypass auth or clobber GET /mcp!
    mcp.mount(app, path="/mcp", enable_docs=True, auth=auth, component_auth=comp_auth)

    client = TestClient(app, raise_server_errors=False)

    # Unauthenticated GET /mcp, /mcp/ui, /mcp/manifest.json, POST /mcp ALL rejected with 401
    assert client.get("/mcp").status == 401
    assert client.get("/mcp/ui").status == 401
    assert client.get("/mcp/manifest.json").status == 401
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status == 401

    viewer_token = auth.generate_token("alice", roles={"viewer"})
    admin_token = auth.generate_token("root", roles={"admin"})
    viewer_hdrs = {"Authorization": f"Bearer {viewer_token}"}
    admin_hdrs = {"Authorization": f"Bearer {admin_token}"}

    # Viewer cannot enumerate admin tool, admin resource template, or admin prompt
    r_tools = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers=viewer_hdrs,
    )
    assert r_tools.status == 200
    tool_names = [t["name"] for t in r_tools.json()["result"]["tools"]]
    assert "admin_op" not in tool_names

    r_tpls = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "resources/templates/list"},
        headers=viewer_hdrs,
    )
    assert r_tpls.json()["result"]["resourceTemplates"] == []

    r_prompts = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "prompts/list"},
        headers=viewer_hdrs,
    )
    assert r_prompts.json()["result"]["prompts"] == []

    # Viewer blocked on templated resource read & prompt get with 403!
    r_res_forbid = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "users://42/secret"}},
        headers=viewer_hdrs,
    )
    assert r_res_forbid.status == 403

    r_prompt_forbid = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 5, "method": "prompts/get", "params": {"name": "admin_prompt", "arguments": {"topic": "x"}}},
        headers=viewer_hdrs,
    )
    assert r_prompt_forbid.status == 403

    # Admin succeeds on templated resource read & prompt get
    r_res_ok = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "users://42/secret"}},
        headers=admin_hdrs,
    )
    assert r_res_ok.status == 200
    assert '"top-secret"' in r_res_ok.json()["result"]["contents"][0]["text"]

    # Docs UI escapes XSS payloads
    r_ui = client.get("/mcp/ui", headers=admin_hdrs)
    assert r_ui.status == 200
    body = r_ui.text()
    assert "<script>alert(1)</script>" not in body
    assert "<img src=x onerror=alert(1)>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body

    raw_html = mcp_docs_html({"name": "<b>x</b>", "tools": []}, endpoint='/mcp" onclick="alert(1)')
    assert 'onclick="alert(1)' not in raw_html


def test_mcp_origin_header_dns_rebinding_protection():
    app = Gobstopper()
    mcp = MCP(app, name="origin-test")

    @mcp.tool()
    async def ok() -> str:
        return "ok"

    mcp.mount(app, path="/mcp")
    client = TestClient(app, raise_server_errors=False)

    # Foreign Origin blocked with 403 (DNS rebinding defense)
    r_bad = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Origin": "https://attacker.evil", "Host": "localhost:8000"},
    )
    assert r_bad.status == 403

    # Localhost Origin allowed by default
    r_local = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Origin": "http://localhost:3000", "Host": "localhost:8000"},
    )
    assert r_local.status == 200
    assert r_local.json()["result"] == {}


# ---------------------------------------------------------------------------
# 2. Streamable HTTP, 2026-07-28 Stateless Core, Structured Outputs & Rich Content
# ---------------------------------------------------------------------------


def test_mcp_streamable_http_stateless_core_structured_output_and_sse():
    app = Gobstopper()
    mcp = MCP(
        app,
        name="enterprise-mcp",
        title="Enterprise MCP",
        icons=[Icon(src="https://example.com/icon.png", mime_type="image/png")],
    )

    @mcp.tool(title="Search Docs", read_only=True, idempotent=True)
    async def search_docs(filt: SearchFilter, ctx: MCPContext) -> SearchOutput:
        """Search documents with typed filter."""
        await ctx.report_progress(0.5, total=1.0, message="Scanning index")
        await ctx.log("info", {"query": filt.query}, logger_name="search")
        return SearchOutput(total=1, hits=[SearchHit(id=1, title=f"Match: {filt.query}")])

    @mcp.tool()
    def plain_echo(msg: str) -> str:
        return msg

    @mcp.tool()
    async def link_tool() -> ResourceLink:
        return ResourceLink(uri="blob://logo", name="Logo", mime_type="image/png")

    @mcp.resource("blob://logo", mime_type="image/png")
    def logo_bytes() -> bytes:
        return b"\x89PNG\r\n"

    @mcp.completion("ref/resource", "users://{uid}")
    def complete_uid(arg_name: str, value: str) -> list[str]:
        return [u for u in ("u-100", "u-200", "u-201") if u.startswith(value)]

    mcp.mount(app, path="/mcp", stateless=False)
    client = TestClient(app, raise_server_errors=False)

    # 1. Initialize negotiates version & emits session header + title + icons
    r_init = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2026-07-28"},
        },
    )
    assert r_init.status == 200
    assert r_init.headers.get("mcp-protocol-version") == "2026-07-28"
    sid = r_init.headers.get("mcp-session-id")
    assert sid
    init_res = r_init.json()["result"]
    assert init_res["protocolVersion"] == "2026-07-28"
    assert init_res["serverInfo"]["title"] == "Enterprise MCP"
    assert init_res["serverInfo"]["icons"][0]["src"] == "https://example.com/icon.png"

    # 2. Notification returns 202 Accepted with empty body
    r_notif = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
    )
    assert r_notif.status == 202

    # 3. 2026-07-28 stateless call with MCP-Protocol-Version + Mcp-Method + outputSchema
    r_list = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        headers={"MCP-Protocol-Version": LATEST_PROTOCOL_VERSION, "Mcp-Method": "tools/list"},
    )
    tools_by_name = {t["name"]: t for t in r_list.json()["result"]["tools"]}
    sd = tools_by_name["search_docs"]
    assert sd["title"] == "Search Docs"
    assert sd["annotations"]["readOnlyHint"] is True
    assert sd["annotations"]["idempotentHint"] is True
    assert sd["outputSchema"]["type"] == "object"
    assert "SearchFilter" in sd["inputSchema"]["$defs"]

    # 4. Streamable HTTP SSE progress + log + structuredContent!
    r_sse = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "search_docs",
                "arguments": {"filt": {"query": "gobstopper", "limit": 5}},
                "_meta": {"progressToken": "tok-1"},
            },
        },
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert r_sse.status == 200
    assert "text/event-stream" in r_sse.headers.get("content-type", "")
    sse_events = _parse_sse_messages(r_sse.body)
    assert len(sse_events) == 3
    assert sse_events[0]["method"] == "notifications/progress"
    assert sse_events[0]["params"]["progressToken"] == "tok-1"
    assert sse_events[1]["method"] == "notifications/message"
    final = sse_events[2]["result"]
    assert final["structuredContent"] == {
        "total": 1,
        "hits": [{"id": 1, "title": "Match: gobstopper"}],
    }

    # 5. Plain string tool is NOT double-JSON-quoted
    r_echo = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "plain_echo", "arguments": {"msg": "hello"}}},
    )
    assert r_echo.json()["result"]["content"][0]["text"] == "hello"

    # 6. Rich ResourceLink content & binary blob resource
    r_link = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "link_tool", "arguments": {}}},
    )
    assert r_link.json()["result"]["content"][0]["type"] == "resource_link"

    r_blob = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "blob://logo"}},
    )
    blob_b64 = r_blob.json()["result"]["contents"][0]["blob"]
    assert base64.b64decode(blob_b64) == b"\x89PNG\r\n"

    # 7. Completions & exact JSON-RPC -32601 Method Not Found
    r_comp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 7,
            "method": "completion/complete",
            "params": {
                "ref": {"type": "ref/resource", "uri": "users://{uid}"},
                "argument": {"name": "uid", "value": "u-2"},
            },
        },
    )
    assert r_comp.json()["result"]["completion"]["values"] == ["u-200", "u-201"]

    r_unknown = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 8, "method": "nonexistent/method"},
    )
    assert r_unknown.json()["error"]["code"] == -32601

    # 8. Unsupported protocol version -> 400; GET with SSE -> 200; DELETE -> 204
    assert (
        client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 9, "method": "ping"},
            headers={"MCP-Protocol-Version": "1999-01-01"},
        ).status
        == 400
    )
    r_get_sse = client.get("/mcp", headers={"Accept": "text/event-stream"})
    assert r_get_sse.status == 200
    assert "text/event-stream" in r_get_sse.headers.get("content-type", "")
    assert client.delete("/mcp", headers={"Mcp-Session-Id": sid}).status == 204


# ---------------------------------------------------------------------------
# 3. OAuth 2.1 + RFC 9728 Protected Resource Metadata + RFC 8707 Audience
# ---------------------------------------------------------------------------


def test_mcp_oauth21_rfc9728_metadata_and_scope_challenges():
    app = Gobstopper()
    mcp = MCP(app, name="oauth-mcp")

    @mcp.tool()
    async def billing_read() -> dict:
        return {"balance": 100}

    prm = OAuthProtectedResourceConfig(
        resource="https://api.example.com/mcp",
        authorization_servers=["https://idp.example.com"],
        scopes_supported=["mcp:read", "mcp:write"],
    )

    async def verify_jwt(token: str):
        if token == "good-read":
            return {"sub": "u1", "aud": "https://api.example.com/mcp", "scope": "mcp:read"}
        if token == "good-write":
            return {"sub": "u1", "aud": "https://api.example.com/mcp", "scope": "mcp:read mcp:write"}
        if token == "wrong-aud":
            return {"sub": "u1", "aud": "https://other.example.com", "scope": "mcp:read mcp:write"}
        return None

    oauth = OAuthBearerAuth(
        verify_jwt,
        resource_config=prm,
        required_scopes={"mcp:read", "mcp:write"},
    )
    mcp.mount(app, path="/mcp", auth=oauth)

    client = TestClient(app, raise_server_errors=False)

    # RFC 9728 metadata endpoints served cleanly
    r_meta = client.get("/.well-known/oauth-protected-resource/mcp")
    assert r_meta.status == 200
    assert r_meta.json()["resource"] == "https://api.example.com/mcp"
    assert r_meta.json()["authorization_servers"] == ["https://idp.example.com"]

    # Missing token -> 401 with WWW-Authenticate resource_metadata
    r_401 = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r_401.status == 401
    assert "resource_metadata=" in r_401.headers.get("www-authenticate", "")

    # Wrong RFC 8707 audience -> 401
    r_aud = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
        headers={"Authorization": "Bearer wrong-aud"},
    )
    assert r_aud.status == 401

    # Valid token missing required scope -> 403 insufficient_scope
    r_403 = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
        headers={"Authorization": "Bearer good-read"},
    )
    assert r_403.status == 403
    www_403 = r_403.headers.get("www-authenticate", "")
    assert "insufficient_scope" in www_403
    assert "mcp:write" in www_403

    # Valid token with all required scopes -> 200
    r_200 = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
        headers={"Authorization": "Bearer good-write"},
    )
    assert r_200.status == 200


# ---------------------------------------------------------------------------
# 4. Middleware, Providers, Transforms, STDIO, Tasks Extension & OpenAPI Bridge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_middleware_providers_transforms_stdio_and_tasks():
    server = MCPServer(name="wired-mcp")
    calls = 0

    @server.tool()
    async def compute(payload: dict) -> dict:
        nonlocal calls
        calls += 1
        return {"calls": calls, "payload": payload}

    # Wire MCPCache (must handle nested dicts/lists!) + MCPRateLimiter + Provider + Transform
    server.add_middleware(MCPCache(ttl=60))
    server.add_middleware(MCPRateLimiter(calls_per_minute=2, calls_per_hour=10))

    provider = LocalProvider()
    provider.add_tool("remote_ping", lambda: "pong")
    server.add_provider(provider)
    server.add_transform(Namespace("ext"))
    server.enable_tasks()

    # Nested dict/list arguments do NOT crash MCPCache and hit cache on 2nd call!
    nested = {"items": [1, 2, {"a": "b"}]}
    res1 = await server.handle_request("tools/call", {"name": "compute", "arguments": {"payload": nested}})
    res2 = await server.handle_request("tools/call", {"name": "compute", "arguments": {"payload": nested}})
    assert res1["structuredContent"]["calls"] == 1
    assert res2["structuredContent"]["calls"] == 1  # cached!

    # Provider + Transform applied on tools/list
    listed = await server.handle_request("tools/list", {})
    names = [t["name"] for t in listed["tools"]]
    assert "ext_compute" in names
    assert "ext_remote_ping" in names

    # MCPRateLimiter enforces configured limit with accurate error message
    await server.handle_request("tools/call", {"name": "compute", "arguments": {"payload": {"k": 1}}})
    with pytest.raises(ValueError, match="2 calls/minute"):
        await server.handle_request("tools/call", {"name": "compute", "arguments": {"payload": {"k": 2}}})

    # STDIOTransport returns None for notifications and -32601 for unknown methods
    stdio = STDIOTransport(server)
    assert await stdio.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    err_msg = await stdio.handle_message({"jsonrpc": "2.0", "id": 9, "method": "no/such/method"})
    assert err_msg is not None and err_msg["error"]["code"] == -32601

    # MCP Tasks extension
    task_server = MCPServer(name="tasks-mcp").enable_tasks()

    @task_server.tool()
    async def slow_job(n: int) -> dict:
        await asyncio.sleep(0.02)
        return {"doubled": n * 2}

    started = await task_server.handle_request(
        "tools/call",
        {"name": "slow_job", "arguments": {"n": 21}, "task": {"ttl": 5000}},
    )
    tid = started["task"]["taskId"]
    result = await task_server.handle_request("tasks/result", {"taskId": tid})
    assert result["structuredContent"] == {"doubled": 42}
    status = await task_server.handle_request("tasks/get", {"taskId": tid})
    assert status["status"] == "completed"


def test_mcp_expose_routes_openapi_bridge():
    app = Gobstopper()

    @app.get("/catalog")
    async def list_catalog(
        request, limit: Annotated[int, Query(ge=1, le=50)] = 10
    ) -> SearchOutput:
        """List catalog items."""
        return SearchOutput(total=1, hits=[SearchHit(id=limit, title="Widget")])

    @app.delete("/catalog/<int:item_id>")
    async def delete_item(request, item_id: int) -> dict:
        """Delete a catalog item."""
        return {"deleted": item_id}

    mcp = MCP(app, name="bridge-mcp")
    exposed = mcp.expose_routes(app)
    assert set(exposed) == {"list_catalog", "delete_item"}
    mcp.mount(app, path="/mcp")

    client = TestClient(app, raise_server_errors=False)
    r_tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = {t["name"]: t for t in r_tools.json()["result"]["tools"]}
    assert tools["list_catalog"]["annotations"]["readOnlyHint"] is True
    assert tools["list_catalog"]["outputSchema"]["type"] == "object"
    assert tools["delete_item"]["annotations"]["destructiveHint"] is True

    r_call = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "list_catalog", "arguments": {"limit": 7}},
        },
    )
    assert r_call.json()["result"]["structuredContent"] == {
        "total": 1,
        "hits": [{"id": 7, "title": "Widget"}],
    }


def test_mcp_client_nonblocking_sse_parser_and_url_handling():
    c = MCPClient("https://api.example.com/v1/mcp", bearer_token="tok-123")
    assert c._endpoint_url() == "https://api.example.com/v1/mcp"
    hdrs = c._build_headers("tools/list")
    assert hdrs["Authorization"] == "Bearer tok-123"
    assert hdrs["MCP-Protocol-Version"] == LATEST_PROTOCOL_VERSION
    assert hdrs["Mcp-Method"] == "tools/list"
    assert "text/event-stream" in hdrs["Accept"]
