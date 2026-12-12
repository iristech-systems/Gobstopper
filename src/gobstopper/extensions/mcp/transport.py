"""MCP Transports: Streamable HTTP (2025-03-26 -> 2026-07-28 Stateless Core) and Async STDIO.

Security & spec highlights:
- **Mandatory ``Origin`` header validation** (blocks DNS rebinding attacks with ``403``)
- **Stateless Core (``2026-07-28``)**: ``MCP-Protocol-Version``, ``Mcp-Method``, and
  ``_meta["io.modelcontextprotocol/protocolVersion"]`` with zero sticky-session requirement
- **Streamable HTTP (``2025-03-26``+)**: single endpoint handling ``POST`` (JSON or SSE
  stream when ``Accept: text/event-stream`` or progress/log events fire), ``GET`` (SSE
  server-to-client stream), ``DELETE`` (session close), and ``202 Accepted`` for JSON-RPC
  notifications
- **RFC 9728 Protected Resource Metadata**: auto-mounts ``/.well-known/oauth-protected-resource``
  and returns compliant ``WWW-Authenticate`` headers on ``401`` / ``403``
- **Complete RBAC enforcement**: checks ``tools/call``, ``resources/read`` (including URI
  templates!), ``prompts/get``, AND filters ``*/list`` responses
- **Single-loop Async STDIO**: preserves event loop & pools across messages and never
  responds to JSON-RPC notifications
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import secrets
import sys
from typing import Any
from urllib.parse import urlparse

import msgspec

from .server import (
    ERR_INTERNAL,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_PARSE,
    LATEST_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    MCPContext,
    MCPError,
    MCPServer,
)

_JSON_ENC = msgspec.json.Encoder()
_JSON_DEC = msgspec.json.Decoder()

_LOCALHOST_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


def _is_origin_allowed(
    origin: str | None,
    host_header: str | None,
    allowed_origins: list[str] | None,
) -> bool:
    """Validate incoming HTTP ``Origin`` header per MCP Streamable HTTP DNS rebinding policy."""
    if not origin:
        # Non-browser native/CLI MCP clients typically omit Origin
        return True
    if allowed_origins is not None:
        if "*" in allowed_origins:
            return True
        return origin in allowed_origins

    # Safe default when no explicit allowlist is set: allow same-origin or loopback only
    try:
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        origin_host = parsed.hostname.lower()
        if origin_host in _LOCALHOST_HOSTS:
            return True
        if host_header:
            req_host = host_header.split(":", 1)[0].strip().lower()
            if origin_host == req_host:
                return True
    except Exception:
        return False
    return False


def _format_sse_event(payload: dict[str, Any], event_id: str | None = None) -> bytes:
    data = _JSON_ENC.encode(payload).decode("utf-8")
    prefix = f"id: {event_id}\n" if event_id else ""
    return f"{prefix}event: message\ndata: {data}\n\n".encode()


# ---------------------------------------------------------------------------
# Persistent Single-Loop Async STDIO Transport
# ---------------------------------------------------------------------------


class STDIOTransport:
    """Async STDIO transport for local MCP clients (Claude Desktop, Cursor, VS Code).

    Runs a single persistent ``asyncio`` event loop so database pools and HTTP clients
    remain alive across requests, and strictly complies with JSON-RPC 2.0 notification
    semantics (messages without ``"id"`` receive NO response).
    """

    def __init__(self, server: MCPServer) -> None:
        self.server = server
        self._running = False

    def run(self) -> None:
        """Run the STDIO transport loop on a single persistent asyncio event loop."""
        self._running = True
        try:
            asyncio.run(self._run_async())
        except KeyboardInterrupt:
            self._running = False

    async def _run_async(self) -> None:
        loop = asyncio.get_running_loop()
        while self._running:
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                break
            line = line.strip()
            if not line:
                continue

            try:
                message = _JSON_DEC.decode(line)
            except Exception:
                self._write_stdout(
                    {
                        "jsonrpc": "2.0",
                        "error": {"code": ERR_PARSE, "message": "Parse error"},
                        "id": None,
                    }
                )
                continue

            response = await self.handle_message(message)
            if response is not None:
                self._write_stdout(response)

    @staticmethod
    def _write_stdout(payload: dict[str, Any]) -> None:
        sys.stdout.write(_JSON_ENC.encode(payload).decode("utf-8") + "\n")
        sys.stdout.flush()

    async def handle_message(self, message: Any) -> dict[str, Any] | None:
        """Process a decoded JSON-RPC message; returns ``None`` for notifications."""
        if not isinstance(message, dict):
            return {
                "jsonrpc": "2.0",
                "error": {"code": ERR_INVALID_REQUEST, "message": "Invalid Request"},
                "id": None,
            }

        is_notification = "id" not in message
        req_id = message.get("id")

        if message.get("jsonrpc") != "2.0":
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "error": {"code": ERR_INVALID_REQUEST, "message": "Invalid Request"},
                "id": req_id,
            }

        method = message.get("method")
        params = message.get("params") or {}
        meta = params.get("_meta") if isinstance(params, dict) else {}
        ctx = MCPContext(
            progress_token=meta.get("progressToken") if isinstance(meta, dict) else None,
            request_meta=meta if isinstance(meta, dict) else {},
            _emit_event=self._write_stdout,
        )

        try:
            result = await self.server.handle_request(method, params, ctx=ctx)  # type: ignore[arg-type]
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except MCPError as err:
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": req_id, "error": err.to_dict()}
        except Exception as exc:
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": ERR_INTERNAL, "message": str(exc)},
            }


# ---------------------------------------------------------------------------
# Streamable HTTP Handler (2025-03-26 -> 2026-07-28 Stateless Core)
# ---------------------------------------------------------------------------


async def _authenticate_request(request: Any, effective_auth: Any):
    token = request.headers.get("authorization")
    if hasattr(effective_auth, "get_auth_context_async"):
        return await effective_auth.get_auth_context_async(token)
    ctx = effective_auth.get_auth_context(token)
    if inspect.isawaitable(ctx):
        return await ctx
    return ctx


async def mcp_handler(
    request: Any,
    server: MCPServer,
    *,
    auth: Any = None,
    component_auth: Any = None,
    oauth_resource: Any = None,
    allowed_origins: list[str] | None = None,
    stateless: bool = True,
    sessions: dict[str, dict[str, Any]] | None = None,
    metadata_path: str | None = None,
):
    """Handle MCP Streamable HTTP & 2026-07-28 Stateless Core requests over Gobstopper RSGI."""
    from gobstopper.http.response import JSONResponse, Response, StreamResponse

    # 1. Mandatory Origin header validation (DNS rebinding defense)
    origin = request.headers.get("origin")
    host = request.headers.get("host")
    if not _is_origin_allowed(origin, host, allowed_origins):
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "error": {"code": -32003, "message": "Forbidden origin"},
                "id": None,
            },
            status=403,
        )

    # 2. Authentication & RFC 9728 WWW-Authenticate challenges
    auth_ctx = None
    effective_auth = auth or (
        getattr(component_auth, "auth", None) if component_auth else None
    )
    eff_oauth = oauth_resource or getattr(effective_auth, "resource_config", None)

    def _www_auth_headers(
        *, error: str | None = None, scope: str | None = None
    ) -> dict[str, str]:
        if eff_oauth is None:
            return {}
        meta_url = (
            f"{request.host_url}{metadata_path}"
            if metadata_path
            else f"{request.host_url}/.well-known/oauth-protected-resource"
        )
        return {
            "WWW-Authenticate": eff_oauth.www_authenticate_header(
                meta_url, error=error, scope=scope
            )
        }

    if effective_auth is not None:
        auth_ctx = await _authenticate_request(request, effective_auth)
        if not getattr(auth_ctx, "authenticated", False):
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "error": {"code": -32001, "message": "Unauthorized"},
                    "id": None,
                },
                status=401,
                headers=_www_auth_headers(error="invalid_token"),
            )
        missing_scopes = (
            auth_ctx.claims.get("_missing_scopes")
            if isinstance(getattr(auth_ctx, "claims", None), dict)
            else None
        )
        if missing_scopes:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32003,
                        "message": "Insufficient scope",
                    },
                    "id": None,
                },
                status=403,
                headers=_www_auth_headers(
                    error="insufficient_scope", scope=" ".join(missing_scopes)
                ),
            )

    # 3. Validate MCP-Protocol-Version header if provided
    hdr_version = request.headers.get("mcp-protocol-version")
    if hdr_version and hdr_version not in SUPPORTED_PROTOCOL_VERSIONS:
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "error": {
                    "code": ERR_INVALID_REQUEST,
                    "message": f"Unsupported MCP-Protocol-Version: {hdr_version}",
                },
                "id": None,
            },
            status=400,
        )

    session_id = request.headers.get("mcp-session-id")

    # 4. DELETE: session teardown (Streamable HTTP)
    if request.method == "DELETE":
        if sessions is not None and session_id:
            sessions.pop(session_id, None)
        return Response("", status=204)

    # 5. GET: Streamable HTTP SSE stream (when Accept: text/event-stream)
    if request.method == "GET":
        accept = request.headers.get("accept", "")
        if "text/event-stream" in accept:
            async def _sse_keepalive():
                yield b": mcp stream open\n\n"

            return StreamResponse(
                _sse_keepalive(),
                status=200,
                content_type="text/event-stream; charset=utf-8",
                headers={
                    "cache-control": "no-cache",
                    "mcp-protocol-version": hdr_version or LATEST_PROTOCOL_VERSION,
                },
            )
        # Backward-compatible manifest ONLY when explicitly requested as JSON without SSE
        return Response(
            "Use POST for MCP JSON-RPC requests or GET with Accept: text/event-stream",
            status=405,
            headers={"Allow": "POST, GET, DELETE"},
        )

    # 6. POST: JSON-RPC request or notification
    if request.method != "POST":
        return Response("Method not allowed", status=405, headers={"Allow": "POST, GET, DELETE"})

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "error": {"code": ERR_PARSE, "message": "Parse error"},
                "id": None,
            },
            status=400,
        )

    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "error": {"code": ERR_INVALID_REQUEST, "message": "Invalid Request"},
                "id": body.get("id") if isinstance(body, dict) else None,
            },
            status=400,
        )

    method = body.get("method") or request.headers.get("mcp-method")
    params = body.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "error": {"code": ERR_INVALID_PARAMS, "message": "Invalid params"},
                "id": body.get("id"),
            },
            status=400,
        )

    is_notification = "id" not in body
    req_id = body.get("id")

    # Determine effective protocol version (header -> 2026-07-28 _meta -> initialize param -> latest)
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    proto_version = (
        hdr_version
        or meta.get("io.modelcontextprotocol/protocolVersion")
        or (params.get("protocolVersion") if method == "initialize" else None)
        or LATEST_PROTOCOL_VERSION
    )
    negotiated_version = server.negotiate_protocol_version(proto_version)

    # Notifications MUST return 202 Accepted with no body (MCP Streamable HTTP spec)
    if is_notification:
        if method:
            with contextlib.suppress(Exception):
                await server.handle_request(method, params)
        return Response(
            "",
            status=202,
            headers={"mcp-protocol-version": negotiated_version},
        )

    # 7. Component-level RBAC (tools, resources & templates, prompts)
    if component_auth is not None and auth_ctx is not None:
        forbidden = False
        if method == "tools/call":
            forbidden = not component_auth.check_tool_access(
                params.get("name", ""), auth_ctx
            )
        elif method == "resources/read":
            forbidden = not component_auth.check_resource_access(
                params.get("uri", ""), auth_ctx
            )
        elif method == "prompts/get":
            forbidden = not component_auth.check_prompt_access(
                params.get("name", ""), auth_ctx
            )
        if forbidden:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32003, "message": "Forbidden"},
                },
                status=403,
                headers=_www_auth_headers(error="insufficient_scope"),
            )

    # 8. Execute request (collect any progress/log notifications for Streamable HTTP SSE)
    emitted_events: list[dict[str, Any]] = []

    def _collect_event(evt: dict[str, Any]) -> None:
        emitted_events.append(evt)

    ctx = MCPContext(
        auth=auth_ctx,
        protocol_version=negotiated_version,
        progress_token=meta.get("progressToken"),
        session_id=session_id,
        request_meta=meta,
        _emit_event=_collect_event,
    )

    resp_headers: dict[str, str] = {"mcp-protocol-version": negotiated_version}
    if not stateless and method == "initialize" and sessions is not None:
        new_sid = secrets.token_urlsafe(24)
        sessions[new_sid] = {"protocol_version": negotiated_version}
        resp_headers["mcp-session-id"] = new_sid

    try:
        result = await server.handle_request(
            method, params, ctx=ctx, component_auth=component_auth
        )
        rpc_response: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": result,
        }
    except MCPError as err:
        rpc_response = {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": err.to_dict(),
        }
    except Exception as exc:
        rpc_response = {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": ERR_INTERNAL, "message": str(exc)},
        }

    # Streamable HTTP: return SSE stream if client accepts it and server emitted progress/logs
    accept = request.headers.get("accept", "")
    wants_sse = "text/event-stream" in accept and (
        bool(emitted_events) or "application/json" not in accept
    )
    if wants_sse:
        async def _sse_response():
            seq = 1
            for evt in emitted_events:
                yield _format_sse_event(evt, event_id=str(seq))
                seq += 1
            yield _format_sse_event(rpc_response, event_id=str(seq))

        resp_headers["cache-control"] = "no-cache"
        return StreamResponse(
            _sse_response(),
            status=200,
            content_type="text/event-stream; charset=utf-8",
            headers=resp_headers,
        )

    return JSONResponse(rpc_response, status=200, headers=resp_headers)


def mount_mcp(
    app: Any,
    path: str,
    server: MCPServer,
    *,
    enable_docs: bool = False,
    auth: Any = None,
    component_auth: Any = None,
    oauth_resource: Any = None,
    allowed_origins: list[str] | None = None,
    stateless: bool = True,
) -> None:
    """Mount MCP Streamable HTTP endpoint (and optional RFC 9728 metadata + docs UI)."""
    from gobstopper.http.response import JSONResponse
    from gobstopper.http.routing import RouteHandler

    sessions: dict[str, dict[str, Any]] | None = None if stateless else {}
    eff_oauth = oauth_resource or getattr(auth, "resource_config", None)
    clean_path = path.rstrip("/") or "/mcp"

    metadata_path: str | None = None
    if eff_oauth is not None:
        metadata_path = f"/.well-known/oauth-protected-resource{clean_path}"

        async def _prm_handler(_request: Any):
            return JSONResponse(eff_oauth.to_metadata_dict())

        for well_known_path in (
            "/.well-known/oauth-protected-resource",
            metadata_path,
        ):
            wk_route = RouteHandler(well_known_path, _prm_handler, ["GET"])
            if getattr(app, "rust_router_available", False):
                app.http_router.insert(
                    well_known_path, "GET", wk_route, f"mcp_prm_{well_known_path}"
                )
            else:
                app.routes.append(wk_route)
            app._all_routes.append(wk_route)

    async def handler(request: Any):
        return await mcp_handler(
            request,
            server,
            auth=auth,
            component_auth=component_auth,
            oauth_resource=eff_oauth,
            allowed_origins=allowed_origins,
            stateless=stateless,
            sessions=sessions,
            metadata_path=metadata_path,
        )

    methods = ["GET", "POST", "DELETE"]
    route_handler = RouteHandler(clean_path, handler, methods)

    if getattr(app, "rust_router_available", False):
        for m in methods:
            app.http_router.insert(clean_path, m, route_handler, "mcp_handler")
    else:
        app.routes.append(route_handler)

    app._all_routes.append(route_handler)

    if enable_docs:
        from .docs import attach_mcp_docs

        attach_mcp_docs(
            app,
            clean_path,
            server,
            auth=auth,
            component_auth=component_auth,
        )


__all__ = ["STDIOTransport", "mcp_handler", "mount_mcp"]
