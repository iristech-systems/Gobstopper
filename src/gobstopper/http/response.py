"""HTTP Response handling for Gobstopper framework.

This module provides response classes and utilities for handling HTTP responses
in the Gobstopper web framework. It includes support for standard responses, JSON
serialization, file serving, and streaming responses with full RSGI protocol
integration.

Classes:
    Response: Standard HTTP response with flexible content types and headers
    JSONResponse: JSON response with high-performance msgspec serialization
    FileResponse: File serving response with automatic MIME type detection
    StreamResponse: Streaming response for server-sent events and large content

Key Features:
    - Automatic content type detection
    - Secure cookie management with production enforcement
    - RSGI protocol compatibility
    - High-performance JSON serialization via msgspec
    - File serving with MIME type detection
    - Streaming support for progressive content delivery
    - Comprehensive header and cookie management

Example:
    Basic response types:

    >>> # Standard text/HTML response
    >>> return Response("Hello World")

    >>> # JSON API response
    >>> return JSONResponse({"status": "success", "data": results})

    >>> # File download
    >>> return FileResponse("reports/data.pdf", filename="report.pdf")

    >>> # Streaming response
    >>> async def event_stream():
    ...     for i in range(100):
    ...         yield f"data: Event {i}\\n\\n"
    >>> return StreamResponse(event_stream(), content_type="text/event-stream")

See Also:
    :mod:`gobstopper.http.helpers`: Helper functions (jsonify, send_file, stream_template)
    :mod:`gobstopper.http.sse`: Server-sent events support (SSEStream, format_sse)
    :class:`gobstopper.core.app.Gobstopper`: Main application class with RSGI protocol handling
"""

import msgspec
import mimetypes
import os
from pathlib import Path
from typing import Any, Awaitable, Callable
from ..log import log

_JSON_ENCODER = msgspec.json.Encoder()


def _reject_crlf(label: str, value: str) -> str:
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError(f"Invalid {label}: header control characters are not allowed")
    return value


