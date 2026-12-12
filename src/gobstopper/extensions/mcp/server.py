"""Modern MCP Server implementation for Gobstopper.

Supports MCP protocol revisions ``2024-11-05`` through ``2026-07-28`` (including
``2025-03-26`` Streamable HTTP, ``2025-06-18`` Structured Tool Outputs & Elicitation,
``2025-11-25`` URL-mode Elicitation & Icons, and ``2026-07-28`` Stateless Core):

- Unified JSON Schema 2020-12 ``inputSchema`` & ``outputSchema`` via
  :mod:`gobstopper.core.schemas`
- Dual ``structuredContent`` + text ``content`` tool responses
- Tool ``title``, ``icons``, and ``annotations`` (``readOnlyHint``, ``destructiveHint``,
  ``idempotentHint``, ``openWorldHint``)
- Rich content types (``TextContent``, ``ImageContent``, ``AudioContent``,
  ``ResourceLink``, ``EmbeddedResource``) and binary resource ``blob``s
- Request-scoped :class:`MCPContext` injection (``auth``, ``report_progress``, ``log``,
  ``elicit``, ``elicit_url``, ``sample``)
- Wired :class:`MiddlewareChain`, :class:`Provider`, and :class:`Transform` pipelines
- Full method coverage: ``initialize``, ``ping``, ``tools/*``, ``resources/*``,
  ``resources/templates/list``, ``prompts/*``, ``logging/setLevel``,
  ``completion/complete``, and optional MCP Tasks extension backed by ``TaskQueue``
- OpenAPI-to-MCP route projection via :meth:`MCP.expose_routes`
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import inspect
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, get_type_hints

import msgspec

from ...core.schemas import (
    build_function_input_schema,
    build_function_output_schema,
    extract_param_descriptor,
    parse_docstring_sections,
    unwrap_annotated,
)
from .middleware import MiddlewareChain, MiddlewareContext, MiddlewareHandler
from .providers import Provider
from .transforms import Transform

_MCP_JSON_ENC = msgspec.json.Encoder()

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
LATEST_PROTOCOL_VERSION: str = SUPPORTED_PROTOCOL_VERSIONS[0]

# Standard JSON-RPC 2.0 error codes
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603


class MCPError(Exception):
    """Structured JSON-RPC 2.0 / MCP protocol error."""

    def __init__(
        self, code: int, message: str, data: Any = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


class TransportType(str, Enum):
    """Supported MCP transport types."""

    STDIO = "stdio"
    HTTP = "http"
    STREAMABLE_HTTP = "streamable-http"
    SSE = "sse"


# ---------------------------------------------------------------------------
# Rich MCP Content, Annotation & Icon Primitives (2025-03-26 -> 2026-07-28)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Icon:
    """Visual icon metadata for MCP servers, tools, resources, and prompts."""

    src: str
    mime_type: str | None = None
    sizes: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"src": self.src}
        if self.mime_type:
            out["mimeType"] = self.mime_type
        if self.sizes:
            out["sizes"] = list(self.sizes)
        return out


@dataclass(slots=True)
class ToolAnnotations:
    """Behavioral hints for MCP tools (2025-03-26+)."""

    title: str | None = None
    read_only_hint: bool | None = None
    destructive_hint: bool | None = None
    idempotent_hint: bool | None = None
    open_world_hint: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.title is not None:
            out["title"] = self.title
        if self.read_only_hint is not None:
            out["readOnlyHint"] = self.read_only_hint
        if self.destructive_hint is not None:
            out["destructiveHint"] = self.destructive_hint
        if self.idempotent_hint is not None:
            out["idempotentHint"] = self.idempotent_hint
        if self.open_world_hint is not None:
            out["openWorldHint"] = self.open_world_hint
        return out


@dataclass(slots=True)
class TextContent:
    text: str
    annotations: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": "text", "text": self.text}
        if self.annotations:
            out["annotations"] = self.annotations
        return out


@dataclass(slots=True)
class ImageContent:
    data: str  # base64
    mime_type: str
    annotations: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": "image",
            "data": self.data,
            "mimeType": self.mime_type,
        }
        if self.annotations:
            out["annotations"] = self.annotations
        return out


@dataclass(slots=True)
class AudioContent:
    data: str  # base64
    mime_type: str
    annotations: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": "audio",
            "data": self.data,
            "mimeType": self.mime_type,
        }
        if self.annotations:
            out["annotations"] = self.annotations
        return out


@dataclass(slots=True)
class ResourceLink:
    """Lightweight link to an MCP resource (MCP 2025-06-18+)."""

    uri: str
    name: str
    description: str | None = None
    mime_type: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": "resource_link", "uri": self.uri, "name": self.name}
        if self.description:
            out["description"] = self.description
        if self.mime_type:
            out["mimeType"] = self.mime_type
        return out


@dataclass(slots=True)
class EmbeddedResource:
    """Embedded resource content inside a tool or prompt response."""

    uri: str
    mime_type: str = "application/json"
    text: str | None = None
    blob: str | None = None

    def to_dict(self) -> dict[str, Any]:
        res: dict[str, Any] = {"uri": self.uri, "mimeType": self.mime_type}
        if self.text is not None:
            res["text"] = self.text
        if self.blob is not None:
            res["blob"] = self.blob
        return {"type": "resource", "resource": res}


ContentItem = (
    TextContent | ImageContent | AudioContent | ResourceLink | EmbeddedResource
)
_CONTENT_TYPES = (
    TextContent,
    ImageContent,
    AudioContent,
    ResourceLink,
    EmbeddedResource,
)


@dataclass
class MCPContext:
    """Request-scoped context injected into MCP tools declaring a ``ctx: MCPContext`` parameter."""

    auth: Any = None
    protocol_version: str = LATEST_PROTOCOL_VERSION
    progress_token: str | int | None = None
    session_id: str | None = None
    request_meta: dict[str, Any] = field(default_factory=dict)
    _emit_event: Callable[[dict[str, Any]], Any] | None = None
    _client_request: Callable[[str, dict[str, Any]], Any] | None = None

    async def report_progress(
        self,
        progress: float,
        total: float | None = None,
        message: str | None = None,
    ) -> None:
        """Emit an MCP ``notifications/progress`` event (streamed over SSE when supported)."""
        if self._emit_event is None or self.progress_token is None:
            return
        params: dict[str, Any] = {
            "progressToken": self.progress_token,
            "progress": progress,
        }
        if total is not None:
            params["total"] = total
        if message is not None:
            params["message"] = message
        res = self._emit_event(
            {"jsonrpc": "2.0", "method": "notifications/progress", "params": params}
        )
        if inspect.isawaitable(res):
            await res

    async def log(
        self, level: str, data: Any, logger_name: str | None = None
    ) -> None:
        """Emit an MCP ``notifications/message`` log event."""
        if self._emit_event is None:
            return
        params: dict[str, Any] = {"level": level, "data": data}
        if logger_name:
            params["logger"] = logger_name
        res = self._emit_event(
            {"jsonrpc": "2.0", "method": "notifications/message", "params": params}
        )
        if inspect.isawaitable(res):
            await res

    async def elicit(
        self, message: str, requested_schema: dict[str, Any]
    ) -> dict[str, Any]:
        """Request structured user input via MCP form-mode elicitation (2025-06-18+)."""
        if self._client_request is None:
            raise MCPError(
                ERR_INTERNAL,
                "Elicitation requires an active bidirectional transport or MRTR handler",
            )
        return await self._client_request(
            "elicitation/create",
            {
                "mode": "form",
                "message": message,
                "requestedSchema": requested_schema,
            },
        )

    async def elicit_url(
        self, message: str, url: str, elicitation_id: str | None = None
    ) -> dict[str, Any]:
        """Request out-of-band user action via MCP URL-mode elicitation (2025-11-25+)."""
        if self._client_request is None:
            raise MCPError(
                ERR_INTERNAL,
                "URL elicitation requires an active bidirectional transport or MRTR handler",
            )
        return await self._client_request(
            "elicitation/create",
            {
                "mode": "url",
                "message": message,
                "url": url,
                "elicitationId": elicitation_id or str(uuid.uuid4()),
            },
        )

    async def sample(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 1024,
        system_prompt: str | None = None,
        model_preferences: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Request LLM completion via MCP ``sampling/createMessage``."""
        if self._client_request is None:
            raise MCPError(
                ERR_INTERNAL,
                "Sampling requires an active bidirectional transport or MRTR handler",
            )
        params: dict[str, Any] = {"messages": messages, "maxTokens": max_tokens}
        if system_prompt is not None:
            params["systemPrompt"] = system_prompt
        if model_preferences is not None:
            params["modelPreferences"] = model_preferences
        return await self._client_request("sampling/createMessage", params)


