"""Non-blocking Async MCP Client supporting Streamable HTTP (2025-03-26 -> 2026-07-28).

Features:
- Offloads HTTP I/O off the asyncio event loop (never blocks Granian workers!)
- Respects exact endpoint URL (no blind ``/mcp`` path doubling)
- Sends ``MCP-Protocol-Version``, ``Mcp-Method``, ``Mcp-Session-Id``, and ``Authorization``
- Parses both ``application/json`` and Streamable HTTP ``text/event-stream`` (SSE) responses
- Exposes ``ToolResult.structured_content`` alongside ``.content``, ``.text``, and ``.json()``
"""

from __future__ import annotations

import asyncio
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

import msgspec

from .server import LATEST_PROTOCOL_VERSION

_JSON_ENC = msgspec.json.Encoder()
_JSON_DEC = msgspec.json.Decoder()


@dataclass
class ToolResult:
    """Result from calling an MCP tool (supports structuredContent + text/rich content)."""

    content: list[dict[str, Any]]
    is_error: bool = False
    structured_content: dict[str, Any] | None = None
    notifications: list[dict[str, Any]] = field(default_factory=list)

    @property
    def text(self) -> str:
        for item in self.content:
            if item.get("type") == "text":
                return item.get("text", "")
        return ""

    def json(self) -> Any:
        if self.structured_content is not None:
            return self.structured_content
        text = self.text
        if text:
            try:
                return _JSON_DEC.decode(text)
            except Exception:
                return text
        return None


@dataclass
class ResourceContent:
    """A resource content item (text or base64 binary blob)."""

    uri: str
    mime_type: str
    text: str = ""
    blob: str | None = None


@dataclass
class PromptMessage:
    """A prompt message."""

    role: str
    content: dict[str, Any]


def _parse_sse_messages(raw: bytes) -> list[dict[str, Any]]:
    """Parse JSON-RPC payloads from a Streamable HTTP ``text/event-stream`` body."""
    messages: list[dict[str, Any]] = []
    data_lines: list[str] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif line == "" and data_lines:
            joined = "\n".join(data_lines)
            data_lines.clear()
            try:
                obj = _JSON_DEC.decode(joined)
                if isinstance(obj, dict):
                    messages.append(obj)
            except Exception:
                pass
    if data_lines:
        try:
            obj = _JSON_DEC.decode("\n".join(data_lines))
            if isinstance(obj, dict):
                messages.append(obj)
        except Exception:
            pass
    return messages


