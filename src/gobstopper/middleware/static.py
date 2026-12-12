"""
Static file middleware for Gobstopper framework.

This module provides secure static file serving with automatic MIME type detection,
caching headers, and directory traversal protection. This is the pure Python
implementation, suitable for development and production use.
"""

import mimetypes
import os
from pathlib import Path
from typing import Callable, Awaitable, Any
from urllib.parse import unquote

from ..http.request import Request
from ..http.response import FileResponse, Response


class StaticFileMiddleware:
    """Middleware for serving static files securely.

    This middleware serves static files from a designated directory with built-in
    security features to prevent directory traversal attacks. It automatically
    detects MIME types and adds appropriate caching headers.

    Security Features:
        - Directory traversal protection (prevents '..' attacks)
        - Path validation to ensure files are within static directory
        - Automatic MIME type detection
        - 403 Forbidden for invalid paths
        - 404 Not Found for missing files

    Performance Features:
        - Cache-Control headers (1 hour default)
        - Content-Type auto-detection
        - Content-Length headers
        - Efficient file reading

    Args:
        static_dir: Directory containing static files. Can be relative or absolute.
            Default is 'static'. The directory must exist.
        url_prefix: URL prefix for static routes. Must start with '/'.
            Default is '/static'. Requests to this prefix will serve static files.

    Examples:
        Basic static file serving::

            from gobstopper.middleware import StaticFileMiddleware

            # Serve files from './static' at '/static' URLs
            static = StaticFileMiddleware()
            app.add_middleware(static)

        Custom directory and prefix::

            static = StaticFileMiddleware(
                static_dir='public',
                url_prefix='/assets'
            )
            app.add_middleware(static)

        Multiple static directories::

            # Serve from different directories with different prefixes
            app.add_middleware(StaticFileMiddleware('css', '/css'))
            app.add_middleware(StaticFileMiddleware('js', '/js'))
            app.add_middleware(StaticFileMiddleware('images', '/images'))

    Note:
        - For production with high traffic, consider using RustStaticMiddleware
        - The middleware automatically adds 'public, max-age=3600' cache headers
        - MIME types are detected using Python's mimetypes module
        - Unknown file types default to 'application/octet-stream'

    Security Considerations:
        - Never serve files from user-controlled directories
        - Be careful with symlinks (they can escape the static directory)
        - Consider using Content-Security-Policy headers
        - Validate file extensions if serving user-uploaded content

    See Also:
        - RustStaticMiddleware: High-performance Rust-based static serving
        - HybridStaticMiddleware: Combines Rust and Python for optimal performance
    """

    def __init__(self, static_dir: str = "static", url_prefix: str = "/static"):
        self.static_dir = Path(static_dir)
        self._resolved_static_dir = self.static_dir.resolve()
        self.url_prefix = url_prefix.rstrip('/')
    
    def _matches_prefix(self, path: str) -> bool:
        if not self.url_prefix:
            return True
        return path == self.url_prefix or path.startswith(self.url_prefix + "/")

    async def __call__(self, request: Request, call_next: Callable[[Request], Awaitable[Any]]) -> Response:
        """Process request and serve static files if needed."""
        if self._matches_prefix(request.path):
            return await self._serve_static_file(request)
        
        return await call_next(request)
    
    async def _serve_static_file(self, request: Request) -> Response:
        """Serve a static file with strict path traversal protection."""
        # Remove URL prefix to get relative path and decode percent-encoding
        raw_relative = request.path[len(self.url_prefix):]
        relative_path = unquote(raw_relative).lstrip('/')
        
        # Security: reject null bytes, backslashes, and directory traversal segments
        if (
            not relative_path
            or "\x00" in relative_path
            or "\\" in relative_path
            or relative_path.startswith("/")
            or any(part == ".." for part in relative_path.split("/"))
        ):
            return Response("Forbidden", status=403)
        
        base_dir = self.static_dir.resolve()
        file_path = base_dir / relative_path
        
        # Check if file exists and strictly resides inside base_dir (blocks symlink & sibling dir escape)
        try:
            file_path = file_path.resolve()
            if not file_path.is_relative_to(base_dir):
                return Response("Forbidden", status=403)
            
            if not file_path.exists() or not file_path.is_file():
                return Response("Not Found", status=404)
        except (OSError, ValueError):
            return Response("Bad Request", status=400)
        
        # Determine content type
        content_type, _ = mimetypes.guess_type(str(file_path))
        if not content_type:
            content_type = 'application/octet-stream'
        
        # Serve zero-copy via RSGI FileResponse (inline, not forced attachment)
        headers = {
            'content-type': content_type,
            'cache-control': 'public, max-age=3600',
        }
        return FileResponse(file_path, headers=headers, as_attachment=False)