def _to_plain_json_value(obj: Any) -> Any:
    """Convert msgspec.Struct / dataclass / primitives into plain JSON-compatible Python data."""
    if isinstance(obj, msgspec.Struct):
        return msgspec.to_builtins(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    return obj


def _encode_json_text(obj: Any) -> str:
    return _MCP_JSON_ENC.encode(_to_plain_json_value(obj)).decode("utf-8")


# ---------------------------------------------------------------------------
# Tool / Resource / Prompt Models
# ---------------------------------------------------------------------------


@dataclass
class Tool:
    """Represents a registered MCP tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[..., Any]
    title: str | None = None
    output_schema: dict[str, Any] | None = None
    annotations: ToolAnnotations | None = None
    icons: list[Icon] = field(default_factory=list)
    tags: set[str] = field(default_factory=set)
    enabled: bool = True
    _ctx_param: str | None = None
    _param_types: dict[str, Any] = field(default_factory=dict)

    def to_mcp_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        if self.title:
            out["title"] = self.title
        if self.output_schema is not None:
            out["outputSchema"] = self.output_schema
        if self.annotations is not None:
            ann = self.annotations.to_dict()
            if ann:
                out["annotations"] = ann
        if self.icons:
            out["icons"] = [i.to_dict() for i in self.icons]
        return out

    async def run(
        self, arguments: dict[str, Any], ctx: MCPContext | None = None
    ) -> Any:
        """Execute the tool with argument coercion and non-blocking sync offload."""
        if not isinstance(arguments, dict):
            raise MCPError(ERR_INVALID_PARAMS, "Tool arguments must be an object")

        call_kwargs: dict[str, Any] = {}
        for k, v in arguments.items():
            target_t = self._param_types.get(k)
            if target_t is not None and isinstance(v, dict | list):
                base_t, _ = unwrap_annotated(target_t)
                try:
                    if isinstance(base_t, type) and issubclass(base_t, msgspec.Struct) or isinstance(base_t, type) and dataclasses.is_dataclass(base_t):
                        v = msgspec.convert(v, type=base_t)
                except Exception as exc:
                    raise MCPError(
                        ERR_INVALID_PARAMS, f"Invalid argument '{k}': {exc}"
                    ) from exc
            call_kwargs[k] = v

        if self._ctx_param and ctx is not None:
            call_kwargs[self._ctx_param] = ctx

        try:
            if inspect.iscoroutinefunction(self.handler):
                return await self.handler(**call_kwargs)
            result = await asyncio.to_thread(self.handler, **call_kwargs)
            if inspect.isawaitable(result):
                return await result
            return result
        except TypeError as exc:
            raise MCPError(ERR_INVALID_PARAMS, str(exc)) from exc


@dataclass
class Resource:
    """Represents a registered MCP resource or resource template."""

    uri: str
    name: str
    description: str
    mime_type: str
    handler: Callable[..., Any]
    title: str | None = None
    icons: list[Icon] = field(default_factory=list)
    tags: set[str] = field(default_factory=set)
    enabled: bool = True
    is_template: bool = False
    _compiled_regex: re.Pattern[str] | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.is_template:
            parts: list[str] = []
            last_idx = 0
            for match in re.finditer(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", self.uri):
                parts.append(re.escape(self.uri[last_idx : match.start()]))
                param_name = match.group(1)
                parts.append(f"(?P<{param_name}>[^/]+)")
                last_idx = match.end()
            parts.append(re.escape(self.uri[last_idx:]))
            self._compiled_regex = re.compile("^" + "".join(parts) + "$")

    def to_mcp_dict(self) -> dict[str, Any]:
        key = "uriTemplate" if self.is_template else "uri"
        out: dict[str, Any] = {
            key: self.uri,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
        }
        if self.title:
            out["title"] = self.title
        if self.icons:
            out["icons"] = [i.to_dict() for i in self.icons]
        return out

    async def read(self, uri_params: dict[str, str] | None = None) -> Any:
        args = uri_params or {}
        if inspect.iscoroutinefunction(self.handler):
            return await self.handler(**args)
        result = await asyncio.to_thread(self.handler, **args)
        if inspect.isawaitable(result):
            return await result
        return result

    def matches(self, uri: str) -> dict[str, str] | None:
        if not self.is_template:
            return {} if uri == self.uri else None
        assert self._compiled_regex is not None
        match = self._compiled_regex.match(uri)
        return match.groupdict() if match else None


@dataclass
class Prompt:
    """Represents a registered MCP prompt."""

    name: str
    description: str
    arguments: list[dict[str, Any]]
    handler: Callable[..., Any]
    title: str | None = None
    icons: list[Icon] = field(default_factory=list)
    tags: set[str] = field(default_factory=set)
    enabled: bool = True

    def to_mcp_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "arguments": self.arguments,
        }
        if self.title:
            out["title"] = self.title
        if self.icons:
            out["icons"] = [i.to_dict() for i in self.icons]
        return out

    async def render(self, arguments: dict[str, Any]) -> Any:
        if inspect.iscoroutinefunction(self.handler):
            return await self.handler(**arguments)
        result = await asyncio.to_thread(self.handler, **arguments)
        if inspect.isawaitable(result):
            return await result
        return result


# ---------------------------------------------------------------------------
# MCPServer Core
# ---------------------------------------------------------------------------


class MCPServer:
    """MCP Server managing tools, resources, prompts, completions, tasks, middleware & transforms."""

    def __init__(
        self,
        name: str = "gobstopper-mcp",
        version: str = "1.0.0",
        instructions: str | None = None,
        *,
        title: str | None = None,
        icons: list[Icon] | None = None,
        page_size: int = 100,
    ) -> None:
        self.name = name
        self.version = version
        self.title = title
        self.icons: list[Icon] = list(icons or ())
        self.instructions = instructions
        self.page_size = max(1, page_size)

        self._tools: dict[str, Tool] = {}
        self._resources: dict[str, Resource] = {}
        self._resource_templates: list[Resource] = []
        self._prompts: dict[str, Prompt] = {}
        self._completion_handlers: dict[tuple[str, str], Callable[..., Any]] = {}

        self._middleware_chain = MiddlewareChain()
        self._providers: list[Provider] = []
        self._transforms: list[Transform] = []
        self._tags_enabled: set[str] | None = None
        self._tags_disabled: set[str] = set()
        self._log_level: str = "info"

        # Optional MCP Tasks extension (2025-11-25 / 2026-07-28 extension)
        self._tasks_enabled: bool = False
        self._task_queue: Any = None
        self._mcp_tasks: dict[str, dict[str, Any]] = {}
        self._mcp_task_futures: dict[str, asyncio.Task[Any]] = {}

    def add_middleware(self, middleware: MiddlewareHandler) -> MCPServer:
        """Attach an MCP middleware (executed around every protocol request)."""
        self._middleware_chain.add(middleware)
        return self

    def add_provider(self, provider: Provider) -> MCPServer:
        """Attach a dynamic MCP component provider."""
        self._providers.append(provider)
        return self

    def add_transform(self, transform: Transform) -> MCPServer:
        """Attach a presentation transform applied to component listings."""
        self._transforms.append(transform)
        return self

    def enable_tasks(self, task_queue: Any = None) -> MCPServer:
        """Enable the MCP Tasks extension (optionally linked to Gobstopper's ``TaskQueue``)."""
        self._tasks_enabled = True
        self._task_queue = task_queue
        return self

    # ------------------------------------------------------------------
    # Registration Decorators
    # ------------------------------------------------------------------

    def tool(
        self,
        name: str | None = None,
        description: str | None = None,
        tags: set[str] | None = None,
        enabled: bool = True,
        *,
        title: str | None = None,
        annotations: ToolAnnotations | None = None,
        read_only: bool | None = None,
        destructive: bool | None = None,
        idempotent: bool | None = None,
        open_world: bool | None = None,
        icons: list[Icon] | None = None,
        output_schema: dict[str, Any] | None = None,
    ):
        """Decorator to register an MCP tool with JSON Schema 2020-12 input/output schemas."""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or func.__name__
            summary, full_desc, _ = parse_docstring_sections(func.__doc__)
            tool_desc = description if description is not None else (full_desc or summary)

            input_schema = build_function_input_schema(func)
            resolved_output = (
                output_schema
                if output_schema is not None
                else build_function_output_schema(func)
            )

            eff_annotations = annotations
            if eff_annotations is None and any(
                x is not None for x in (read_only, destructive, idempotent, open_world)
            ):
                eff_annotations = ToolAnnotations(
                    title=title,
                    read_only_hint=read_only,
                    destructive_hint=destructive,
                    idempotent_hint=idempotent,
                    open_world_hint=open_world,
                )

            # Detect optional MCPContext injection & parameter types for coercion
            sig = inspect.signature(func)
            try:
                hints = get_type_hints(func, include_extras=True)
            except Exception:
                hints = getattr(func, "__annotations__", {}) or {}
            ctx_param: str | None = None
            param_types: dict[str, Any] = {}
            for pname in sig.parameters:
                if pname in ("self", "cls"):
                    continue
                ann = hints.get(pname)
                base_ann, _ = unwrap_annotated(ann)
                if base_ann is MCPContext or getattr(base_ann, "__name__", None) == "MCPContext":
                    ctx_param = pname
                elif ann is not None:
                    param_types[pname] = ann

            t = Tool(
                name=tool_name,
                description=tool_desc,
                input_schema=input_schema,
                handler=func,
                title=title,
                output_schema=resolved_output,
                annotations=eff_annotations,
                icons=list(icons or ()),
                tags=set(tags or ()),
                enabled=enabled,
                _ctx_param=ctx_param,
                _param_types=param_types,
            )
            self._tools[tool_name] = t
            return func

        return decorator

    def resource(
        self,
        uri: str,
        name: str | None = None,
        description: str | None = None,
        mime_type: str = "application/json",
        tags: set[str] | None = None,
        enabled: bool = True,
        *,
        title: str | None = None,
        icons: list[Icon] | None = None,
    ):
        """Decorator to register a static MCP resource."""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            r = Resource(
                uri=uri,
                name=name or func.__name__,
                description=description if description is not None else (func.__doc__ or "").strip(),
                mime_type=mime_type,
                handler=func,
                title=title,
                icons=list(icons or ()),
                tags=set(tags or ()),
                enabled=enabled,
                is_template=False,
            )
            self._resources[uri] = r
            return func

        return decorator

    def resource_template(
        self,
        uri_template: str,
        name: str | None = None,
        description: str | None = None,
        mime_type: str = "application/json",
        tags: set[str] | None = None,
        enabled: bool = True,
        *,
        title: str | None = None,
        icons: list[Icon] | None = None,
    ):
        """Decorator to register a parameterized MCP resource template."""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            r = Resource(
                uri=uri_template,
                name=name or func.__name__,
                description=description if description is not None else (func.__doc__ or "").strip(),
                mime_type=mime_type,
                handler=func,
                title=title,
                icons=list(icons or ()),
                tags=set(tags or ()),
                enabled=enabled,
                is_template=True,
            )
            self._resource_templates.append(r)
            return func

        return decorator

    def prompt(
        self,
        name: str | None = None,
        description: str | None = None,
        tags: set[str] | None = None,
        enabled: bool = True,
        *,
        title: str | None = None,
        icons: list[Icon] | None = None,
    ):
        """Decorator to register an MCP prompt."""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            prompt_name = name or func.__name__
            summary, full_desc, param_docs = parse_docstring_sections(func.__doc__)
            arguments = self._build_prompt_arguments(func, param_docs)
            p = Prompt(
                name=prompt_name,
                description=description if description is not None else (full_desc or summary),
                arguments=arguments,
                handler=func,
                title=title,
                icons=list(icons or ()),
                tags=set(tags or ()),
                enabled=enabled,
            )
            self._prompts[prompt_name] = p
            return func

        return decorator

    def completion(self, ref_type: str, ref_name: str):
        """Decorator to register a ``completion/complete`` autocomplete handler.

        Args:
            ref_type: ``"ref/prompt"`` or ``"ref/resource"``
            ref_name: Prompt name or resource template URI
        """

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self._completion_handlers[(ref_type, ref_name)] = func
            return func

        return decorator

    @staticmethod
    def _build_prompt_arguments(
        func: Callable[..., Any], param_docs: dict[str, str]
    ) -> list[dict[str, Any]]:
        sig = inspect.signature(func)
        arguments: list[dict[str, Any]] = []
        for param_name, param in sig.parameters.items():
            if param_name in ("return", "self", "cls"):
                continue
            arg: dict[str, Any] = {
                "name": param_name,
                "description": param_docs.get(param_name, ""),
                "required": param.default is inspect.Parameter.empty,
            }
            arguments.append(arg)
        return arguments

    # ------------------------------------------------------------------
    # Visibility, Listing & Pagination
    # ------------------------------------------------------------------

    def enable_tags(self, tags: set[str], only: bool = False) -> MCPServer:  # noqa: ARG002
        self._tags_enabled = set(tags)
        return self

    def disable_tags(self, tags: set[str]) -> MCPServer:
        self._tags_disabled.update(tags)
        return self

    def _is_visible(self, component: Tool | Resource | Prompt) -> bool:
        if not component.enabled:
            return False
        if self._tags_disabled and (component.tags & self._tags_disabled):
            return False
        return not (self._tags_enabled and not component.tags & self._tags_enabled)

    def _paginate(
        self, items: list[dict[str, Any]], cursor: str | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        offset = 0
        if cursor:
            try:
                offset = max(0, int(cursor))
            except ValueError as exc:
                raise MCPError(ERR_INVALID_PARAMS, f"Invalid cursor: {cursor!r}") from exc
        page = items[offset : offset + self.page_size]
        next_offset = offset + self.page_size
        next_cursor = str(next_offset) if next_offset < len(items) else None
        return page, next_cursor

    def list_tools(self) -> list[dict[str, Any]]:
        return [t.to_mcp_dict() for t in self._tools.values() if self._is_visible(t)]

    def list_resources(self) -> list[dict[str, Any]]:
        return [
            r.to_mcp_dict() for r in self._resources.values() if self._is_visible(r)
        ]

    def list_resource_templates(self) -> list[dict[str, Any]]:
        return [
            r.to_mcp_dict() for r in self._resource_templates if self._is_visible(r)
        ]

    def list_prompts(self) -> list[dict[str, Any]]:
        return [p.to_mcp_dict() for p in self._prompts.values() if self._is_visible(p)]

    async def _list_tools_full(self) -> list[dict[str, Any]]:
        items = self.list_tools()
        for provider in self._providers:
            items.extend(await provider.list_tools())
        for transform in self._transforms:
            items = await transform.transform_tools(items)
        return items

    async def _list_resources_full(self) -> list[dict[str, Any]]:
        items = self.list_resources()
        for provider in self._providers:
            items.extend(await provider.list_resources())
        for transform in self._transforms:
            items = await transform.transform_resources(items)
        return items

    async def _list_prompts_full(self) -> list[dict[str, Any]]:
        items = self.list_prompts()
        for provider in self._providers:
            items.extend(await provider.list_prompts())
        for transform in self._transforms:
            items = await transform.transform_prompts(items)
        return items

    # ------------------------------------------------------------------
    # Execution (Tools, Resources, Prompts, Completions, Tasks)
    # ------------------------------------------------------------------

    @staticmethod
    def _format_tool_result(
        result: Any, *, has_output_schema: bool = False
    ) -> dict[str, Any]:
        # Already a raw MCP result dict with `content`
        if (
            isinstance(result, dict)
            and "content" in result
            and isinstance(result["content"], list)
        ):
            return result

        # Single rich content primitive
        if isinstance(result, _CONTENT_TYPES):
            return {"content": [result.to_dict()]}

        # List of rich content primitives
        if (
            isinstance(result, list)
            and result
            and all(isinstance(x, _CONTENT_TYPES) for x in result)
        ):
            return {"content": [x.to_dict() for x in result]}

        # Plain string -> return verbatim (NEVER double-JSON-quoted!)
        if isinstance(result, str):
            return {"content": [{"type": "text", "text": result}]}

        # Structured object (dict, msgspec.Struct, dataclass) -> structuredContent + text fallback
        plain = _to_plain_json_value(result)
        text = _MCP_JSON_ENC.encode(plain).decode("utf-8")
        if isinstance(plain, dict):
            return {
                "content": [{"type": "text", "text": text}],
                "structuredContent": plain,
            }
        out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
        if has_output_schema:
            out["structuredContent"] = {"result": plain}
        return out

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        ctx: MCPContext | None = None,
    ) -> dict[str, Any]:
        """Invoke a registered tool (or provider tool) and format its MCP result."""
        if not name or not isinstance(name, str):
            raise MCPError(ERR_INVALID_PARAMS, "Missing required 'name' parameter")

        tool = self._tools.get(name)
        if tool is not None and self._is_visible(tool):
            try:
                result = await tool.run(arguments, ctx=ctx)
                return self._format_tool_result(
                    result, has_output_schema=tool.output_schema is not None
                )
            except MCPError:
                raise
            except Exception as exc:
                return {"content": [{"type": "text", "text": str(exc)}], "isError": True}

        # Fallback to dynamic providers
        for provider in self._providers:
            try:
                return await provider.call_tool(name, arguments)
            except (NotImplementedError, ValueError):
                continue

        raise MCPError(ERR_INVALID_PARAMS, f"Unknown tool: {name}")

    @staticmethod
    def _format_resource_content(uri: str, mime_type: str, result: Any) -> dict[str, Any]:
        if isinstance(result, bytes | bytearray):
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": mime_type,
                        "blob": base64.b64encode(bytes(result)).decode("ascii"),
                    }
                ]
            }
        if isinstance(result, str):
            return {"contents": [{"uri": uri, "mimeType": mime_type, "text": result}]}
        return {
            "contents": [
                {"uri": uri, "mimeType": mime_type, "text": _encode_json_text(result)}
            ]
        }

    async def read_resource(self, uri: str) -> dict[str, Any]:
        if not uri or not isinstance(uri, str):
            raise MCPError(ERR_INVALID_PARAMS, "Missing required 'uri' parameter")

        resource = self._resources.get(uri)
        if resource is not None and self._is_visible(resource):
            result = await resource.read()
            return self._format_resource_content(uri, resource.mime_type, result)

        for template in self._resource_templates:
            params = template.matches(uri)
            if params is not None and self._is_visible(template):
                result = await template.read(params)
                return self._format_resource_content(uri, template.mime_type, result)

        for provider in self._providers:
            try:
                return await provider.read_resource(uri)
            except (NotImplementedError, ValueError):
                continue

        raise MCPError(ERR_INVALID_PARAMS, f"Resource not found: {uri}")

    async def get_prompt(
        self, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if not name or not isinstance(name, str):
            raise MCPError(ERR_INVALID_PARAMS, "Missing required 'name' parameter")

        prompt = self._prompts.get(name)
        if prompt is not None and self._is_visible(prompt):
            result = await prompt.render(arguments)
            if isinstance(result, dict) and "messages" in result:
                return result
            if isinstance(result, list):
                messages = []
                for item in result:
                    if isinstance(item, dict) and "role" in item and "content" in item:
                        messages.append(item)
                    elif isinstance(item, _CONTENT_TYPES):
                        messages.append({"role": "user", "content": item.to_dict()})
                    else:
                        messages.append(
                            {"role": "user", "content": {"type": "text", "text": str(item)}}
                        )
                return {"description": prompt.description, "messages": messages}
            if isinstance(result, _CONTENT_TYPES):
                return {
                    "description": prompt.description,
                    "messages": [{"role": "user", "content": result.to_dict()}],
                }
            return {
                "description": prompt.description,
                "messages": [
                    {"role": "user", "content": {"type": "text", "text": str(result)}}
                ],
            }

        for provider in self._providers:
            try:
                return await provider.get_prompt(name, arguments)
            except (NotImplementedError, ValueError):
                continue

        raise MCPError(ERR_INVALID_PARAMS, f"Prompt not found: {name}")

    async def complete(self, params: dict[str, Any]) -> dict[str, Any]:
        """Handle MCP ``completion/complete`` for prompt or resource template arguments."""
        ref = params.get("ref") or {}
        arg = params.get("argument") or {}
        ref_type = ref.get("type", "")
        ref_name = ref.get("name") or ref.get("uri") or ""
        handler = self._completion_handlers.get((ref_type, ref_name))
        if handler is None:
            return {"completion": {"values": [], "hasMore": False}}

        arg_name = arg.get("name", "")
        arg_value = arg.get("value", "")
        if inspect.iscoroutinefunction(handler):
            values = await handler(arg_name, arg_value)
        else:
            values = await asyncio.to_thread(handler, arg_name, arg_value)
        values_list = [str(v) for v in (values or ())]
        has_more = len(values_list) > 100
        return {
            "completion": {
                "values": values_list[:100],
                "total": len(values_list),
                "hasMore": has_more,
            }
        }

    # ------------------------------------------------------------------
    # MCP Tasks Extension (Long-Running Asynchronous Tool Execution)
    # ------------------------------------------------------------------

    async def _start_mcp_task(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        ctx: MCPContext | None = None,
        ttl_ms: int = 300_000,
    ) -> dict[str, Any]:
        task_id = str(uuid.uuid4())
        task_rec: dict[str, Any] = {
            "taskId": task_id,
            "status": "working",
            "statusMessage": f"Running tool '{tool_name}'",
            "ttl": ttl_ms,
            "pollInterval": 500,
            "_result": None,
        }
        self._mcp_tasks[task_id] = task_rec

        async def _runner() -> None:
            try:
                res = await self.call_tool(tool_name, arguments, ctx=ctx)
                task_rec["_result"] = res
                task_rec["status"] = "failed" if res.get("isError") else "completed"
                task_rec["statusMessage"] = (
                    "Tool returned error" if res.get("isError") else "Completed"
                )
            except asyncio.CancelledError:
                task_rec["status"] = "cancelled"
                task_rec["statusMessage"] = "Cancelled"
                raise
            except Exception as exc:
                task_rec["_result"] = {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                }
                task_rec["status"] = "failed"
                task_rec["statusMessage"] = str(exc)

        self._mcp_task_futures[task_id] = asyncio.create_task(_runner())
        return {
            "task": {k: v for k, v in task_rec.items() if not k.startswith("_")}
        }

    # ------------------------------------------------------------------
    # Protocol Handshake, Manifest & Request Dispatch
    # ------------------------------------------------------------------

    def negotiate_protocol_version(self, requested: str | None) -> str:
        if requested in SUPPORTED_PROTOCOL_VERSIONS:
            return requested
        return LATEST_PROTOCOL_VERSION

    def get_manifest(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "protocolVersion": LATEST_PROTOCOL_VERSION,
            "supportedProtocolVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "instructions": self.instructions,
            "tools": self.list_tools(),
            "resources": self.list_resources(),
            "resourceTemplates": self.list_resource_templates(),
            "prompts": self.list_prompts(),
        }

    def get_initialize_response(
        self, requested_version: str | None = None
    ) -> dict[str, Any]:
        version = self.negotiate_protocol_version(requested_version)
        capabilities: dict[str, Any] = {
            "tools": {"listChanged": False},
            "resources": {"subscribe": False, "listChanged": False},
            "prompts": {"listChanged": False},
            "logging": {},
            "completions": {},
        }
        if self._tasks_enabled:
            capabilities["tasks"] = {
                "list": {},
                "cancel": {},
                "requests": {"tools": {"call": {}}},
            }
        server_info: dict[str, Any] = {"name": self.name, "version": self.version}
        if self.title:
            server_info["title"] = self.title
        if self.icons:
            server_info["icons"] = [i.to_dict() for i in self.icons]

        resp: dict[str, Any] = {
            "protocolVersion": version,
            "capabilities": capabilities,
            "serverInfo": server_info,
        }
        if self.instructions:
            resp["instructions"] = self.instructions
        return resp

    async def handle_request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        ctx: MCPContext | None = None,
        component_auth: Any = None,
    ) -> dict[str, Any]:
        """Dispatch an MCP JSON-RPC request through middleware, RBAC, and core handlers."""
        if not method or not isinstance(method, str):
            raise MCPError(ERR_INVALID_REQUEST, "Missing or invalid JSON-RPC method")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise MCPError(ERR_INVALID_PARAMS, "JSON-RPC params must be an object")

        mw_ctx = MiddlewareContext(
            method=method,
            params=params,
            auth=ctx.auth if ctx is not None else None,
        )

        async def _dispatch() -> dict[str, Any]:
            return await self._dispatch_method(
                method, params, ctx=ctx, component_auth=component_auth
            )

        if self._middleware_chain._middlewares:
            return await self._middleware_chain.execute(mw_ctx, _dispatch)
        return await _dispatch()

    async def _dispatch_method(
        self,
        method: str,
        params: dict[str, Any],
        *,
        ctx: MCPContext | None = None,
        component_auth: Any = None,
    ) -> dict[str, Any]:
        auth_ctx = ctx.auth if ctx is not None else None

        if method == "initialize":
            return self.get_initialize_response(params.get("protocolVersion"))

        if method == "ping":
            return {}

        if method in ("notifications/initialized", "notifications/cancelled"):
            return {}

        if method == "logging/setLevel":
            level = params.get("level", "info")
            if level not in (
                "debug",
                "info",
                "notice",
                "warning",
                "error",
                "critical",
                "alert",
                "emergency",
            ):
                raise MCPError(ERR_INVALID_PARAMS, f"Invalid log level: {level!r}")
            self._log_level = level
            return {}

        if method == "tools/list":
            tools = await self._list_tools_full()
            if component_auth is not None and auth_ctx is not None:
                tools = component_auth.filter_tools(tools, auth_ctx)
            page, next_cursor = self._paginate(tools, params.get("cursor"))
            res: dict[str, Any] = {"tools": page}
            if next_cursor is not None:
                res["nextCursor"] = next_cursor
            return res

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            # MCP Tasks extension: task-augmented tool call
            if self._tasks_enabled and isinstance(params.get("task"), dict):
                ttl = int(params["task"].get("ttl", 300_000))
                return await self._start_mcp_task(
                    name, arguments, ctx=ctx, ttl_ms=ttl  # type: ignore[arg-type]
                )
            return await self.call_tool(name, arguments, ctx=ctx)  # type: ignore[arg-type]

        if method == "resources/list":
            resources = await self._list_resources_full()
            if component_auth is not None and auth_ctx is not None:
                resources = component_auth.filter_resources(resources, auth_ctx)
            page, next_cursor = self._paginate(resources, params.get("cursor"))
            res = {"resources": page}
            if next_cursor is not None:
                res["nextCursor"] = next_cursor
            return res

        if method == "resources/templates/list":
            templates = self.list_resource_templates()
            if component_auth is not None and auth_ctx is not None:
                templates = component_auth.filter_resource_templates(templates, auth_ctx)
            page, next_cursor = self._paginate(templates, params.get("cursor"))
            res = {"resourceTemplates": page}
            if next_cursor is not None:
                res["nextCursor"] = next_cursor
            return res

        if method == "resources/read":
            return await self.read_resource(params.get("uri"))  # type: ignore[arg-type]

        if method == "prompts/list":
            prompts = await self._list_prompts_full()
            if component_auth is not None and auth_ctx is not None:
                prompts = component_auth.filter_prompts(prompts, auth_ctx)
            page, next_cursor = self._paginate(prompts, params.get("cursor"))
            res = {"prompts": page}
            if next_cursor is not None:
                res["nextCursor"] = next_cursor
            return res

        if method == "prompts/get":
            return await self.get_prompt(
                params.get("name"), params.get("arguments") or {}  # type: ignore[arg-type]
            )

        if method == "completion/complete":
            return await self.complete(params)

        # MCP Tasks extension methods
        if self._tasks_enabled and method == "tasks/get":
            tid = params.get("taskId", "")
            rec = self._mcp_tasks.get(tid)
            if rec is None:
                raise MCPError(ERR_INVALID_PARAMS, f"Task not found: {tid}")
            return {k: v for k, v in rec.items() if not k.startswith("_")}

        if self._tasks_enabled and method == "tasks/result":
            tid = params.get("taskId", "")
            rec = self._mcp_tasks.get(tid)
            if rec is None:
                raise MCPError(ERR_INVALID_PARAMS, f"Task not found: {tid}")
            fut = self._mcp_task_futures.get(tid)
            if fut is not None and not fut.done():
                await fut
            return rec.get("_result") or {"content": []}

        if self._tasks_enabled and method == "tasks/cancel":
            tid = params.get("taskId", "")
            rec = self._mcp_tasks.get(tid)
            if rec is None:
                raise MCPError(ERR_INVALID_PARAMS, f"Task not found: {tid}")
            fut = self._mcp_task_futures.get(tid)
            if fut is not None and not fut.done():
                fut.cancel()
            rec["status"] = "cancelled"
            return {k: v for k, v in rec.items() if not k.startswith("_")}

        if self._tasks_enabled and method == "tasks/list":
            items = [
                {k: v for k, v in r.items() if not k.startswith("_")}
                for r in self._mcp_tasks.values()
            ]
            page, next_cursor = self._paginate(items, params.get("cursor"))
            res = {"tasks": page}
            if next_cursor is not None:
                res["nextCursor"] = next_cursor
            return res

        raise MCPError(ERR_METHOD_NOT_FOUND, f"Method not found: {method}")