class Response:
    """HTTP response with flexible content types and headers."""

    __slots__ = ("status", "body", "_headers_dict", "_cookies")

    def __init__(
        self,
        body: Any = "",
        status: int = 200,
        headers: dict[str, str] | None = None,
        content_type: str | None = None,
    ):
        # Fast path for the 99% case: str or bytes without __html__
        btype = type(body)
        if btype is str:
            self.body: bytes | str = body
            default_type = "text/html; charset=utf-8"
        elif btype is bytes:
            self.body = body
            default_type = "application/octet-stream"
        elif hasattr(body, "__html__"):
            self.body = body.__html__()
            if content_type is None:
                content_type = "text/html; charset=utf-8"
            default_type = "text/html; charset=utf-8"
        else:
            self.body = str(body)
            default_type = "text/plain; charset=utf-8"

        self.status = status
        self._cookies: list[str] = []

        if headers is None:
            self._headers_dict = {"content-type": content_type or default_type}
        else:
            self._headers_dict = headers
            if not self._has_content_type(headers):
                self._headers_dict["content-type"] = content_type or default_type

    @staticmethod
    def _has_content_type(headers: dict[str, str]) -> bool:
        if "content-type" in headers or "Content-Type" in headers:
            return True
        for k in headers:
            if k.lower() == "content-type":
                return True
        return False

    def _get_header(self, name: str) -> str | None:
        """Get a header value case-insensitively."""
        if name in self._headers_dict:
            return self._headers_dict[name]
        target = name.lower()
        for k, v in self._headers_dict.items():
            if k.lower() == target:
                return v
        return None

    def _set_header(self, name: str, value: str):
        """Set a header value, replacing existing case-insensitively."""
        target = name.lower()
        for k in self._headers_dict:
            if k.lower() == target:
                self._headers_dict[k] = value
                return
        self._headers_dict[name] = value

    @property
    def headers(self) -> dict[str, str]:
        """Return the response headers."""
        return self._headers_dict

    def set_cookie(
        self,
        name: str,
        value: str,
        *,
        path: str = "/",
        domain: str | None = None,
        max_age: int | None = None,
        expires: str | None = None,
        secure: bool = True,
        httponly: bool = True,
        samesite: str | None = "Strict",
    ):
        """Set a cookie with comprehensive security options.

        Adds a Set-Cookie header to the response with secure defaults appropriate
        for production environments. In production (ENV=production), enforces
        secure cookie settings unless explicitly disabled via environment variable.

        Args:
            name: Cookie name
            value: Cookie value
            path: Cookie path scope (default: "/")
            domain: Cookie domain scope (optional, defaults to current domain)
            max_age: Cookie lifetime in seconds (optional, None means session cookie)
            expires: Cookie expiration date in HTTP format (optional, overridden by max_age)
            secure: Require HTTPS transmission (default: True, enforced in production)
            httponly: Prevent JavaScript access (default: True, enforced in production)
            samesite: CSRF protection level - "Strict", "Lax", or "None" (default: "Strict",
                     enforced to at least "Lax" in production)

        Examples:
            Basic session cookie:

            >>> response = Response("Welcome")
            >>> response.set_cookie("session_id", "abc123")

            Persistent cookie with expiration:

            >>> response.set_cookie("user_pref", "dark_mode",
            ...                    max_age=86400*30)  # 30 days

            Subdomain cookie:

            >>> response.set_cookie("auth_token", token,
            ...                    domain=".example.com",
            ...                    secure=True,
            ...                    httponly=True)

            Development-only insecure cookie:

            >>> # Set ENV=development and GOBSTOPPER_ALLOW_INSECURE_COOKIES=true
            >>> response.set_cookie("debug", "1", secure=False)

        Note:
            Production security enforcement (when ENV=production):
            - secure=False is overridden to True with warning
            - httponly=False is overridden to True with warning
            - samesite=None is overridden to "Lax" with warning

            Set GOBSTOPPER_ALLOW_INSECURE_COOKIES=true to disable enforcement
            (legacy WOPR_ALLOW_INSECURE_COOKIES supported).

        See Also:
            :meth:`delete_cookie`: Remove a cookie
        """
        _reject_crlf("cookie name", name)
        _reject_crlf("cookie value", value)
        _reject_crlf("cookie path", path)
        if domain is not None:
            _reject_crlf("cookie domain", domain)
        if expires is not None:
            _reject_crlf("cookie expires", expires)
        if samesite is not None:
            _reject_crlf("cookie samesite", samesite)
        if any(ch in name for ch in ";=, \t"):
            raise ValueError(f"Invalid cookie name: {name!r}")

        # Enforce secure defaults in production unless explicitly overridden via env flag
        try:
            env = os.getenv("ENV", "development").lower()
            allow_insecure = (
                os.getenv(
                    "GOBSTOPPER_ALLOW_INSECURE_COOKIES",
                    os.getenv("WOPR_ALLOW_INSECURE_COOKIES", "false"),
                ).lower()
                == "true"
            )
            if env == "production" and not allow_insecure:
                if not secure:
                    log.warning(
                        "Overriding insecure cookie: Secure=False in production; forcing Secure=True"
                    )
                    secure = True
                if not httponly:
                    log.warning(
                        "Overriding insecure cookie: HttpOnly=False in production; forcing HttpOnly=True"
                    )
                    httponly = True
                if samesite is None:
                    log.warning(
                        "Overriding insecure cookie: SameSite not set in production; forcing SameSite=Lax"
                    )
                    samesite = "Lax"
        except Exception:
            pass
        parts = [f"{name}={value}", f"Path={path}"]
        if domain:
            parts.append(f"Domain={domain}")
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        if expires:
            parts.append(f"Expires={expires}")
        if secure:
            parts.append("Secure")
        if httponly:
            parts.append("HttpOnly")
        if samesite:
            parts.append(f"SameSite={samesite}")
        self._cookies.append("; ".join(parts))

    def delete_cookie(self, name: str, *, path: str = "/", domain: str | None = None):
        """Delete a cookie by setting it to expire immediately.

        Removes a cookie from the client by setting an expired Set-Cookie header.
        The path and domain must match the original cookie for proper deletion.

        Args:
            name: Cookie name to delete
            path: Cookie path scope (must match original, default: "/")
            domain: Cookie domain scope (must match original, optional)

        Examples:
            Delete a session cookie:

            >>> response = Response("Logged out")
            >>> response.delete_cookie("session_id")

            Delete a subdomain cookie:

            >>> response.delete_cookie("auth_token", domain=".example.com")

            Delete a path-specific cookie:

            >>> response.delete_cookie("cart_id", path="/shop")

        Note:
            To successfully delete a cookie, path and domain must match
            the values used when the cookie was originally set.

        See Also:
            :meth:`set_cookie`: Set a cookie
        """
        self.set_cookie(name, "", path=path, domain=domain, max_age=0)

    def to_rsgi_headers(self) -> list[tuple[str, str]]:
        """Convert response headers to RSGI protocol format."""
        items = list(self._headers_dict.items())
        if self._cookies:
            for c in self._cookies:
                items.append(("set-cookie", c))
        return items


