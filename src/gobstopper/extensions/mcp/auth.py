"""MCP Authentication, RBAC, and OAuth 2.1 / RFC 9728 Protected Resource Metadata.

Supports:
- ``MCPAuth``: Built-in HMAC-SHA256 bearer tokens (zero external dependencies)
- ``OAuthBearerAuth``: Pluggable async/sync OAuth 2.1 / JWT token verifier with
  RFC 8707 audience/resource validation and RFC 9728 Protected Resource Metadata
- ``ComponentAuth``: Per-tool, per-resource (including URI template regex matching!),
  and per-prompt RBAC + list filtering so unauthorized capabilities are never leaked
- ``GobstopperSessionAuth``: Integration with ``SecurityMiddleware`` sessions
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import msgspec

_AUTH_JSON_ENC = msgspec.json.Encoder()
_AUTH_JSON_DEC = msgspec.json.Decoder()


@dataclass
class AuthContext:
    """Authentication and authorization context for an MCP request."""

    user_id: str | None = None
    session_id: str | None = None
    roles: set[str] = field(default_factory=set)
    scopes: set[str] = field(default_factory=set)
    claims: dict[str, Any] = field(default_factory=dict)
    authenticated: bool = False


@dataclass
class OAuthProtectedResourceConfig:
    """RFC 9728 OAuth 2.0 Protected Resource Metadata configuration for remote MCP servers.

    Advertised at ``/.well-known/oauth-protected-resource`` (and path-scoped subpath)
    and referenced in ``WWW-Authenticate`` headers on ``401`` / ``403`` responses.
    """

    resource: str
    authorization_servers: list[str]
    scopes_supported: list[str] = field(default_factory=list)
    bearer_methods_supported: list[str] = field(default_factory=lambda: ["header"])
    resource_documentation: str | None = None
    resource_name: str | None = None

    def to_metadata_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "resource": self.resource,
            "authorization_servers": list(self.authorization_servers),
            "bearer_methods_supported": list(self.bearer_methods_supported),
        }
        if self.scopes_supported:
            doc["scopes_supported"] = list(self.scopes_supported)
        if self.resource_documentation:
            doc["resource_documentation"] = self.resource_documentation
        if self.resource_name:
            doc["resource_name"] = self.resource_name
        return doc

    def www_authenticate_header(
        self,
        metadata_url: str,
        *,
        error: str | None = None,
        error_description: str | None = None,
        scope: str | None = None,
    ) -> str:
        parts = [f'resource_metadata="{metadata_url}"']
        if error:
            parts.append(f'error="{error}"')
        if error_description:
            safe_desc = error_description.replace('"', "'")
            parts.append(f'error_description="{safe_desc}"')
        if scope:
            parts.append(f'scope="{scope}"')
        return "Bearer " + ", ".join(parts)


class MCPAuth:
    """Built-in HMAC-SHA256 bearer token authentication for MCP servers."""

    def __init__(
        self,
        secret_key: str | None = None,
        token_expiry: int = 3600,
    ) -> None:
        self.secret_key = secret_key or secrets.token_hex(32)
        self.token_expiry = token_expiry

    def generate_token(
        self,
        user_id: str,
        roles: set[str] | None = None,
        scopes: set[str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> str:
        """Generate a signed MCP bearer token."""
        payload = {
            "user_id": user_id,
            "roles": sorted(roles or ()),
            "scopes": sorted(scopes or ()),
            "extra": extra or {},
            "exp": time.time() + self.token_expiry,
            "nonce": secrets.token_hex(8),
        }
        payload_bytes = msgspec.json.encode(payload, order="sorted")
        payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii")
        signature = hmac.new(
            self.secret_key.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return f"{payload_b64}.{signature}"

    def verify_token(self, token: str) -> dict[str, Any] | None:
        """Verify and decode a signed MCP token; returns None if invalid or expired."""
        try:
            payload_b64, signature = token.split(".", 1)
            expected_sig = hmac.new(
                self.secret_key.encode("utf-8"),
                payload_b64.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(signature, expected_sig):
                return None

            raw = base64.urlsafe_b64decode(payload_b64.encode("ascii"))
            payload = _AUTH_JSON_DEC.decode(raw)
            if not isinstance(payload, dict):
                return None
            if payload.get("exp", 0) < time.time():
                return None
            return payload
        except Exception:
            return None

    def get_auth_context(self, token: str | None) -> AuthContext:
        """Extract ``AuthContext`` from an ``Authorization`` header value."""
        if not token:
            return AuthContext()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        payload = self.verify_token(token)
        if not payload:
            return AuthContext()
        return AuthContext(
            user_id=payload.get("user_id"),
            session_id=payload.get("session_id"),
            roles=set(payload.get("roles", ())),
            scopes=set(payload.get("scopes", ())),
            claims=payload,
            authenticated=True,
        )


class OAuthBearerAuth:
    """Pluggable OAuth 2.1 / JWT bearer token authenticator with RFC 8707 audience check.

    Accepts any sync or async ``verifier(token: str) -> AuthContext | dict | None``
    (for example, a PyJWT/JWKS verifier or OAuth2 introspection call).
    """

    def __init__(
        self,
        verifier: Callable[[str], Any],
        *,
        resource_config: OAuthProtectedResourceConfig | None = None,
        required_scopes: set[str] | None = None,
    ) -> None:
        self.verifier = verifier
        self.resource_config = resource_config
        self.required_scopes = set(required_scopes or ())

    async def get_auth_context_async(self, token: str | None) -> AuthContext:
        if not token or not token.lower().startswith("bearer "):
            return AuthContext()
        raw_token = token[7:].strip()
        if not raw_token:
            return AuthContext()

        res = self.verifier(raw_token)
        if inspect.isawaitable(res):
            res = await res
        if res is None:
            return AuthContext()
        if isinstance(res, AuthContext):
            ctx = res
        elif isinstance(res, dict):
            # Enforce RFC 8707 audience binding if resource_config is configured
            if self.resource_config is not None and "aud" in res:
                aud = res["aud"]
                aud_set = {aud} if isinstance(aud, str) else set(aud or ())
                if self.resource_config.resource not in aud_set:
                    return AuthContext()
            scope_val = res.get("scope", "")
            scopes = (
                set(scope_val.split())
                if isinstance(scope_val, str)
                else set(scope_val or ())
            )
            ctx = AuthContext(
                user_id=res.get("sub") or res.get("user_id"),
                roles=set(res.get("roles", ())),
                scopes=scopes,
                claims=res,
                authenticated=True,
            )
        else:
            return AuthContext()

        if ctx.authenticated and self.required_scopes and not self.required_scopes.issubset(ctx.scopes):
            # Authenticated but missing required scope (caller checks scopes for 403)
            ctx.claims.setdefault("_missing_scopes", sorted(self.required_scopes - ctx.scopes))
        return ctx

    def get_auth_context(self, token: str | None) -> AuthContext:
        """Sync compatibility wrapper (use ``get_auth_context_async`` in async handlers)."""
        if not token or not token.lower().startswith("bearer "):
            return AuthContext()
        raw_token = token[7:].strip()
        res = self.verifier(raw_token)
        if inspect.isawaitable(res):
            raise RuntimeError("Async verifier requires await get_auth_context_async()")
        if isinstance(res, AuthContext):
            return res
        if isinstance(res, dict):
            return AuthContext(
                user_id=res.get("sub") or res.get("user_id"),
                roles=set(res.get("roles", ())),
                scopes=set(res.get("scope", "").split())
                if isinstance(res.get("scope"), str)
                else set(res.get("scope", ())),
                claims=res,
                authenticated=True,
            )
        return AuthContext()


def _compile_uri_pattern(uri: str) -> re.Pattern[str]:
    """Compile an exact URI or RFC 6570-style URI template into a literal-escaped regex."""
    parts: list[str] = []
    last = 0
    for match in re.finditer(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", uri):
        parts.append(re.escape(uri[last : match.start()]))
        parts.append(r"[^/]+")
        last = match.end()
    parts.append(re.escape(uri[last:]))
    return re.compile("^" + "".join(parts) + "$")


class ComponentAuth:
    """Component-level RBAC for MCP tools, resources (including templates), and prompts."""

    def __init__(self, auth: Any) -> None:
        self.auth = auth
        self._tool_auth: dict[str, Callable[[AuthContext], bool]] = {}
        self._resource_auth: dict[str, Callable[[AuthContext], bool]] = {}
        self._resource_template_auth: list[
            tuple[str, re.Pattern[str], Callable[[AuthContext], bool]]
        ] = []
        self._prompt_auth: dict[str, Callable[[AuthContext], bool]] = {}

    @staticmethod
    def _make_role_checker(required_roles: tuple[str, ...]) -> Callable[[AuthContext], bool]:
        req = set(required_roles)
        return lambda ctx: bool(
            ctx.authenticated
            and ("admin" in ctx.roles or bool(ctx.roles & req) or bool(ctx.scopes & req))
        )

    def require_tool(self, tool_name: str, *required_roles: str):
        """Require specific roles/scopes to list or invoke ``tool_name``."""
        checker = self._make_role_checker(required_roles)
        self._tool_auth[tool_name] = checker

        def decorator(func: Callable) -> Callable:
            return func

        return decorator

    def require_resource(self, uri: str, *required_roles: str):
        """Require specific roles/scopes to list or read a resource URI or URI template."""
        checker = self._make_role_checker(required_roles)
        self._resource_auth[uri] = checker
        if "{" in uri and "}" in uri:
            self._resource_template_auth.append((uri, _compile_uri_pattern(uri), checker))

        def decorator(func: Callable) -> Callable:
            return func

        return decorator

    def require_prompt(self, prompt_name: str, *required_roles: str):
        """Require specific roles/scopes to list or render ``prompt_name``."""
        checker = self._make_role_checker(required_roles)
        self._prompt_auth[prompt_name] = checker

        def decorator(func: Callable) -> Callable:
            return func

        return decorator

    def check_tool_access(self, tool_name: str, context: AuthContext) -> bool:
        checker = self._tool_auth.get(tool_name)
        return checker(context) if checker else True

    def check_resource_access(self, uri: str, context: AuthContext) -> bool:
        checker = self._resource_auth.get(uri)
        if checker is not None:
            return checker(context)
        for _tpl, pattern, tpl_checker in self._resource_template_auth:
            if pattern.match(uri):
                return tpl_checker(context)
        return True

    def check_prompt_access(self, prompt_name: str, context: AuthContext) -> bool:
        checker = self._prompt_auth.get(prompt_name)
        return checker(context) if checker else True

    def filter_tools(
        self, tools: list[dict[str, Any]], context: AuthContext
    ) -> list[dict[str, Any]]:
        return [t for t in tools if self.check_tool_access(t.get("name", ""), context)]

    def filter_resources(
        self, resources: list[dict[str, Any]], context: AuthContext
    ) -> list[dict[str, Any]]:
        return [
            r for r in resources if self.check_resource_access(r.get("uri", ""), context)
        ]

    def filter_resource_templates(
        self, templates: list[dict[str, Any]], context: AuthContext
    ) -> list[dict[str, Any]]:
        return [
            t
            for t in templates
            if self.check_resource_access(t.get("uriTemplate", ""), context)
        ]

    def filter_prompts(
        self, prompts: list[dict[str, Any]], context: AuthContext
    ) -> list[dict[str, Any]]:
        return [
            p for p in prompts if self.check_prompt_access(p.get("name", ""), context)
        ]


class GobstopperSessionAuth:
    """Integration with Gobstopper ``SecurityMiddleware`` sessions."""

    def __init__(self, security_middleware: Any) -> None:
        self.security = security_middleware

    def get_context_from_session(self, session: dict[str, Any]) -> AuthContext:
        if not session:
            return AuthContext()
        user = session.get("user", {})
        if not user:
            return AuthContext()
        return AuthContext(
            user_id=user.get("id") or user.get("username"),
            session_id=session.get("session_id"),
            roles=set(user.get("roles", ())),
            scopes=set(user.get("scopes", ())),
            authenticated=bool(user.get("is_authenticated")),
        )


__all__ = [
    "AuthContext",
    "OAuthProtectedResourceConfig",
    "MCPAuth",
    "OAuthBearerAuth",
    "ComponentAuth",
    "GobstopperSessionAuth",
]
