"""Gobstopper MCP Extension (Model Context Protocol 2024-11-05 -> 2026-07-28).

Supports:
- Streamable HTTP & 2026-07-28 Stateless Core served natively by Granian/RSGI
- Persistent single-loop Async STDIO transport for local MCP clients
- Shared JSON Schema 2020-12 ``inputSchema`` & ``outputSchema`` + ``structuredContent``
- Tool ``title``, ``icons``, ``annotations``, rich content primitives, and ``MCPContext``
- OAuth 2.1 / RFC 9728 Protected Resource Metadata, Origin DNS-rebinding defense & RBAC
- Wired Middleware, Providers, Transforms, MCP Tasks extension, and OpenAPI route bridge
"""

from .auth import (
    AuthContext,
    ComponentAuth,
    GobstopperSessionAuth,
    MCPAuth,
    OAuthBearerAuth,
    OAuthProtectedResourceConfig,
)
from .client import MCPClient, MCPResourceProxy, MCPToolProxy, PromptMessage, ResourceContent, ToolResult
from .decorators import prompt, resource, resource_template, tool
from .docs import attach_mcp_docs
from .embedding import KnowledgeMCP, PipelineStep, RunStatus, StepStatus
from .middleware import (
    MCPCache,
    MCPErrorHandler,
    MCPRateLimiter,
    MCPRequestLogger,
    MiddlewareChain,
    MiddlewareContext,
)
from .providers import AggregateProvider, LocalProvider, Provider
from .server import (
    LATEST_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    AudioContent,
    EmbeddedResource,
    Icon,
    ImageContent,
    MCP,
    MCPContext,
    MCPError,
    MCPServer,
    ResourceLink,
    TextContent,
    ToolAnnotations,
)
from .transforms import (
    AddMetadata,
    ChainTransform,
    DeprecateTool,
    DescribeTool,
    FilterByTag,
    Namespace,
    RenameTool,
    Transform,
)
from .transport import STDIOTransport, mcp_handler, mount_mcp

__all__ = [
    "LATEST_PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "MCP",
    "MCPServer",
    "MCPContext",
    "MCPError",
    "ToolAnnotations",
    "Icon",
    "TextContent",
    "ImageContent",
    "AudioContent",
    "ResourceLink",
    "EmbeddedResource",
    "tool",
    "resource",
    "resource_template",
    "prompt",
    "AuthContext",
    "MCPAuth",
    "OAuthBearerAuth",
    "OAuthProtectedResourceConfig",
    "ComponentAuth",
    "GobstopperSessionAuth",
    "MiddlewareContext",
    "MCPRequestLogger",
    "MCPRateLimiter",
    "MCPCache",
    "MCPErrorHandler",
    "MiddlewareChain",
    "MCPClient",
    "MCPToolProxy",
    "MCPResourceProxy",
    "ToolResult",
    "ResourceContent",
    "PromptMessage",
    "STDIOTransport",
    "mcp_handler",
    "mount_mcp",
    "attach_mcp_docs",
    "Provider",
    "LocalProvider",
    "AggregateProvider",
    "Transform",
    "Namespace",
    "FilterByTag",
    "RenameTool",
    "DescribeTool",
    "DeprecateTool",
    "AddMetadata",
    "ChainTransform",
    "KnowledgeMCP",
    "PipelineStep",
    "StepStatus",
    "RunStatus",
]

__version__ = "0.2.0"