class JSONResponse(Response):
    """HTTP response for JSON data with automatic, high-performance serialization."""

    __slots__ = ()

    def __init__(self, data: Any, status: int = 200, headers: dict[str, str] | None = None, **kwargs):
        body = _JSON_ENCODER.encode(data)
        if headers is None and not kwargs:
            self.body = body
            self.status = status
            self._cookies = []
            self._headers_dict = {"content-type": "application/json"}
        else:
            super().__init__(body, status, headers=headers, content_type="application/json", **kwargs)


class FileResponse(Response):
    """HTTP response for serving files with proper headers and MIME detection."""

    __slots__ = ("file_path", "filename")

    def __init__(
        self,
        path: str | Path,
        filename: str | None = None,
        status: int = 200,
        headers: dict[str, str] | None = None,
        as_attachment: bool = True,
    ):
        self.file_path = str(path)
        raw_filename = filename or os.path.basename(self.file_path)
        # Strip CR/LF/null/quotes/path separators to prevent Content-Disposition injection
        safe_filename = (
            raw_filename.replace("\r", "")
            .replace("\n", "")
            .replace("\x00", "")
            .replace('"', "")
            .replace("\\", "_")
            .replace("/", "_")
        )
        self.filename = safe_filename

        content_type, _ = mimetypes.guess_type(self.file_path)
        if not content_type:
            content_type = "application/octet-stream"

        headers = dict(headers) if headers else {}
        if not any(k.lower() == "content-type" for k in headers):
            headers["content-type"] = content_type
        if as_attachment and not any(k.lower() == "content-disposition" for k in headers):
            headers["content-disposition"] = f'attachment; filename="{self.filename}"'

        super().__init__("", status, headers)


class StreamResponse:
    """HTTP streaming response for real-time data and large content."""

    __slots__ = ("generator", "status", "headers")

    def __init__(
        self,
        generator: Callable[[], Awaitable],
        status: int = 200,
        headers: dict[str, str] | None = None,
        content_type: str = "text/plain",
    ):
        self.generator = generator
        self.status = status
        self.headers = headers or {}
        self.headers["content-type"] = content_type


def redirect(location: str, status: int = 302) -> Response:
    """Create a redirect response to the given location.

    Flask/Quart-style redirect helper that creates an HTTP redirect response.
    Commonly used with ``url_for()`` for type-safe redirects to named routes.

    Args:
        location: URL to redirect to. Can be absolute (/path) or relative (path)
            or full URL (https://example.com/path)
        status: HTTP redirect status code. Common values:
            - 301: Moved Permanently (cached by browsers)
            - 302: Found (temporary, default)
            - 303: See Other (POST → GET redirect)
            - 307: Temporary Redirect (preserves method)
            - 308: Permanent Redirect (preserves method)

    Returns:
        Response object with Location header and appropriate status code

    Examples:
        Simple redirect:

        >>> return redirect('/dashboard')

        Redirect to named route:

        >>> return redirect(app.url_for('user_profile', user_id=123))

        Permanent redirect:

        >>> return redirect('/new-location', status=301)

        Post-redirect-get pattern:

        >>> @app.post('/users')
        >>> async def create_user(request):
        ...     user_id = save_user()
        ...     return redirect(app.url_for('user_detail', id=user_id), status=303)

        External redirect:

        >>> return redirect('https://example.com/login')

    Note:
        - Default 302 is safe for most use cases
        - Use 301 carefully as browsers cache it permanently
        - Use 303 for POST → GET redirects (RESTful pattern)
        - Use 307/308 if you need to preserve the HTTP method

    See Also:
        :meth:`Gobstopper.url_for`: Build URLs for named routes
        :class:`Response`: Base response class
    """
    _reject_crlf("redirect location", location)
    return Response("", status=status, headers={"Location": location})