# ---------------------------------------------------------------------------
# Gobstopper MCP Extension Facade (with OpenAPI -> MCP Route Bridge)
# ---------------------------------------------------------------------------


class MCP:
    """Gobstopper MCP extension supporting app/blueprint scoping, latest specs, and route projection."""

    def __init__(
        self,
        app: Any = None,
        blueprint: Any = None,
        name: str = "gobstopper-mcp",
        version: str = "1.0.0",
        instructions: str | None = None,
        namespace: str | None = None,
        *,
        title: str | None = None,
        icons: list[Icon] | None = None,
    ) -> None:
        if app is None and blueprint is None:
            raise ValueError("Must provide either app or blueprint")

        self.app = app
        self.blueprint = blueprint
        self.namespace = namespace

        server_name = f"{namespace}-{name}" if namespace else name
        self.server = MCPServer(
            name=server_name,
            version=version,
            instructions=instructions,
            title=title,
            icons=icons,
        )

        self.tool = self._namespaced_tool()
        if namespace:
            self.resource, self.resource_template = self._namespaced_resource()
        else:
            self.resource = self.server.resource
            self.resource_template = self.server.resource_template
        self.prompt = self.server.prompt
        self.completion = self.server.completion

    def _namespaced_tool(self):
        original_tool = self.server.tool

        def tool_decorator(
            name: str | None = None,
            description: str | None = None,
            tags: set[str] | None = None,
            enabled: bool = True,
            **kwargs: Any,
        ):
            def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
                tool_name = name or func.__name__
                if self.namespace:
                    tool_name = f"{self.namespace}_{tool_name}"
                return original_tool(
                    name=tool_name,
                    description=description,
                    tags=tags,
                    enabled=enabled,
                    **kwargs,
                )(func)

            return decorator

        return tool_decorator

    def _namespaced_resource(self):
        original_resource = self.server.resource
        original_template = self.server.resource_template

        def _prefix_uri(uri: str) -> str:
            if not self.namespace:
                return uri
            if "://" in uri:
                protocol, path = uri.split("://", 1)
                return f"{protocol}://{self.namespace}/{path}"
            return f"{self.namespace}:{uri}"

        def resource_decorator(
            uri: str,
            name: str | None = None,
            description: str | None = None,
            mime_type: str = "application/json",
            tags: set[str] | None = None,
            enabled: bool = True,
            **kwargs: Any,
        ):
            return original_resource(
                uri=_prefix_uri(uri),
                name=name,
                description=description,
                mime_type=mime_type,
                tags=tags,
                enabled=enabled,
                **kwargs,
            )

        def resource_template_decorator(
            uri_template: str,
            name: str | None = None,
            description: str | None = None,
            mime_type: str = "application/json",
            tags: set[str] | None = None,
            enabled: bool = True,
            **kwargs: Any,
        ):
            return original_template(
                uri_template=_prefix_uri(uri_template),
                name=name,
                description=description,
                mime_type=mime_type,
                tags=tags,
                enabled=enabled,
                **kwargs,
            )

        return resource_decorator, resource_template_decorator

    def add_middleware(self, middleware: MiddlewareHandler) -> MCP:
        self.server.add_middleware(middleware)
        return self

    def add_provider(self, provider: Provider) -> MCP:
        self.server.add_provider(provider)
        return self

    def add_transform(self, transform: Transform) -> MCP:
        self.server.add_transform(transform)
        return self

    def enable_tasks(self, task_queue: Any = None) -> MCP:
        self.server.enable_tasks(task_queue)
        return self

    def enable_tags(self, tags: set[str], only: bool = False) -> MCP:
        self.server.enable_tags(tags, only)
        return self

    def disable_tags(self, tags: set[str]) -> MCP:
        self.server.disable_tags(tags)
        return self

    def expose_routes(
        self,
        app: Any = None,
        *,
        prefixes: list[str] | None = None,
        include_tags: set[str] | None = None,
        exclude_paths: set[str] | None = None,
    ) -> list[str]:
        """Project typed Gobstopper HTTP routes directly as MCP tools (OpenAPI <-> MCP bridge).

        Automatically inherits parameter schemas, ``msgspec.Struct`` body schemas,
        return ``outputSchema``, docstring descriptions, and HTTP-method annotations
        (``readOnlyHint`` for ``GET``/``QUERY``, ``destructiveHint`` for ``DELETE``).
        """
        from types import SimpleNamespace

        from ...http.request import Request as _Req
        from ...http.response import Response as _Resp

        target_app = app or self.app
        if target_app is None:
            raise ValueError("expose_routes requires an app instance")

        excluded = set(exclude_paths or ()) | {
            "/health",
            "/ready",
            "/metrics",
            "/openapi.json",
            "/scalar",
            "/redoc",
            "/elements",
        }
        registered: list[str] = []

        for rh in getattr(target_app, "_all_routes", ()) or ():
            if getattr(rh, "is_websocket", False):
                continue
            if rh.pattern in excluded or rh.pattern.startswith("/_gobstopper"):
                continue
            if prefixes and not any(rh.pattern.startswith(p) for p in prefixes):
                continue
            oa_meta = getattr(rh.handler, "__openapi__", {}) or {}
            doc_tags = set((oa_meta.get("doc") or {}).get("tags", ()))
            if include_tags and not (doc_tags & include_tags):
                continue

            primary_method = (rh.methods[0] if rh.methods else "GET").upper()
            base_name = getattr(rh.handler, "__name__", None) or (
                rh.pattern.strip("/").replace("/", "_")
            )
            tool_name = f"{self.namespace}_{base_name}" if self.namespace else base_name
            if tool_name in self.server._tools:
                continue

            oa_doc = oa_meta.get("doc") or {}
            summary, full_desc, _ = parse_docstring_sections(rh.handler.__doc__)
            description = (
                oa_doc.get("description")
                or oa_doc.get("summary")
                or full_desc
                or summary
                or f"{primary_method} {rh.pattern}"
            )

            in_schema = build_function_input_schema(
                rh.handler, skip_params=("self", "cls", "request")
            )
            out_schema = build_function_output_schema(rh.handler)
            annotations = ToolAnnotations(
                title=oa_doc.get("summary") or summary or tool_name,
                read_only_hint=primary_method in ("GET", "HEAD", "QUERY"),
                destructive_hint=primary_method == "DELETE",
                idempotent_hint=primary_method in ("GET", "HEAD", "PUT", "DELETE", "QUERY"),
            )

            # Build direct bridge coroutine calling the route handler cleanly
            def _make_bridge(route_handler: Any, http_method: str):
                sig = route_handler.signature or inspect.signature(route_handler.handler)
                try:
                    hints = get_type_hints(route_handler.handler, include_extras=True)
                except Exception:
                    hints = {}

                async def _bridge(**kwargs: Any) -> Any:
                    coerced: dict[str, Any] = {}
                    for pname, pval in kwargs.items():
                        ann = hints.get(pname)
                        if ann is not None:
                            base_t, _desc, _rest = extract_param_descriptor(ann)
                            if isinstance(pval, dict | list) and isinstance(base_t, type):
                                try:
                                    if issubclass(base_t, msgspec.Struct) or dataclasses.is_dataclass(base_t):
                                        pval = msgspec.convert(pval, type=base_t)
                                except Exception:
                                    pass
                        coerced[pname] = pval

                    scope = SimpleNamespace(
                        proto="http",
                        method=http_method,
                        path=route_handler.pattern,
                        query_string="",
                        headers={},
                        client=("mcp-bridge", 0),
                    )
                    req = _Req(scope, None)  # type: ignore[arg-type]
                    req.app = target_app
                    if "request" in sig.parameters:
                        res = route_handler.handler(req, **coerced)
                    else:
                        res = route_handler.handler(**coerced)
                    if inspect.isawaitable(res):
                        res = await res
                    if isinstance(res, _Resp):
                        if isinstance(res.body, bytes):
                            try:
                                return msgspec.json.decode(res.body)
                            except Exception:
                                return res.body.decode("utf-8", errors="replace")
                        return res.body
                    return res

                return _bridge

            bridge_fn = _make_bridge(rh, primary_method)
            self.server._tools[tool_name] = Tool(
                name=tool_name,
                description=description,
                input_schema=in_schema,
                handler=bridge_fn,
                title=oa_doc.get("summary") or summary or None,
                output_schema=out_schema,
                annotations=annotations,
                tags=doc_tags,
            )
            registered.append(tool_name)

        return registered

    def mount(
        self,
        app: Any = None,
        path: str | None = None,
        *,
        enable_docs: bool | None = None,
        auth: Any = None,
        component_auth: Any = None,
        oauth_resource: Any = None,
        allowed_origins: list[str] | None = None,
        stateless: bool = True,
    ) -> None:
        """Mount MCP Streamable HTTP endpoint on a Gobstopper app served by Granian/RSGI."""
        from .transport import mount_mcp

        target_app = app or self.app
        if path is None:
            if self.blueprint:
                prefix = self.blueprint.url_prefix or ""
                path = f"{prefix}/mcp".replace("//", "/")
            else:
                path = "/mcp"

        # Default docs UI off when auth is configured unless explicitly requested
        eff_docs = (
            enable_docs
            if enable_docs is not None
            else (auth is None and component_auth is None and oauth_resource is None)
        )

        mount_mcp(
            target_app,
            path,
            self.server,
            enable_docs=eff_docs,
            auth=auth,
            component_auth=component_auth,
            oauth_resource=oauth_resource,
            allowed_origins=allowed_origins,
            stateless=stateless,
        )

    def run(self, transport: str = "stdio") -> None:
        if transport == "stdio":
            from .transport import STDIOTransport

            STDIOTransport(self.server).run()
        else:
            raise ValueError(
                f"Standalone transport '{transport}' not supported. "
                "Use mcp.mount(app) for production deployments."
            )

    async def handle_request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        ctx: MCPContext | None = None,
        component_auth: Any = None,
    ) -> dict[str, Any]:
        return await self.server.handle_request(
            method, params, ctx=ctx, component_auth=component_auth
        )


__all__ = [
    "SUPPORTED_PROTOCOL_VERSIONS",
    "LATEST_PROTOCOL_VERSION",
    "ERR_PARSE",
    "ERR_INVALID_REQUEST",
    "ERR_METHOD_NOT_FOUND",
    "ERR_INVALID_PARAMS",
    "ERR_INTERNAL",
    "MCPError",
    "TransportType",
    "Icon",
    "ToolAnnotations",
    "TextContent",
    "ImageContent",
    "AudioContent",
    "ResourceLink",
    "EmbeddedResource",
    "MCPContext",
    "Tool",
    "Resource",
    "Prompt",
    "MCPServer",
    "MCP",
]