class MCPClient:
    """Non-blocking async client for external MCP Streamable HTTP servers."""

    def __init__(
        self,
        url: str = "http://localhost:8000/mcp",
        *,
        timeout: float = 30.0,
        bearer_token: str | None = None,
        protocol_version: str = LATEST_PROTOCOL_VERSION,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.bearer_token = bearer_token
        self.protocol_version = protocol_version
        self.extra_headers = dict(headers or {})
        self._session_id: str | None = None
        self._req_id: int = 0

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _endpoint_url(self) -> str:
        return self.url

    def _build_headers(self, method: str) -> dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol_version,
            "Mcp-Method": method,
        }
        hdrs.update(self.extra_headers)
        if self.bearer_token:
            hdrs["Authorization"] = f"Bearer {self.bearer_token}"
        if self._session_id:
            hdrs["Mcp-Session-Id"] = self._session_id
        return hdrs

    def _sync_request(
        self,
        http_method: str,
        payload: bytes | None,
        headers: dict[str, str],
    ) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(
            self._endpoint_url(),
            data=payload,
            headers=headers,
            method=http_method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp_headers, resp.read()
        except urllib.error.HTTPError as e:
            body = e.read() if e.fp else b""
            raise ValueError(
                f"HTTP error {e.code}: {body.decode('utf-8', errors='replace')}"
            ) from e

    async def _post(
        self, method: str, params: dict[str, Any]
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        req_id = self._next_id()
        payload = _JSON_ENC.encode(
            {"jsonrpc": "2.0", "method": method, "params": params, "id": req_id}
        )
        headers = self._build_headers(method)
        _status, resp_headers, raw = await asyncio.to_thread(
            self._sync_request, "POST", payload, headers
        )

        if "mcp-session-id" in resp_headers:
            self._session_id = resp_headers["mcp-session-id"]
        if "mcp-protocol-version" in resp_headers:
            self.protocol_version = resp_headers["mcp-protocol-version"]

        ctype = resp_headers.get("content-type", "")
        notifications: list[dict[str, Any]] = []
        if "text/event-stream" in ctype:
            events = _parse_sse_messages(raw)
            final_msg: dict[str, Any] | None = None
            for evt in events:
                if "id" in evt:
                    final_msg = evt
                else:
                    notifications.append(evt)
            if final_msg is None:
                return {}, notifications
            result_obj = final_msg
        else:
            result_obj = _JSON_DEC.decode(raw) if raw else {}

        if "error" in result_obj:
            raise ValueError(f"MCP error: {result_obj['error']}")
        return result_obj.get("result", {}), notifications

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Send a JSON-RPC 2.0 notification (no ``id``; expects ``202 Accepted``)."""
        payload = _JSON_ENC.encode(
            {"jsonrpc": "2.0", "method": method, "params": params or {}}
        )
        headers = self._build_headers(method)
        await asyncio.to_thread(self._sync_request, "POST", payload, headers)

    async def initialize(self) -> dict[str, Any]:
        """Perform MCP ``initialize`` handshake and send ``notifications/initialized``."""
        result, _ = await self._post(
            "initialize",
            {
                "protocolVersion": self.protocol_version,
                "capabilities": {},
                "clientInfo": {
                    "name": "gobstopper-mcp-client",
                    "version": "0.6.0",
                },
            },
        )
        if result.get("protocolVersion"):
            self.protocol_version = result["protocolVersion"]
        if result.get("sessionId"):
            self._session_id = result["sessionId"]
        await self.notify("notifications/initialized", {})
        return result

    async def ping(self) -> dict[str, Any]:
        result, _ = await self._post("ping", {})
        return result

    async def list_tools(self, cursor: str | None = None) -> list[dict[str, Any]]:
        params = {"cursor": cursor} if cursor else {}
        result, _ = await self._post("tools/list", params)
        return result.get("tools", [])

    async def list_resources(self, cursor: str | None = None) -> list[dict[str, Any]]:
        params = {"cursor": cursor} if cursor else {}
        result, _ = await self._post("resources/list", params)
        return result.get("resources", [])

    async def list_resource_templates(
        self, cursor: str | None = None
    ) -> list[dict[str, Any]]:
        params = {"cursor": cursor} if cursor else {}
        result, _ = await self._post("resources/templates/list", params)
        return result.get("resourceTemplates", [])

    async def list_prompts(self, cursor: str | None = None) -> list[dict[str, Any]]:
        params = {"cursor": cursor} if cursor else {}
        result, _ = await self._post("prompts/list", params)
        return result.get("prompts", [])

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        progress_token: str | int | None = None,
    ) -> ToolResult:
        params: dict[str, Any] = {"name": name, "arguments": arguments or {}}
        if progress_token is not None:
            params["_meta"] = {"progressToken": progress_token}
        result, notifications = await self._post("tools/call", params)
        return ToolResult(
            content=result.get("content", []),
            is_error=bool(result.get("isError", False)),
            structured_content=result.get("structuredContent"),
            notifications=notifications,
        )

    async def read_resource(self, uri: str) -> ResourceContent:
        result, _ = await self._post("resources/read", {"uri": uri})
        contents = result.get("contents", [])
        if not contents:
            raise ValueError(f"No content returned for resource: {uri}")
        content = contents[0]
        return ResourceContent(
            uri=content.get("uri", uri),
            mime_type=content.get("mimeType", "text/plain"),
            text=content.get("text", ""),
            blob=content.get("blob"),
        )

    async def get_prompt(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> str:
        result, _ = await self._post(
            "prompts/get", {"name": name, "arguments": arguments or {}}
        )
        messages = result.get("messages", [])
        if not messages:
            return ""
        content = messages[0].get("content", {})
        if isinstance(content, dict) and content.get("type") == "text":
            return content.get("text", "")
        return str(content)

    async def complete(
        self, ref: dict[str, Any], argument: dict[str, str]
    ) -> dict[str, Any]:
        result, _ = await self._post(
            "completion/complete", {"ref": ref, "argument": argument}
        )
        return result.get("completion", {})

    async def close(self) -> None:
        """Close an active Streamable HTTP session via ``DELETE``."""
        if not self._session_id:
            return
        headers = self._build_headers("session/close")
        headers.pop("Content-Type", None)
        try:
            await asyncio.to_thread(self._sync_request, "DELETE", None, headers)
        finally:
            self._session_id = None


class MCPToolProxy:
    """Callable proxy wrapping a remote MCP tool."""

    def __init__(self, client: MCPClient, tool_name: str) -> None:
        self.client = client
        self.tool_name = tool_name

    async def __call__(self, **kwargs: Any) -> ToolResult:
        return await self.client.call_tool(self.tool_name, kwargs)


class MCPResourceProxy:
    """Proxy wrapping a remote MCP resource."""

    def __init__(self, client: MCPClient, uri: str) -> None:
        self.client = client
        self.uri = uri

    async def read(self) -> Any:
        content = await self.client.read_resource(self.uri)
        if content.text:
            try:
                return _JSON_DEC.decode(content.text)
            except Exception:
                return content.text
        return content.blob


__all__ = [
    "ToolResult",
    "ResourceContent",
    "PromptMessage",
    "MCPClient",
    "MCPToolProxy",
    "MCPResourceProxy",
]
