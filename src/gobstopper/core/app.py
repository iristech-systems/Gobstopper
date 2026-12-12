"""
Main Gobstopper application class
"""

import asyncio
import re
import uuid
import traceback
import inspect
import os
import msgspec
import mimetypes
import os
import sys
import traceback
import threading
from datetime import datetime
from urllib.parse import unquote
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Tuple, Any, Awaitable

# Helper to map Python-style <type:name> or <name> to Rust router format
# Old router used :name, new router uses <type:name> or <name>
# For backward compatibility, we keep the pattern but now just pass through
_PARAM_TO_NAME = re.compile(r"<(?:[^:>]+:)?([^>]+)>")

from ..log import log
from ..http.errors import (
    BodyValidationError,
    HTTPException,
    RequestTooLarge,
    UnsupportedMediaType,
)
from ..http.request import Request
from ..http.response import Response, JSONResponse, FileResponse, StreamResponse
from ..http.routing import RouteHandler

_JSON_ENCODER = msgspec.json.Encoder()
_JSON_HEADERS: list[tuple[str, str]] = [("content-type", "application/json")]
_HTML_HEADERS: list[tuple[str, str]] = [("content-type", "text/html; charset=utf-8")]
_RESPONSE_TYPES = (Response, FileResponse, StreamResponse)
from ..websocket.connection import WebSocket
from ..tasks.queue import TaskQueue, TaskPriority, should_run_background_workers
from ..middleware.static import StaticFileMiddleware
from .mixins import MiddlewareMixin, RouterMixin

from ..templates.engine import TemplateEngine, TemplateRenderError

# Type aliases (compatible with Python 3.10+)
Handler = Callable[..., Any]
ErrorHandler = Callable[[Request, Exception], Response]
RouteResult = tuple[Optional[RouteHandler], dict[str, str]]
Middleware = Callable[
    [Request, Callable[[Request], Awaitable[Any]]], Awaitable[Response]
]
MiddlewareTuple = tuple[Middleware, int]


_SENSITIVE_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
    "x-csrf-token",
})


def _redact_headers(headers: dict[str, str]) -> dict[str, str]:
    return {
        k: ("[REDACTED]" if k.lower() in _SENSITIVE_HEADERS else v)
        for k, v in headers.items()
    }


class _MountedScopeProxy:
    """Lightweight RSGI Scope proxy with a rewritten path for mounted sub-apps."""

    __slots__ = ("_scope", "path")

    def __init__(self, scope: Any, path: str):
        self._scope = scope
        self.path = path

    def __getattr__(self, name: str) -> Any:
        return getattr(self._scope, name)


class TaskSupervisor:
    """Small in-process task supervisor bound to a Gobstopper app."""

    def __init__(self, app: "Gobstopper"):
        self._app = app

    def spawn(
        self,
        coro_or_func: Callable[..., Any] | Awaitable[Any],
        *args,
        name: str | None = None,
    ) -> asyncio.Task:
        """Spawn and track a background task for graceful shutdown."""
        return self._app._spawn_supervised_task(coro_or_func, *args, name=name)


try:
    from gobstopper._core import Router

    RUST_ROUTER_AVAILABLE = True
except ImportError:
    RUST_ROUTER_AVAILABLE = False

try:
    from granian.rsgi import Scope, HTTPProtocol, WebsocketProtocol
except ImportError:
    from typing import TypedDict

    # Fallback types for development without Granian
    class Scope(TypedDict, total=True):
        proto: str
        method: str
        path: str
        query_string: str
        headers: Any

    class HTTPProtocol:
        async def __call__(self):
            pass

        def response_str(self, status, headers, body):
            pass

        def response_bytes(self, status, headers, body):
            pass

        def response_file(self, status, headers, file):
            pass

        def response_file_range(self, status, headers, file, start, end):
            pass

        def response_stream(self, status, headers):
            pass

    class WebsocketProtocol:
        async def accept(self):
            pass


# Try to import RSGIProtocolClosed from granian
try:
    from granian._granian import RSGIProtocolClosed
except ImportError:
    # Fallback if granian structure changes
    class RSGIProtocolClosed(Exception):
        """Fallback for RSGIProtocolClosed if import fails"""

        pass


class Gobstopper(MiddlewareMixin, RouterMixin):
    """High-performance async web framework for RSGI protocol.

    Gobstopper is a hybrid Python/Rust web framework built specifically for Granian's
    RSGI interface. It combines Flask-like developer experience with performance
    optimizations through optional Rust components.

    The framework automatically detects and uses Rust components when available,
    falling back gracefully to Python implementations. This hybrid architecture
    provides optimal performance while maintaining compatibility.

    Args:
        name: Application name, typically ``__name__`` of the calling module.
            Used for logging and debugging purposes.

    Attributes:
        name (str): Application identifier
        logger: Structured logger with request context and tracing support
        routes (List[RouteHandler]): Registered HTTP and WebSocket route handlers
        error_handlers (Dict[int, ErrorHandler]): HTTP status code to handler mapping
        middleware (List[MiddlewareTuple]): Middleware functions with priority ordering
        template_engine: Jinja2 or Rust template engine instance (None until initialized)
        task_queue (TaskQueue): Background task queue with DuckDB persistence
        rust_router_available (bool): Whether Rust routing components are available

    Examples:
        Basic application setup:

        >>> from gobstopper import Gobstopper, Request
        >>> app = Gobstopper(__name__)
        >>>
        >>> @app.get("/")
        >>> async def hello(request: Request):
        ...     return {"message": "Hello World"}

        With template engine:

        >>> app = Gobstopper(__name__)
        >>> app.init_templates("templates")
        >>>
        >>> @app.get("/page")
        >>> async def page(request: Request):
        ...     return await app.render_template("page.html", title="Gobstopper")

        Background task setup:

        >>> @app.task("send_email", category="notifications")
        >>> async def send_email(to: str, subject: str):
        ...     return {"status": "sent"}

    Note:
        Gobstopper uses RSGI protocol (not ASGI) and requires Granian server.
        Run with: ``granian --interface rsgi app:app``

    See Also:
        :meth:`init_templates`: Initialize template engine
        :meth:`add_middleware`: Add middleware functions
        :meth:`add_background_task`: Queue background tasks
    """

    def __init__(
        self,
        name: str = __name__,
        debug: bool = False,
        slash_policy: str = "strict",
        health_check: bool = True,
        config: Any = None,
        enable_dashboard: bool | None = None,
    ):
        super().__init__()
        self.name = name
        self.config: dict[str, Any] = {}
        self.app_config = None
        if config is not None:
            if isinstance(config, dict):
                self.config = dict(config)
                if "debug" in self.config and not debug:
                    debug = bool(self.config["debug"])
            else:
                self.app_config = config
                if hasattr(config, "debug") and not debug:
                    debug = bool(config.debug)
                if hasattr(config, "security"):
                    self.config["trust_forwarded_headers"] = getattr(
                        config.security, "trust_forwarded_headers", False
                    )
                    self.config["trusted_proxies"] = list(
                        getattr(config.security, "trusted_proxies", []) or []
                    )
                if hasattr(config, "validate") and getattr(config, "env", None) == "production":
                    issues = config.validate()
                    critical = [i for i in issues if i.startswith("CRITICAL:")]
                    if critical:
                        raise ValueError(
                            "Production configuration validation failed: " + "; ".join(critical)
                        )

        self.debug = debug
        self.logger = log
        self.routes: list[RouteHandler] = []
        self._all_routes: list[RouteHandler] = []
        self.error_handlers: dict[int, ErrorHandler] = {}
        self.before_request_handlers: list[Handler] = []
        self.after_request_handlers: list[Handler] = []
        self.middleware: list[MiddlewareTuple] = []
        self.template_context_processors: list[Callable[[], dict]] = []
        self._readiness_checks: list[tuple[str, Callable[[], Any], float]] = []
        # Registered blueprints
        self.blueprints: list[Any] = []

        # Routing policy
        self.slash_policy: str = slash_policy  # 'strict' | 'add_slash' | 'remove_slash'
        self._conflicts: list[dict[str, str]] = []

        # Initialize components
        self.template_engine = None
        self.task_queue = TaskQueue()
        self.eda_dispatcher = None
        self.eda_store = None
        self.eda_config = None
        self._eda_topics: list[str] = []
        self._eda_consumer_group = "default"
        self._eda_runner_task: asyncio.Task | None = None
        self._eda_lifecycle_registered = False

        # Metrics configuration (typically from CLI/env)
        self.metrics_enabled = os.getenv("GOBSTOPPER_METRICS_ENABLED", "0") == "1"
        try:
            self.metrics_port = int(os.getenv("GOBSTOPPER_METRICS_PORT", "9090"))
        except ValueError:
            self.metrics_port = 9090

        # Request body / JSON depth limits (cached from env at init; middleware may override per-request)
        self._default_max_body_bytes: int | None = None
        try:
            max_bytes_env = os.getenv(
                "GOBSTOPPER_JSON_MAX_BYTES", os.getenv("WOPR_JSON_MAX_BYTES")
            )
            if max_bytes_env:
                self._default_max_body_bytes = int(max_bytes_env)
        except ValueError:
            pass

        self._default_max_json_depth: int | None = None
        try:
            max_depth_env = os.getenv(
                "GOBSTOPPER_JSON_MAX_DEPTH", os.getenv("WOPR_JSON_MAX_DEPTH")
            )
            if max_depth_env:
                self._default_max_json_depth = int(max_depth_env)
        except ValueError:
            pass

        self.logger.info(
            f"📊 metrics_enabled: {self.metrics_enabled} (port {self.metrics_port})"
        )

        # Internal template engine for themed error pages
        _core_dir = Path(__file__).parent.resolve()
        _internal_templates_path = _core_dir.parent / "templates"
        self._error_template_engine = None

        try:
            self._error_template_engine = TemplateEngine(str(_internal_templates_path))
        except ImportError:
            self._error_template_engine = None
        except Exception as e:
            self.logger.debug(f"Internal error template engine unavailable: {e}")

        # Track startup state
        self._startup_complete = False
        self._startup_lock = asyncio.Lock()
        self._startup_via_granian = False

        # Graceful shutdown state
        self._accepting_requests = True
        self._inflight_requests = 0
        self._inflight_zero = asyncio.Event()
        self._inflight_zero.set()
        self._shutdown_started = False
        self._shutdown_lock = threading.Lock()
        self._shutdown_hooks: list[
            Callable[[], Any] | Callable[[], Awaitable[Any]]
        ] = []

        # Recurring / scheduled tasks (@app.repeat)
        self._scheduled_tasks: list[dict] = []
        self._running_scheduled: list[asyncio.Task] = []
        self._supervised_tasks: set[asyncio.Task] = set()
        self.tasks = TaskSupervisor(self)
        self.cache = None

        # Routing
        self.rust_router_available = RUST_ROUTER_AVAILABLE
        if self.rust_router_available:
            self.http_router = Router()
            self.websocket_router = Router()
            self._router_supports_params = hasattr(self.http_router, "get_with_params")
            self._router_supports_allowed_methods = hasattr(
                self.http_router, "allowed_methods"
            )
            self._rust_http_match = (
                self.http_router.get_with_params
                if self._router_supports_params
                else None
            )
            self.logger.info("🚀 Found Rust extensions, using high-performance router.")
        else:
            self.http_router = None
            self.websocket_router = None
            self._router_supports_params = False
            self._router_supports_allowed_methods = False
            self._rust_http_match = None
            self.logger.info("⚠️ Rust extensions not found, using Python-based router.")

        # Mounts (sub-apps)
        self.mounts: list[tuple[str, Any]] = []

        # Default error handlers
        self.error_handlers[404] = self._default_404_handler
        self.error_handlers[500] = self._default_500_handler

        # Mission Control Dashboard: opt-in in production (avoids loading pyecharts/psutil/aiohttp unless requested)
        self._dashboard_mounted = False
        should_mount_dashboard = (
            enable_dashboard
            if enable_dashboard is not None
            else (self.debug or bool(os.getenv("GOBSTOPPER_DASHBOARD_TOKEN")))
        )
        if should_mount_dashboard:
            self.enable_dashboard()

        # Mount health / readiness endpoints
        if health_check:
            try:
                from .health import health_bp

                self.register_blueprint(health_bp)
                self.logger.info("💚 Health endpoints available at /health and /ready")
            except ImportError as e:
                self.logger.warning(f"⚠️  Health endpoints skipped: {e}")

        # Wait, I can just define it here.
        if self.debug:

            @self.websocket("/_hot_reload")
            async def _hot_reload_ws(ws):
                await ws.accept()
                while True:
                    await asyncio.sleep(1)

        @self.on_startup
        def _log_conflicts():
            if self._conflicts:
                self.logger.warning("⚠️ Routing conflicts detected:")
                for c in self._conflicts:
                    self.logger.warning(
                        f" - {c['reason']}: existing={c['existing']} new={c['new']}"
                    )

    def enable_dashboard(self) -> bool:
        """Mount the Mission Control Dashboard blueprint at ``/_gobstopper``."""
        if self._dashboard_mounted:
            return True
        try:
            from .dashboard import dashboard

            self.register_blueprint(dashboard)
            self._dashboard_mounted = True
            self.logger.info("🍬 Mission Control Dashboard available at /_gobstopper")
            return True
        except ImportError as e:
            self.logger.warning(
                f"⚠️  Mission Control Dashboard skipped (install gobstopper[dashboard]): {e}"
            )
            return False

    def add_readiness_check(
        self,
        name: str,
        check: Callable[[], Any],
        *,
        timeout: float = 2.0,
    ) -> None:
        """Register an async or sync readiness probe executed by ``GET /ready``.

        A check passes if it returns truthy or ``None`` without raising.
        Returning ``False`` or raising an exception marks ``/ready`` as 503 degraded.
        """
        self._readiness_checks.append((name, check, float(timeout)))

    def init_templates(self, template_folder: str = "templates", **kwargs):
        """Initialize the Jinja2 template engine.

        Args:
            template_folder: Directory path containing template files.
            **kwargs: Options forwarded to :class:`TemplateEngine`:
                - auto_reload (bool): Watch templates for changes (default: True)
                - cache_size (int): Template cache size (default: 400)

        Raises:
            ImportError: If Jinja2 is not installed
            FileNotFoundError: If template_folder does not exist

        Examples:
            >>> app.init_templates("templates")
            >>> app.init_templates("templates", auto_reload=False, cache_size=1000)

        See Also:
            :meth:`render_template`: Render templates
            :meth:`context_processor`: Add global template context
        """
        self.template_engine = TemplateEngine(template_folder, **kwargs)
        self.template_engine.add_global("url_for", self.url_for)
        self.logger.info("📄 Initialized Jinja2 template engine")

    def task(self, name: str = None, category: str = "default"):
        """Decorator to register background task handlers with categorization.

        Registers async functions as background tasks that can be queued and executed
        asynchronously. Tasks are persisted to DuckDB, support retries, priority levels,
        and progress tracking. Tasks are organized by category for separate worker pools.

        Args:
            name: Task identifier (default: function name). Used when queuing tasks
                via :meth:`add_background_task`. Must be unique within category.
            category: Task category for worker pool isolation (default: "default").
                Tasks in different categories run in separate worker pools.
                Examples: "email", "data_processing", "notifications"

        Returns:
            Decorator function that registers the task handler.

        Examples:
            Basic task registration:

            >>> @app.task("send_email", category="notifications")
            >>> async def send_email(to: str, subject: str, body: str):
            ...     await email_client.send(to, subject, body)
            ...     return {"sent": True}

            Task with default name (uses function name):

            >>> @app.task(category="data")
            >>> async def process_upload(file_path: str):
            ...     data = await read_file(file_path)
            ...     result = await process_data(data)
            ...     return {"rows": len(result)}

            Task with progress tracking:

            >>> @app.task("import_data", category="imports")
            >>> async def import_large_dataset(source_url: str):
            ...     total = await get_row_count(source_url)
            ...     for i, batch in enumerate(fetch_batches(source_url)):
            ...         await process_batch(batch)
            ...         # Progress tracked automatically
            ...     return {"imported": total}

            Queuing registered tasks:

            >>> # In a request handler
            >>> task_id = await app.add_background_task(
            ...     "send_email",
            ...     category="notifications",
            ...     priority=TaskPriority.HIGH,
            ...     to="user@example.com",
            ...     subject="Welcome",
            ...     body="Hello!"
            ... )
            >>> return {"task_id": task_id}

        Note:
            - Tasks must be async functions
            - Task return values are stored and can be retrieved later
            - Failed tasks can be automatically retried based on max_retries
            - Tasks persist across application restarts (stored in DuckDB)
            - Each category needs worker processes started via :meth:`start_task_workers`

        See Also:
            :meth:`add_background_task`: Queue tasks for execution
            :meth:`start_task_workers`: Start worker pools for task categories
            :class:`gobstopper.tasks.queue.TaskQueue`: Task queue implementation
            :class:`gobstopper.tasks.queue.TaskPriority`: Priority levels (LOW, NORMAL, HIGH, URGENT)
        """

        def decorator(func: Handler) -> Handler:
            task_name = name or func.__name__
            self.task_queue.register_task(task_name, category)(func)
            return func

        return decorator

    def repeat(self, interval: float, name: str = None):
        """Decorator to register a recurring background task.

        The decorated async function will be called repeatedly with the given
        interval (in seconds) between invocations. Tasks start on the first
        request and are cancelled gracefully on shutdown.

        Args:
            interval: Seconds to wait between successive calls.
            name: Optional label used in log messages (defaults to function name).

        Example::

            @app.repeat(30)
            async def flush_cache():
                await cache.flush()

            @app.repeat(3600, name="hourly_sync")
            async def sync_data():
                await do_sync()
        """

        def decorator(func: Handler) -> Handler:
            self._scheduled_tasks.append(
                {
                    "func": func,
                    "interval": interval,
                    "name": name or func.__name__,
                }
            )
            return func

        return decorator

    def _spawn_supervised_task(
        self,
        coro_or_func: Callable[..., Any] | Awaitable[Any],
        *args,
        name: str | None = None,
    ) -> asyncio.Task:
        """Spawn and track an in-process async task."""
        if asyncio.iscoroutine(coro_or_func):
            coro = coro_or_func
        elif asyncio.iscoroutinefunction(coro_or_func):
            coro = coro_or_func(*args)
        else:

            async def _run_sync():
                return coro_or_func(*args)

            coro = _run_sync()

        task = asyncio.create_task(coro, name=name)
        self._supervised_tasks.add(task)

        def _cleanup(t: asyncio.Task):
            self._supervised_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                self.logger.exception("Supervised task failed", exc_info=exc)

        task.add_done_callback(_cleanup)
        return task

    def spawn_task(
        self,
        coro_or_func: Callable[..., Any] | Awaitable[Any],
        *args,
        name: str | None = None,
    ) -> asyncio.Task:
        """Public convenience API to spawn supervised in-process tasks."""
        return self._spawn_supervised_task(coro_or_func, *args, name=name)

    def before_request(self, func: Handler) -> Handler:
        """Register a before-request handler that runs before each HTTP request.

        Before-request handlers execute after middleware but before the route handler.
        They can perform request validation, inject request-scoped data, or short-circuit
        the request by returning a Response directly.

        Args:
            func: Callable accepting (request) and optionally returning Response.
                Can be sync or async. If it returns a Response, the route handler
                is skipped and that response is returned immediately.

        Returns:
            The handler function (for decorator chaining).

        Examples:
            Request logging:

            >>> @app.before_request
            >>> async def log_requests(request):
            ...     app.logger.info(f"Request: {request.method} {request.path}")
            ...     # No return - continues to handler

            Authentication check:

            >>> @app.before_request
            >>> async def require_auth(request):
            ...     if not request.headers.get('authorization'):
            ...         return Response("Unauthorized", status=401)
            ...     # Auth successful - continues to handler

            Inject request-scoped data:

            >>> @app.before_request
            >>> async def add_user_context(request):
            ...     token = request.headers.get('authorization')
            ...     request.user = await validate_and_get_user(token)

        Note:
            - Runs for every HTTP request (not WebSocket)
            - Multiple handlers run in registration order
            - First handler to return a Response short-circuits the chain
            - Exceptions propagate and trigger error handlers

        See Also:
            :meth:`after_request`: Post-processing hook
            :meth:`add_middleware`: Alternative for cross-cutting concerns
        """
        self.before_request_handlers.append(func)
        for route in self._all_routes:
            route._compiled_chain = None
        return func

    def after_request(self, func: Handler) -> Handler:
        """Register an after-request handler that runs after each HTTP request.

        After-request handlers execute after the route handler but before sending
        the response. They can modify responses, add headers, or perform logging.
        Must accept both request and response parameters.

        Args:
            func: Callable accepting (request, response) and optionally returning
                modified Response. Can be sync or async. If it returns a Response,
                that replaces the original. If it returns None, original is used.

        Returns:
            The handler function (for decorator chaining).

        Examples:
            Add response headers:

            >>> @app.after_request
            >>> async def add_headers(request, response):
            ...     response.headers['X-Processed-By'] = 'Gobstopper'
            ...     return response

            Response logging:

            >>> @app.after_request
            >>> async def log_response(request, response):
            ...     app.logger.info(f"Response: {response.status}")
            ...     # No return - original response used

            Security headers:

            >>> @app.after_request
            >>> def add_security_headers(request, response):
            ...     response.headers['X-Content-Type-Options'] = 'nosniff'
            ...     response.headers['X-Frame-Options'] = 'DENY'
            ...     return response

        Note:
            - Runs for every successful HTTP request (not WebSocket)
            - Multiple handlers run in registration order
            - Each handler receives the response from the previous handler
            - Does not run if an exception occurs (use error handlers instead)

        See Also:
            :meth:`before_request`: Pre-processing hook
            :meth:`error_handler`: Handle exceptions
        """
        self.after_request_handlers.append(func)
        for route in self._all_routes:
            route._compiled_chain = None
        return func

    def context_processor(self, func: Callable[[], dict]) -> Callable[[], dict]:
        """Register a template context processor for global template variables.

        Context processors provide variables that are automatically available in all
        rendered templates. They run before each template render and can inject
        dynamic global context like current user, configuration, or request data.

        Args:
            func: Callable returning a dictionary of template variables. Can be sync
                or async. The returned dict is merged into every template's context.
                Should be idempotent and fast.

        Returns:
            The processor function (for decorator chaining).

        Examples:
            Add global template variables:

            >>> @app.context_processor
            >>> def inject_globals():
            ...     return {
            ...         'app_name': 'Gobstopper',
            ...         'version': '1.0.0',
            ...         'current_year': 2025
            ...     }

            Inject current user:

            >>> @app.context_processor
            >>> async def inject_user():
            ...     # Access request context if available
            ...     return {'user': getattr(request, 'user', None)}

            Configuration values:

            >>> @app.context_processor
            >>> def inject_config():
            ...     return {
            ...         'debug': app.debug,
            ...         'site_name': os.getenv('SITE_NAME', 'Gobstopper App')
            ...     }

        Note:
            - Runs before every template render
            - Multiple processors are merged in registration order
            - Later processors can override earlier ones
            - Should be fast - runs on every template render
            - Only affects templates, not JSON responses

        See Also:
            :meth:`render_template`: Template rendering
            :meth:`init_templates`: Template engine initialization
            :meth:`template_filter`: Custom template filters
            :meth:`template_global`: Custom template globals
        """
        self.template_context_processors.append(func)
        return func

    def template_filter(self, name: str = None):
        """Decorator to register template filter

        Note: When using the Rust template engine, custom filters are not
        supported. In that case this becomes a no-op to avoid noisy warnings.
        """

        def decorator(func):
            if self.template_engine:
                filter_name = name or func.__name__
                # Skip registration for Rust engine (not supported)
                if getattr(self.template_engine, "using_rust", False):
                    return func
                self.template_engine.add_filter(filter_name, func)
            return func

        return decorator

    def template_global(self, name: str = None):
        """Decorator to register template global

        Note: When using the Rust template engine, custom globals are not
        supported. In that case this becomes a no-op to avoid noisy warnings.
        """

        def decorator(func):
            if self.template_engine:
                global_name = name or func.__name__
                # Skip registration for Rust engine (not supported)
                if getattr(self.template_engine, "using_rust", False):
                    return func
                self.template_engine.add_global(global_name, func)
            return func

        return decorator

    def error_handler(self, status_code: int):
        """Decorator to register custom error handlers for HTTP status codes.

        Registers handlers that customize error responses for specific HTTP status codes.
        Error handlers receive the request and exception, allowing for custom error pages,
        logging, or error tracking integration.

        Args:
            status_code: HTTP status code to handle (e.g., 404, 500, 403, 429).
                Common codes: 400 (Bad Request), 401 (Unauthorized), 403 (Forbidden),
                404 (Not Found), 500 (Internal Server Error).

        Returns:
            Decorator function that registers the error handler.

        Examples:
            Custom 404 page:

            >>> @app.error_handler(404)
            >>> async def not_found(request, error):
            ...     return await app.render_template(
            ...         "errors/404.html",
            ...         path=request.path
            ...     )

            Custom 500 with error tracking:

            >>> @app.error_handler(500)
            >>> async def server_error(request, error):
            ...     # Log to error tracking service
            ...     await error_tracker.capture(error, request)
            ...     return JSONResponse(
            ...         {"error": "Internal server error", "request_id": request.id},
            ...         status=500
            ...     )

            Rate limit exceeded:

            >>> @app.error_handler(429)
            >>> async def rate_limited(request, error):
            ...     return JSONResponse(
            ...         {"error": "Too many requests", "retry_after": 60},
            ...         status=429,
            ...         headers={"Retry-After": "60"}
            ...     )

            Unauthorized with custom message:

            >>> @app.error_handler(401)
            >>> async def unauthorized(request, error):
            ...     return JSONResponse(
            ...         {
            ...             "error": "Authentication required",
            ...             "login_url": "/auth/login"
            ...         },
            ...         status=401
            ...     )

        Note:
            - Default handlers for 404 and 500 use themed error pages
            - Error handlers run outside middleware chain
            - Exceptions in error handlers fall back to basic text responses
            - Error handlers can be sync or async

        See Also:
            :meth:`before_request`: Pre-request validation
            :class:`gobstopper.http.response.Response`: Response construction
            :class:`gobstopper.http.response.JSONResponse`: JSON error responses
        """

        def decorator(func: ErrorHandler) -> ErrorHandler:
            self.error_handlers[status_code] = func
            return func

        return decorator

    async def render_template(self, template_name: str, **context) -> Response:
        """Render template with context data and return HTTP response.

        Renders the specified template file with provided context variables,
        returning a properly formatted HTTP response.

        Args:
            template_name: Name of template file relative to template folder.
                Must include file extension (e.g., "page.html", "email.txt").
            **context: Template context variables passed to template.
                Variables become available in template as ``{{ variable_name }}``.

        Returns:
            Response: HTTP response with rendered HTML content.

        Raises:
            RuntimeError: If template engine not initialized with :meth:`init_templates`
            FileNotFoundError: If template file does not exist
            TemplateRenderError: If template rendering fails (syntax errors, missing variables)

        Examples:
            >>> @app.get("/")
            >>> async def index(request):
            ...     return await app.render_template("index.html", title="Home Page")

        See Also:
            :meth:`init_templates`: Initialize template system
            :meth:`context_processor`: Add global template context
        """
        if not self.template_engine:
            raise RuntimeError(
                "Template engine not initialized. Call init_templates() first."
            )

        # Apply context processors
        for processor in self.template_context_processors:
            if asyncio.iscoroutinefunction(processor):
                context.update(await processor() or {})
            else:
                context.update(processor() or {})

        html = await self.template_engine.render_template_async(
            template_name, **context
        )
        return Response(html, content_type="text/html")

    async def render_string(self, content: str, **context) -> Response:
        """Render template from string content with context data.

        Args:
            content: Template string content.
            **context: Template context variables.

        Returns:
            Response: HTTP response with rendered HTML content.
        """
        if not self.template_engine:
            raise RuntimeError(
                "Template engine not initialized. Call init_templates() first."
            )

        # Apply context processors
        for processor in self.template_context_processors:
            if asyncio.iscoroutinefunction(processor):
                context.update(await processor() or {})
            else:
                context.update(processor() or {})

        result = await self.template_engine.render_string_async(content, **context)
        return Response(result, content_type="text/html")

    async def add_background_task(
        self,
        name: str,
        category: str = "default",
        priority: TaskPriority = TaskPriority.NORMAL,
        max_retries: int = 0,
        run_at: datetime | None = None,
        delay_seconds: float | None = None,
        idempotency_key: str | None = None,
        *args,
        **kwargs,
    ) -> str:
        """Add a background task to the queue for asynchronous execution.

        Queues a registered task for execution by worker processes. Tasks are persisted
        to DuckDB immediately and executed based on priority and worker availability.
        Returns a task ID for tracking progress and retrieving results.

        Args:
            name: Name of the registered task (as specified in :meth:`task` decorator).
            category: Task category (default: "default"). Must match task registration.
                Category determines which worker pool executes the task.
            priority: Execution priority (default: TaskPriority.NORMAL).
                Options: TaskPriority.LOW, NORMAL, HIGH, URGENT.
                Higher priority tasks execute before lower priority.
            max_retries: Maximum retry attempts on failure (default: 0).
                Task will be retried up to this many times if it raises an exception.
            *args: Positional arguments passed to task handler.
            **kwargs: Keyword arguments passed to task handler.

        Returns:
            Task ID (UUID string) for tracking and result retrieval.

        Raises:
            KeyError: If task name is not registered in the specified category.
            Exception: If task queueing fails (database error, etc.).

        Examples:
            Queue a simple task:

            >>> task_id = await app.add_background_task(
            ...     "send_email",
            ...     to="user@example.com",
            ...     subject="Welcome",
            ...     body="Hello!"
            ... )
            >>> return {"task_id": task_id}

            High-priority task with retries:

            >>> task_id = await app.add_background_task(
            ...     "process_payment",
            ...     category="payments",
            ...     priority=TaskPriority.HIGH,
            ...     max_retries=3,
            ...     payment_id=123,
            ...     amount=99.99
            ... )

            Urgent task (process immediately):

            >>> task_id = await app.add_background_task(
            ...     "send_alert",
            ...     category="notifications",
            ...     priority=TaskPriority.URGENT,
            ...     message="System alert",
            ...     recipients=["admin@example.com"]
            ... )

            Track task status:

            >>> # In route handler
            >>> task_id = await app.add_background_task("long_process", data=data)
            >>> # Later, check status
            >>> task_info = await app.task_queue.get_task(task_id)
            >>> return {
            ...     "status": task_info.status,
            ...     "progress": task_info.progress,
            ...     "result": task_info.result
            ... }

        Note:
            - Tasks execute asynchronously in separate worker processes
            - Task parameters are serialized to JSON (must be JSON-serializable)
            - Workers must be started via :meth:`start_task_workers` for execution
            - Task status can be queried using the returned task_id
            - Failed tasks remain in database for inspection

        See Also:
            :meth:`task`: Register task handlers
            :meth:`start_task_workers`: Start worker pools
            :class:`gobstopper.tasks.queue.TaskPriority`: Priority levels
            :class:`gobstopper.tasks.queue.TaskQueue`: Task queue operations
        """
        return await self.task_queue.add_task(
            name,
            category,
            priority,
            max_retries,
            *args,
            run_at=run_at,
            delay_seconds=delay_seconds,
            idempotency_key=idempotency_key,
            **kwargs,
        )

    async def start_task_workers(
        self,
        category: str = "default",
        worker_count: int = 1,
        skip_worker_check: bool = False,
    ):
        """Start background worker processes for task execution.

        Launches worker processes that poll for and execute queued tasks in the specified
        category. Workers run continuously until application shutdown. Multiple workers
        can process tasks concurrently within the same category.

        Args:
            category: Task category to process (default: "default"). Workers only
                execute tasks queued in this category. Must match category used
                in :meth:`task` decorator and :meth:`add_background_task`.
            worker_count: Number of concurrent workers to start (default: 1).
                More workers enable parallel task processing. Consider CPU-bound
                vs I/O-bound tasks when sizing worker pools.

        Examples:
            Start default workers:

            >>> # In startup handler
            >>> @app.on_startup
            >>> async def start_workers():
            ...     await app.start_task_workers("default", worker_count=4)

            Multiple categories with different worker counts:

            >>> @app.on_startup
            >>> async def start_all_workers():
            ...     # I/O-bound tasks (email, API calls)
            ...     await app.start_task_workers("notifications", worker_count=10)
            ...     # CPU-bound tasks (image processing)
            ...     await app.start_task_workers("processing", worker_count=2)
            ...     # Critical tasks
            ...     await app.start_task_workers("payments", worker_count=4)

            Single worker for sequential processing:

            >>> @app.on_startup
            >>> async def start_sequential_worker():
            ...     # Process tasks one at a time
            ...     await app.start_task_workers("imports", worker_count=1)

        Note:
            - Workers run as background asyncio tasks
            - Each worker polls the database for pending tasks
            - Workers respect task priority (URGENT > HIGH > NORMAL > LOW)
            - Workers automatically retry failed tasks based on max_retries
            - Workers shut down gracefully on application shutdown
            - This should be called in :meth:`on_startup` handlers

        See Also:
            :meth:`task`: Register task handlers
            :meth:`add_background_task`: Queue tasks
            :meth:`on_startup`: Application startup hooks
        """
        await self.task_queue.start_workers(
            category,
            worker_count,
            skip_worker_check=skip_worker_check,
        )

    def init_eda(
        self,
        *,
        topics: list[str],
        consumer_group: str = "default",
        dispatcher=None,
        store=None,
        config=None,
        autostart: bool = True,
    ):
        """Initialize EDA dispatcher/store and optionally bind lifecycle hooks."""
        from ..eda import EDAConfig, EventDispatcher, InMemoryEventStore

        self.eda_store = store or self.eda_store or InMemoryEventStore()
        self.eda_config = config or self.eda_config or EDAConfig()
        self.eda_dispatcher = (
            dispatcher
            or self.eda_dispatcher
            or EventDispatcher(self.eda_store, config=self.eda_config)
        )
        self._eda_topics = list(topics)
        self._eda_consumer_group = consumer_group

        if autostart and not self._eda_lifecycle_registered:

            @self.on_startup_primary
            async def _start_eda_dispatcher_on_primary():
                await self.start_eda_dispatcher()

            @self.on_shutdown
            async def _stop_eda_dispatcher_on_shutdown():
                await self.stop_eda_dispatcher()

            self._eda_lifecycle_registered = True

        return self.eda_dispatcher

    def init_eda_from_env(
        self,
        *,
        topics: list[str],
        consumer_group: str = "default",
        autostart: bool = True,
    ):
        """Initialize EDA from environment defaults for zero-config bootstrapping."""
        from ..eda import EDAConfig, EDAMode, SurrealEventStore

        def _env_int(name: str, default: int) -> int:
            try:
                return int(os.getenv(name, str(default)))
            except Exception:
                return default

        def _env_float(name: str, default: float) -> float:
            try:
                return float(os.getenv(name, str(default)))
            except Exception:
                return default

        mode_raw = os.getenv("EDA_MODE", "embedded").strip().lower()
        try:
            mode = EDAMode(mode_raw)
        except Exception:
            mode = EDAMode.EMBEDDED

        surreal_url = os.getenv("GOBSTOPPER_SURREAL_URL", "surrealkv://.gobstopper/eda")
        config = EDAConfig(
            mode=mode,
            store=os.getenv("EDA_STORE", "surreal"),
            broker=os.getenv("EDA_BROKER", "none"),
            surreal_url=surreal_url,
            lease_seconds=_env_int("EDA_LEASE_SECONDS", 30),
            poll_interval_seconds=_env_float("EDA_POLL_INTERVAL_SECONDS", 0.2),
            idle_sleep_seconds=_env_float("EDA_IDLE_SLEEP_SECONDS", 0.1),
        )

        store = SurrealEventStore(
            url=surreal_url,
            namespace=os.getenv("GOBSTOPPER_SURREAL_NAMESPACE", "gobstopper"),
            database=os.getenv("GOBSTOPPER_SURREAL_DATABASE", "eda"),
            table=os.getenv("GOBSTOPPER_EDA_TABLE", "gob_events"),
        )

        return self.init_eda(
            topics=topics,
            consumer_group=consumer_group,
            store=store,
            config=config,
            autostart=autostart,
        )

    def init_cache_from_env(self):
        """Initialize cache facade from environment configuration."""
        from ..cache import cache_from_env

        self.cache = cache_from_env()
        return self.cache

    async def start_eda_dispatcher(self) -> None:
        """Start EDA dispatcher run loop if configured and not already running."""
        if self.eda_dispatcher is None or not self._eda_topics:
            return

        if self._eda_runner_task is not None and not self._eda_runner_task.done():
            return

        self._eda_runner_task = self.tasks.spawn(
            self.eda_dispatcher.run_forever,
            self._eda_topics,
            self._eda_consumer_group,
            name="gobstopper-eda-dispatcher",
        )

    async def stop_eda_dispatcher(self) -> None:
        """Stop EDA dispatcher run loop and wait for shutdown."""
        if self.eda_dispatcher is not None:
            await self.eda_dispatcher.stop()

        if self._eda_runner_task is not None:
            self._eda_runner_task.cancel()
            await asyncio.gather(self._eda_runner_task, return_exceptions=True)
            self._eda_runner_task = None

        if self.eda_store is not None and hasattr(self.eda_store, "close"):
            try:
                maybe_close = self.eda_store.close()
                if asyncio.iscoroutine(maybe_close):
                    await maybe_close
            except Exception:
                self.logger.exception("Error closing EDA store")

    async def _ensure_startup_complete(self):
        """Ensure startup tasks are completed.

        Executes registered startup handlers with thread-safe locking.
        Uses double-checked locking pattern to avoid unnecessary lock acquisition.
        If startup fails, the completion flag is not set, allowing retry on next request.

        Note:
            - Called automatically by Granian via :meth:`__rsgi_init__`
            - Called by :meth:`_handle_http` as a compatibility fallback
            - Startup handlers registered via :meth:`on_startup` run here
            - Protected by asyncio.Lock for concurrent request safety
            - Failures are logged but startup can be retried
            - Runs only once successfully per application instance
        """
        if self._startup_complete:
            return

        async with self._startup_lock:
            if self._startup_complete:  # Double-check after acquiring lock
                return

            try:
                # Call any registered startup handlers
                if hasattr(self, "_startup_handlers"):
                    for handler in self._startup_handlers:
                        if asyncio.iscoroutinefunction(handler):
                            await handler()
                        else:
                            handler()

                # Launch recurring scheduled tasks
                for task_def in self._scheduled_tasks:
                    t = asyncio.create_task(
                        self._run_scheduled(
                            task_def["func"], task_def["interval"], task_def["name"]
                        )
                    )
                    self._running_scheduled.append(t)

                self._startup_complete = True
                self.logger.debug("Application startup completed")

            except Exception as e:
                self.logger.error(
                    f"Error during application startup: {e}", exc_info=True
                )
                # Don't mark as complete so it will be retried

    async def _run_scheduled(self, func, interval: float, name: str):
        """Internal loop that calls *func* every *interval* seconds."""
        self.logger.info(f"⏱️  Scheduled task '{name}' started (interval={interval}s)")
        while True:
            try:
                await func()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception(f"Error in scheduled task '{name}'")
            await asyncio.sleep(interval)

    def on_startup(self, func):
        """Decorator to register startup handlers that run once per worker.

        Registers functions to execute during application initialization. Startup handlers
        run during Granian worker initialization (not at module import time), allowing for async
        resource initialization like database connections, cache warming, or worker startup.

        Args:
            func: Callable to run at startup. Can be sync or async.
                Should handle its own exceptions or allow them to propagate
                to prevent startup completion.

        Returns:
            The handler function (for decorator chaining).

        Examples:
            Initialize database connection:

            >>> @app.on_startup
            >>> async def init_database():
            ...     app.db = await create_db_pool(DATABASE_URL)
            ...     app.logger.info("Database connected")

            Start background workers:

            >>> @app.on_startup
            >>> async def start_workers():
            ...     await app.start_task_workers("default", worker_count=4)
            ...     await app.start_task_workers("email", worker_count=2)

            Warm up caches:

            >>> @app.on_startup
            >>> async def warm_cache():
            ...     app.config = await load_config()
            ...     app.cache = await init_redis_cache()

            Load ML models:

            >>> @app.on_startup
            >>> def load_models():
            ...     app.ml_model = load_pretrained_model("model.pkl")
            ...     app.logger.info("Model loaded")

        Note:
            - Handlers run once during worker init, not at import time
            - Multiple handlers run in registration order
            - Startup is protected by asyncio.Lock for thread safety
            - Exceptions prevent startup completion and will be retried
            - All handlers must complete before requests are processed

        See Also:
            :meth:`on_shutdown`: Cleanup handlers
            :meth:`start_task_workers`: Starting background workers
        """
        if not hasattr(self, "_startup_handlers"):
            self._startup_handlers = []
        self._startup_handlers.append(func)
        return func

    def on_startup_primary(self, func):
        """Register a startup hook that runs only in the primary worker.

        Uses ``should_run_background_workers()`` for worker selection semantics.
        """

        @self.on_startup
        async def _primary_wrapper():
            if not should_run_background_workers():
                self.logger.info(
                    "Skipping on_startup_primary hook '{}' in non-primary worker",
                    getattr(func, "__name__", repr(func)),
                )
                return

            if asyncio.iscoroutinefunction(func):
                await func()
            else:
                func()

        return func

    def on_shutdown(self, func):
        """Decorator to register shutdown handlers for graceful cleanup.

        Registers functions to execute during application shutdown. Shutdown handlers
        run after the application stops accepting new requests and in-flight requests
        complete, allowing for resource cleanup like closing database connections,
        flushing caches, or stopping background workers.

        Args:
            func: Callable to run at shutdown. Can be sync or async.
                Exceptions are logged but do not prevent other shutdown handlers
                from running.

        Returns:
            The handler function (for decorator chaining).

        Examples:
            Close database connections:

            >>> @app.on_shutdown
            >>> async def close_database():
            ...     await app.db.close()
            ...     app.logger.info("Database connection closed")

            Flush caches and save state:

            >>> @app.on_shutdown
            >>> async def save_state():
            ...     await app.cache.flush()
            ...     await save_application_state()
            ...     app.logger.info("State saved")

            Stop external services:

            >>> @app.on_shutdown
            >>> async def stop_services():
            ...     await app.websocket_manager.close_all()
            ...     await app.metrics_client.close()

            Cleanup temporary files:

            >>> @app.on_shutdown
            >>> def cleanup_temp_files():
            ...     import shutil
            ...     shutil.rmtree("/tmp/app_uploads", ignore_errors=True)

        Note:
            - Handlers run after server stops accepting new requests
            - In-flight requests are allowed to complete (with timeout)
            - Multiple handlers run in registration order
            - Exceptions in handlers are logged but don't stop other handlers
            - Task queue shutdown happens automatically after custom handlers
            - Default shutdown timeout is 10 seconds (configurable via GOBSTOPPER_SHUTDOWN_TIMEOUT; legacy WOPR_SHUTDOWN_TIMEOUT supported)

        See Also:
            :meth:`on_startup`: Initialization handlers
            :meth:`shutdown`: Programmatic shutdown trigger
        """
        self._shutdown_hooks.append(func)
        return func

    def _find_route(
        self, path: str, method: str, is_websocket: bool = False
    ) -> RouteResult:
        """Find matching route and extract path parameters.

        Internal route matching method that searches registered routes for a match
        and extracts typed path parameters. Uses Rust router if available for O(1)
        static route lookup, otherwise falls back to Python linear search with regex.

        Args:
            path: Request path to match (e.g., "/users/123").
            method: HTTP method (e.g., "GET", "POST") or "WEBSOCKET".
            is_websocket: Whether to search WebSocket routes (default: False).

        Returns:
            Tuple of (RouteHandler, params_dict) where params_dict contains
            extracted and type-converted path parameters. Returns (None, {})
            if no match found.

        Note:
            - Rust router provides O(1) lookup for static routes
            - Path parameter type conversion is automatic (int, uuid, date, etc.)
            - Conversion errors are flagged with '__conversion_error__' key
            - Python fallback uses linear search with regex matching
        """
        if self.rust_router_available:
            if is_websocket:
                router = self.websocket_router
                if self._router_supports_params:
                    match = router.get_with_params(path, "WEBSOCKET")
                else:
                    match = router.get(path)
            else:
                router = self.http_router
                if self._router_supports_params:
                    match = router.get_with_params(path, method.upper())
                else:
                    match = router.get(f"{method.upper()}{path}")

            if match:
                handler, raw_params = match
                # Enforce exact trailing slash semantics (root "/" always matches "/")
                if not is_websocket and path != "/":
                    pat_has_slash = handler.pattern.endswith("/") and handler.pattern != "/"
                    req_has_slash = path.endswith("/")
                    if pat_has_slash != req_has_slash:
                        return None, {}
                # Apply converters based on handler's compiled param specs
                if not raw_params:
                    return handler, {}
                typed: dict[str, Any] = {}
                try:
                    for name, conv in handler._compiled_param_specs:
                        if name in raw_params:
                            val = unquote(raw_params[name]) if "%" in raw_params[name] else raw_params[name]
                            typed[name] = conv(val) if conv else val
                    return handler, typed
                except Exception:
                    return handler, {"__conversion_error__": True}
            return None, {}

        # Fallback to original python implementation
        for route in self.routes:
            if route.is_websocket == is_websocket:
                params = route.match(path, method)
                if params is not None:
                    return route, params
        return None, {}

    async def _apply_middleware(
        self,
        request: Request,
        stack: list[MiddlewareTuple],
        final_handler: Callable[[Request], Any],
    ) -> Response:
        """Compose and execute middleware chain around final handler.

        Builds and executes a middleware chain by wrapping the final handler with
        each middleware function in reverse order (inner to outer). This creates
        an onion-like structure where outer middleware calls inner middleware.

        Args:
            request: HTTP request being processed.
            stack: List of (middleware, priority) tuples ordered outer→inner.
                Outer middleware executes first and has higher priority.
            final_handler: The innermost handler (route handler + hooks).

        Returns:
            Response from either middleware (short-circuit) or final handler.

        Note:
            - Middleware stack is built in reverse (inner→outer)
            - Each middleware can call next_handler or return directly
            - Supports both sync and async middleware transparently
            - Middleware can inspect/modify requests and responses
        """
        handler: Callable[[Request], Any] = final_handler

        # Build middleware chain inner→outer (reverse apply)
        for middleware_func, _ in reversed(stack):

            def make_next_handler(
                mw: Middleware, next_h: Callable[[Request], Any]
            ) -> Callable[[Request], Any]:
                async def created(req: Request) -> Any:
                    result = mw(req, next_h)
                    if inspect.isawaitable(result):
                        return await result
                    return result

                return created

            handler = make_next_handler(middleware_func, handler)
        # Execute chain (handler is always async wrapper)
        result = await handler(request)
        return result

    async def _default_404_handler(
        self, request: Request, error: Exception
    ) -> Response:
        """Default 404 handler that renders a themed error page.

        Internal error handler for 404 Not Found responses. Renders a professional
        themed error page using the framework's internal template engine. Shows
        request details in debug mode.

        Args:
            request: The HTTP request that resulted in 404.
            error: Exception that triggered the 404 (typically generic "Not Found").

        Returns:
            Response with 404 status and HTML error page.

        Note:
            - Uses internal template engine (separate from app templates)
            - Shows request path, ID, and traceback if debug=True
            - Can be overridden by registering custom handler via :meth:`error_handler`
        """
        # Use themed error page if template engine is available, otherwise plain text
        if self._error_template_engine:
            context = {
                "status_code": 404,
                "error_title": "Resource Not Found",
                "error_description": f"The resource at path '{request.path}' could not be found.",
                "debug": self.debug,
                "request_id": getattr(request, "id", "N/A"),
                "request_path": request.path,
                "request_method": request.method,
                "request": request,
                "traceback": None,
            }
            body = await self._error_template_engine.render_template_async(
                "gobstopper_error.html", **context
            )
            return Response(body, status=404, content_type="text/html")
        else:
            # Fallback to plain text if no template engine available
            body = f"404 Not Found\n\nThe resource at path '{request.path}' could not be found."
            return Response(body, status=404, content_type="text/plain")

    async def _default_500_handler(
        self, request: Request, error: Exception
    ) -> Response:
        """Default 500 handler that renders a themed error page with traceback.

        Internal error handler for 500 Internal Server Error responses. Renders
        a professional themed error page with full traceback information when
        debug mode is enabled. Provides request context for error investigation.

        Args:
            request: The HTTP request that caused the error.
            error: The exception that was raised during request processing.

        Returns:
            Response with 500 status and HTML error page including traceback.

        Note:
            - Traceback shown only when app.debug=True
            - Uses internal template engine (separate from app templates)
            - Shows request ID for error correlation
            - Can be overridden by registering custom handler via :meth:`error_handler`
            - In production, hides sensitive traceback details
        """
        # Use themed error page if template engine is available, otherwise plain text
        tb_str = traceback.format_exc()

        if self._error_template_engine:
            context = {
                "status_code": 500,
                "error_title": "Internal System Error",
                "error_description": "An unexpected error occurred. The system has logged the incident.",
                "debug": self.debug,
                "request_id": getattr(request, "id", "N/A"),
                "request_path": request.path,
                "request_method": request.method,
                "request": request,
                "traceback": tb_str,
            }
            body = await self._error_template_engine.render_template_async(
                "gobstopper_error.html", **context
            )
            return Response(body, status=500, content_type="text/html")
        else:
            # Fallback to plain text if no template engine available
            body = "500 Internal Server Error\n\nAn unexpected error occurred."
            if self.debug:
                body += f"\n\n{tb_str}"
            return Response(body, status=500, content_type="text/plain")

    def _problem(self, detail: str, status: int) -> Response:
        """Create a standardized problem+json response (internal helper).

        Internal method that creates RFC 7807 Problem Details responses. This
        is a convenience wrapper that delegates to the public problem() function.

        Args:
            detail: Human-readable error description.
            status: HTTP status code.

        Returns:
            JSONResponse with application/problem+json content type.

        Note:
            Deprecated: This is an internal helper. Application code should use
            :func:`gobstopper.http.problem.problem` directly for RFC 7807 responses.

        See Also:
            :func:`gobstopper.http.problem.problem`: Public RFC 7807 problem response creator
        """
        from ..http.problem import problem as _p

        return _p(detail, status)

    def _handle_route_exception(
        self, req: Request, exc: Exception
    ) -> Response | Awaitable[Response] | None:
        """Map known framework HTTP exceptions to responses; return None to re-raise."""
        if isinstance(exc, HTTPException):
            if exc.response:
                return exc.response
            if exc.status in self.error_handlers:
                eh = self.error_handlers[exc.status]
                return eh(req, exc)
            return JSONResponse(
                {"error": exc.description or f"HTTP {exc.status}"},
                status=exc.status,
            )
        if isinstance(exc, UnsupportedMediaType):
            return self._problem(str(exc) or "Unsupported Media Type", 415)
        if isinstance(exc, BodyValidationError):
            payload: dict[str, Any] = {"detail": "Validation Failed"}
            if getattr(exc, "message", None):
                payload["message"] = exc.message
            if getattr(exc, "errors", None):
                payload["errors"] = exc.errors
            resp = JSONResponse(payload, status=422)
            resp.headers["content-type"] = "application/problem+json"
            return resp
        if isinstance(exc, RequestTooLarge):
            return self._problem("Request body too large", 413)
        if self.debug and "text/html" in req.headers.get("accept", ""):
            from .prism import PrismErrorPage

            return Response(
                PrismErrorPage(req, exc),
                status=500,
                content_type="text/html",
            )
        return None

    async def _handle_unhandled_http_error(
        self, scope: Scope, request: Request, protocol: HTTPProtocol, e: Exception
    ) -> None:
        if self.debug:
            print("!!! UNHANDLED EXCEPTION !!!", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)

        with self.logger.contextualize(request_id=request.id):
            self.logger.exception(
                "Unhandled exception during HTTP request processing",
                extra={
                    "request_path": scope.path,
                    "request_method": scope.method,
                    "request_headers": _redact_headers(dict(request.headers.items())),
                    "client_ip": request.client_ip,
                    "exception_type": type(e).__name__,
                },
            )
        try:
            handler = self.error_handlers.get(500, self._default_500_handler)
            response = (
                await handler(request, e)
                if asyncio.iscoroutinefunction(handler)
                else handler(request, e)
            )
            await self._send_response(protocol, response, request=request)
        except Exception as inner_e:
            self.logger.exception(
                "Critical error in 500 error handler",
                extra={"original_exception": str(e)},
            )
            body = (
                f"Internal Server Error: {inner_e}"
                if self.debug
                else "Internal Server Error"
            )
            protocol.response_str(500, [], body)

    @staticmethod
    def _coerce_scalar(raw: str, target_type: Any) -> Any:
        import datetime as _dt
        import enum as _enum
        import types as _types
        import typing as _typing
        import uuid as _uuid

        origin = _typing.get_origin(target_type)
        if origin in (_typing.Union, _types.UnionType):
            non_null = [a for a in _typing.get_args(target_type) if a is not type(None)]
            if len(non_null) == 1:
                target_type = non_null[0]
                origin = _typing.get_origin(target_type)

        if target_type is str or target_type is Any:
            return raw
        if target_type is bool:
            low = raw.strip().lower()
            if low in ("1", "true", "yes", "on"):
                return True
            if low in ("0", "false", "no", "off"):
                return False
            raise ValueError(f"invalid boolean value {raw!r}")
        if target_type is int:
            return int(raw)
        if target_type is float:
            return float(raw)
        if target_type is _uuid.UUID:
            return _uuid.UUID(raw)
        if target_type is _dt.date:
            return _dt.date.fromisoformat(raw)
        if target_type is _dt.datetime:
            return _dt.datetime.fromisoformat(raw)
        if isinstance(target_type, type) and issubclass(target_type, _enum.Enum):
            return target_type(raw)
        return raw

    def _resolve_typed_params(
        self,
        req: Request,
        typed_params: tuple[tuple[str, Any, Any, bool, Any], ...],
        kwargs: dict[str, Any],
    ) -> None:
        import typing as _typing

        errors: list[dict[str, Any]] = []
        for param_name, desc, base_type, has_default, default_val in typed_params:
            loc = desc.in_
            wire_name = desc.alias or param_name
            if loc == "path":
                val = kwargs.get(param_name)
                try:
                    desc.validate_value(val, param_name)
                except ValueError as exc:
                    errors.append({"loc": ["path", wire_name], "msg": str(exc)})
                continue

            raw_values: list[str] | None = None
            raw_single: str | None = None
            if loc == "query":
                raw_values = req.args.get(wire_name)
                raw_single = raw_values[0] if raw_values else None
            elif loc == "header":
                raw_single = req.headers.get(wire_name.lower())
            elif loc == "cookie":
                raw_single = req.cookies.get(wire_name)

            if raw_single is None:
                is_req = desc.required if desc.required is not None else not has_default
                if is_req:
                    errors.append(
                        {
                            "loc": [loc, wire_name],
                            "msg": f"Missing required {loc} parameter '{wire_name}'",
                        }
                    )
                elif has_default:
                    kwargs[param_name] = default_val
                else:
                    kwargs[param_name] = None
                continue

            origin = _typing.get_origin(base_type)
            try:
                if origin in (list, set, tuple) and loc == "query" and raw_values is not None:
                    elem_t = (_typing.get_args(base_type) or (str,))[0]
                    coerced_list = [self._coerce_scalar(v, elem_t) for v in raw_values]
                    coerced: Any = (
                        set(coerced_list)
                        if origin is set
                        else tuple(coerced_list)
                        if origin is tuple
                        else coerced_list
                    )
                else:
                    coerced = self._coerce_scalar(raw_single, base_type)
                desc.validate_value(coerced, wire_name)
                kwargs[param_name] = coerced
            except Exception as exc:
                errors.append({"loc": [loc, wire_name], "msg": str(exc)})

        if errors:
            raise BodyValidationError("Parameter validation failed", errors=errors)

    def _compile_route_chain(self, route: RouteHandler) -> Callable:
        """Compile middleware + hook + handler dispatch ONCE per route."""
        stack = route._cached_middleware_stack
        if stack is None:
            stack = self._precompute_middleware_chain(route)

        handler_fn = route.handler
        is_async = route.is_async
        coercers = route._param_coercers
        body_param = route._body_param
        typed_params = route._typed_params
        has_before = bool(self.before_request_handlers)
        has_after = bool(self.after_request_handlers)
        before_handlers = tuple(
            (h, asyncio.iscoroutinefunction(h)) for h in self.before_request_handlers
        )
        after_handlers = tuple(
            (h, asyncio.iscoroutinefunction(h)) for h in self.after_request_handlers
        )

        # Ultra-fast direct path: no middleware, no hooks, no typed params
        if not stack and not has_before and not has_after:
            if is_async and not coercers and body_param is None and not typed_params:
                has_path_params = bool(route.path_params)

                async def _fast_direct(req: Request, proto: HTTPProtocol) -> None:
                    self._inflight_requests += 1
                    try:
                        try:
                            if has_path_params:
                                resp = await handler_fn(req, **req.view_args)
                            else:
                                resp = await handler_fn(req)
                        except RSGIProtocolClosed:
                            return
                        except Exception as exc:
                            mapped = self._handle_route_exception(req, exc)
                            if mapped is None:
                                await self._handle_unhandled_http_error(req.scope, req, proto, exc)
                                return
                            resp = await mapped if inspect.isawaitable(mapped) else mapped

                        rtype = type(resp)
                        if rtype is dict or rtype is list:
                            if req._id is None:
                                proto.response_bytes(200, _JSON_HEADERS, _JSON_ENCODER.encode(resp))
                            else:
                                proto.response_bytes(
                                    200,
                                    [("content-type", "application/json"), ("x-request-id", req._id)],
                                    _JSON_ENCODER.encode(resp),
                                )
                        elif rtype is str:
                            if req._id is None:
                                proto.response_str(200, _HTML_HEADERS, resp)
                            else:
                                proto.response_str(
                                    200,
                                    [("content-type", "text/html; charset=utf-8"), ("x-request-id", req._id)],
                                    resp,
                                )
                        elif rtype is Response or rtype is JSONResponse:
                            if req._id is not None:
                                resp.headers["x-request-id"] = req._id
                            if type(resp.body) is str:
                                proto.response_str(resp.status, resp.to_rsgi_headers(), resp.body)
                            else:
                                proto.response_bytes(resp.status, resp.to_rsgi_headers(), resp.body)
                        elif isinstance(resp, _RESPONSE_TYPES):
                            if req._id is not None and hasattr(resp, "headers"):
                                resp.headers["x-request-id"] = req._id
                            await self._send_response(proto, resp, request=req)
                        else:
                            proto.response_str(200, _HTML_HEADERS, str(resp))
                    except RSGIProtocolClosed:
                        return
                    except Exception as exc:
                        await self._handle_unhandled_http_error(req.scope, req, proto, exc)
                    finally:
                        self._inflight_requests -= 1
                        if self._shutdown_started and self._inflight_requests <= 0:
                            self._inflight_zero.set()

                route._compiled_chain = _fast_direct
                return _fast_direct

            async def _direct_general(req: Request, proto: HTTPProtocol) -> None:
                self._inflight_requests += 1
                try:
                    kwargs = dict(req.view_args) if req.view_args else {}
                    error_response: Response | None = None

                    if coercers and kwargs:
                        for name, coerce_fn in coercers:
                            val = kwargs.get(name)
                            if type(val) is str:
                                try:
                                    kwargs[name] = coerce_fn(val)
                                except Exception:
                                    error_response = self._problem(
                                        f"Invalid value for path parameter '{name}'", 400
                                    )
                                    break

                    if error_response is None and typed_params:
                        try:
                            self._resolve_typed_params(req, typed_params, kwargs)
                        except Exception as exc:
                            mapped = self._handle_route_exception(req, exc)
                            if mapped is None:
                                await self._handle_unhandled_http_error(req.scope, req, proto, exc)
                                return
                            error_response = (
                                await mapped if inspect.isawaitable(mapped) else mapped
                            )

                    if error_response is None and body_param is not None:
                        bname, bmodel = body_param
                        if bname not in kwargs:
                            try:
                                kwargs[bname] = await req.json(model=bmodel)
                            except Exception as exc:
                                mapped = self._handle_route_exception(req, exc)
                                if mapped is None:
                                    await self._handle_unhandled_http_error(req.scope, req, proto, exc)
                                    return
                                error_response = (
                                    await mapped if inspect.isawaitable(mapped) else mapped
                                )

                    if error_response is not None:
                        resp = error_response
                    else:
                        try:
                            if kwargs:
                                resp = (
                                    await handler_fn(req, **kwargs)
                                    if is_async
                                    else handler_fn(req, **kwargs)
                                )
                            else:
                                resp = await handler_fn(req) if is_async else handler_fn(req)
                        except RSGIProtocolClosed:
                            return
                        except Exception as exc:
                            mapped = self._handle_route_exception(req, exc)
                            if mapped is None:
                                await self._handle_unhandled_http_error(req.scope, req, proto, exc)
                                return
                            resp = await mapped if inspect.isawaitable(mapped) else mapped

                    rtype = type(resp)
                    if rtype is dict or rtype is list:
                        proto.response_bytes(200, _JSON_HEADERS, _JSON_ENCODER.encode(resp))
                    elif rtype is str:
                        proto.response_str(200, _HTML_HEADERS, resp)
                    elif isinstance(resp, _RESPONSE_TYPES):
                        if req._id is not None and hasattr(resp, "headers"):
                            resp.headers["x-request-id"] = req._id
                        await self._send_response(proto, resp, request=req)
                    else:
                        proto.response_str(200, _HTML_HEADERS, str(resp))
                except RSGIProtocolClosed:
                    return
                except Exception as exc:
                    await self._handle_unhandled_http_error(req.scope, req, proto, exc)
                finally:
                    self._inflight_requests -= 1
                    if self._shutdown_started and self._inflight_requests <= 0:
                        self._inflight_zero.set()

            route._compiled_chain = _direct_general
            return _direct_general

        # General path: pre-compile middleware onion + hooks ONCE
        has_path_params = bool(route.path_params)

        async def _final_handler(req: Request) -> Response:
            if has_before:
                for h, h_is_async in before_handlers:
                    result = await h(req) if h_is_async else h(req)
                    if isinstance(result, Response):
                        return result

            error_response: Response | None = None
            if has_path_params or body_param is not None or typed_params:
                kwargs = dict(req.view_args) if req.view_args else {}
                if coercers and kwargs:
                    for name, coerce_fn in coercers:
                        val = kwargs.get(name)
                        if type(val) is str:
                            try:
                                kwargs[name] = coerce_fn(val)
                            except Exception:
                                error_response = self._problem(
                                    f"Invalid value for path parameter '{name}'", 400
                                )
                                break

                if error_response is None and typed_params:
                    try:
                        self._resolve_typed_params(req, typed_params, kwargs)
                    except Exception as exc:
                        mapped = self._handle_route_exception(req, exc)
                        if mapped is None:
                            raise
                        error_response = (
                            await mapped if inspect.isawaitable(mapped) else mapped
                        )

                if error_response is None and body_param is not None:
                    bname, bmodel = body_param
                    if bname not in kwargs:
                        try:
                            kwargs[bname] = await req.json(model=bmodel)
                        except Exception as exc:
                            mapped = self._handle_route_exception(req, exc)
                            if mapped is None:
                                raise
                            error_response = (
                                await mapped if inspect.isawaitable(mapped) else mapped
                            )
            else:
                kwargs = None

            if error_response is not None:
                resp = error_response
            else:
                try:
                    if kwargs:
                        resp = (
                            await handler_fn(req, **kwargs)
                            if is_async
                            else handler_fn(req, **kwargs)
                        )
                    else:
                        resp = await handler_fn(req) if is_async else handler_fn(req)
                except Exception as exc:
                    mapped = self._handle_route_exception(req, exc)
                    if mapped is None:
                        raise
                    resp = await mapped if inspect.isawaitable(mapped) else mapped

                rtype = type(resp)
                if rtype is dict or rtype is list:
                    resp = JSONResponse(resp)
                elif rtype is str:
                    resp = Response(resp)
                elif not isinstance(resp, _RESPONSE_TYPES):
                    resp = Response(str(resp))

            if req._id is not None and hasattr(resp, "headers") and "x-request-id" not in resp.headers:
                resp.headers["x-request-id"] = req._id

            if has_after:
                for h, h_is_async in after_handlers:
                    resp = (await h(req, resp) or resp) if h_is_async else (h(req, resp) or resp)

            return resp

        chain: Callable[[Request], Awaitable[Response]] = _final_handler
        for mw, _ in reversed(stack):
            mw_is_async = inspect.iscoroutinefunction(mw) or inspect.iscoroutinefunction(
                getattr(mw, "__call__", None)
            )
            if mw_is_async:

                def _wrap_async(
                    m: Middleware, nxt: Callable[[Request], Awaitable[Response]]
                ) -> Callable[[Request], Awaitable[Response]]:
                    async def _step(req: Request) -> Response:
                        return await m(req, nxt)

                    return _step

                chain = _wrap_async(mw, chain)
            else:

                def _wrap_sync(
                    m: Middleware, nxt: Callable[[Request], Awaitable[Response]]
                ) -> Callable[[Request], Awaitable[Response]]:
                    async def _step(req: Request) -> Response:
                        res = m(req, nxt)
                        if inspect.isawaitable(res):
                            return await res
                        return res

                    return _step

                chain = _wrap_sync(mw, chain)

        async def _compiled_with_mw(req: Request, proto: HTTPProtocol) -> None:
            self._inflight_requests += 1
            try:
                response = await chain(req)
                rtype = type(response)
                if rtype is Response or rtype is JSONResponse:
                    if type(response.body) is str:
                        proto.response_str(response.status, response.to_rsgi_headers(), response.body)
                    else:
                        proto.response_bytes(response.status, response.to_rsgi_headers(), response.body)
                else:
                    await self._send_response(proto, response, request=req)
            except RSGIProtocolClosed:
                return
            except Exception as exc:
                await self._handle_unhandled_http_error(req.scope, req, proto, exc)
            finally:
                self._inflight_requests -= 1
                if self._shutdown_started and self._inflight_requests <= 0:
                    self._inflight_zero.set()

        route._compiled_chain = _compiled_with_mw
        return _compiled_with_mw

    async def _handle_http(self, scope: Scope, protocol: HTTPProtocol):
        """Handle HTTP request with pre-compiled middleware and zero-overhead fast path."""
        if not self._startup_complete:
            await self._ensure_startup_complete()

        if not self._accepting_requests:
            protocol.response_str(
                503,
                [("content-type", "text/plain; charset=utf-8"), ("connection", "close")],
                "Server is shutting down",
            )
            return

        request = Request(scope, protocol)
        request.app = self
        if self._default_max_body_bytes is not None:
            request.max_body_bytes = self._default_max_body_bytes
        if self._default_max_json_depth is not None:
            request.max_json_depth = self._default_max_json_depth

        self._inflight_requests += 1
        try:
            if self.debug:
                self.logger.debug(
                    f"-> {scope.method} {scope.path} from {request.client_ip}"
                )

            if self.mounts:
                req_path = scope.path
                for mount_prefix, subapp in self.mounts:
                    pref = mount_prefix.rstrip("/")
                    if req_path == pref or req_path.startswith(pref + "/"):
                        new_path = req_path[len(pref) :] or "/"
                        if not new_path.startswith("/"):
                            new_path = "/" + new_path
                        sub_scope = _MountedScopeProxy(scope, new_path)
                        await subapp._handle_http(sub_scope, protocol)
                        return

            # Fast route lookup
            route, path_params = self._find_route(scope.path, scope.method)

            if route is not None:
                if path_params and "__conversion_error__" in path_params:
                    await self._send_response(
                        protocol,
                        self._problem("Invalid path parameter", 400),
                        request=request,
                    )
                    return

                request.view_args = path_params
                request.endpoint = getattr(route.handler, "__name__", None)
                request.url_rule = route.pattern

                compiled = route._compiled_chain
                if compiled is None:
                    compiled = self._compile_route_chain(route)
                await compiled(request, protocol)
                return

            # No route matched: check trailing slash policy, 405, or 404
            req_path = scope.path
            alt_path = None
            if self.slash_policy == "add_slash" and not req_path.endswith("/"):
                alt_path = req_path + "/"
            elif (
                self.slash_policy == "remove_slash"
                and req_path != "/"
                and req_path.endswith("/")
            ):
                alt_path = req_path[:-1] or "/"
            if alt_path and not alt_path.startswith("//"):
                alt_route, _ = self._find_route(alt_path, scope.method)
                if alt_route:
                    qs = scope.query_string
                    location = f"{alt_path}?{qs}" if qs else alt_path
                    protocol.response_str(308, [("location", location)], "")
                    return

            allowed = self._allowed_methods_for_path(req_path, is_websocket=False)
            if allowed:
                resp = self._problem("Method Not Allowed", 405)
                resp.headers["Allow"] = ", ".join(sorted(set(allowed)))
                await self._send_response(protocol, resp, request=request)
                return

            async def not_found_handler(req: Request) -> Response:
                return await self.error_handlers[404](req, Exception("Not Found"))

            if self.middleware:
                response = await self._apply_middleware(
                    request, self.middleware, not_found_handler
                )
            else:
                response = await not_found_handler(request)
            await self._send_response(protocol, response, request=request)

        except RSGIProtocolClosed:
            if self.debug:
                self.logger.debug(f"Client disconnected: {scope.path}")
            return

        except Exception as e:
            if self.debug:
                print("!!! UNHANDLED EXCEPTION !!!", file=sys.stderr)
                traceback.print_exc(file=sys.stderr)

            with self.logger.contextualize(request_id=request.id):
                self.logger.exception(
                    "Unhandled exception during HTTP request processing",
                    extra={
                        "request_path": scope.path,
                        "request_method": scope.method,
                        "request_headers": _redact_headers(dict(request.headers.items())),
                        "client_ip": request.client_ip,
                        "exception_type": type(e).__name__,
                    },
                )
            try:
                handler = self.error_handlers.get(500, self._default_500_handler)
                response = (
                    await handler(request, e)
                    if asyncio.iscoroutinefunction(handler)
                    else handler(request, e)
                )
                await self._send_response(protocol, response, request=request)
            except Exception as inner_e:
                self.logger.exception(
                    "Critical error in 500 error handler",
                    extra={"original_exception": str(e)},
                )
                body = (
                    f"Internal Server Error: {inner_e}"
                    if self.debug
                    else "Internal Server Error"
                )
                protocol.response_str(500, [], body)
        finally:
            self._inflight_requests -= 1
            if self._shutdown_started and self._inflight_requests <= 0:
                self._inflight_zero.set()

    async def _handle_websocket(self, scope: Scope, protocol: WebsocketProtocol):
        """Handle WebSocket connection with path parameter support.

        WebSocket protocol handler implementing the RSGI WebSocket protocol. Routes
        incoming WebSocket connections to registered handlers, extracts path parameters,
        and manages connection lifecycle including error handling.

        Args:
            scope: RSGI scope containing WebSocket metadata (path, headers, etc.).
            protocol: RSGI WebSocket protocol object for managing the connection.

        Note:
            This is an internal method called by the RSGI protocol handler.
            WebSocket lifecycle:
            1. Create WebSocket wrapper around protocol
            2. Find matching WebSocket route
            3. Extract path parameters
            4. Invoke handler with websocket and parameters
            5. Handle errors and close connection appropriately

            WebSocket handlers must call ``await websocket.accept()`` before
            sending or receiving messages. Connection cleanup is automatic.

        See Also:
            :meth:`__rsgi__`: RSGI entry point
            :meth:`_handle_http`: HTTP protocol handler
            :meth:`websocket`: WebSocket route decorator
            :class:`gobstopper.websocket.connection.WebSocket`: WebSocket API
        """
        if not self._startup_complete:
            await self._ensure_startup_complete()

        if not self._accepting_requests:
            if hasattr(protocol, "close"):
                await protocol.close(1001)
            return

        websocket = WebSocket(scope, protocol)
        route, path_params = self._find_route(
            scope.path, "WEBSOCKET", is_websocket=True
        )

        if not route:
            log.warning(f"No WebSocket route found for path: {scope.path}")
            if hasattr(protocol, "close"):
                await protocol.close(1001)  # 1001: "Going Away"
            return

        self._inflight_requests += 1
        self._inflight_zero.clear()
        try:
            handler_coro = route.handler(websocket, **path_params)
            await handler_coro
        except Exception as e:
            log.error(
                f"Error in WebSocket handler for {scope.path}: {e}", exc_info=True
            )
            if hasattr(protocol, "close"):
                await protocol.close(1011)  # 1011: "Internal Error"
        finally:
            self._inflight_requests -= 1
            if self._inflight_requests <= 0:
                self._inflight_zero.set()

    async def _send_response(
        self,
        protocol: HTTPProtocol,
        response: Response,
        request: Optional[Request] = None,
    ):
        """Send response using RSGI protocol with appropriate method.

        Dispatches responses to the correct RSGI protocol method based on response
        type. Handles regular responses, file responses, and streaming responses
        with proper content type handling. Supports Range requests for file responses.

        Args:
            protocol: RSGI HTTP protocol object for sending the response.
            response: Response object (Response, FileResponse, or StreamResponse).
            request: Optional request object (needed for Range header inspection).

        Note:
            - FileResponse uses protocol.response_file (zero-copy serving)
            - Supports partial content serving via response_file_range if Range header exists
            - StreamResponse uses protocol.response_stream (chunked transfer)
            - Regular Response uses protocol.response_str or response_bytes
            - Headers are converted to RSGI format (list of tuples)
        """
        if isinstance(response, FileResponse):
            # Check for Range header to support partial content
            if request and "range" in request.headers:
                range_header = request.headers["range"]
                # Basic Range parser for 'bytes=start-end'
                # Supports: 'bytes=0-499', 'bytes=500-', 'bytes=-500' is NOT fully supported yet by this simple regex
                # RSGI range is start (inclusive) to end (exclusive)

                # Granian's RSGI implementation expects simple start/end
                range_match = re.search(r"^bytes=(\d+)-(\d*)$", range_header)
                if range_match:
                    try:
                        file_size = os.path.getsize(response.file_path)
                        start_str, end_str = range_match.groups()
                        start = int(start_str)

                        if end_str:
                            end = (
                                int(end_str) + 1
                            )  # Range header is inclusive, RSGI/slice is exclusive
                        else:
                            end = file_size

                        # Validate range
                        if 0 <= start < end <= file_size:
                            # Set Content-Range header
                            response.headers["content-range"] = (
                                f"bytes {start}-{end - 1}/{file_size}"
                            )
                            response.status = 206
                            protocol.response_file_range(
                                response.status,
                                response.to_rsgi_headers(),
                                response.file_path,
                                start,
                                end,
                            )
                            return
                        else:
                            # Invalid range -> 416 Range Not Satisfiable
                            protocol.response_str(
                                416,
                                [("content-range", f"bytes */{file_size}")],
                                "Range Not Satisfiable",
                            )
                            return
                    except Exception:
                        # Fallback to full file on parsing error
                        pass

            protocol.response_file(
                response.status, response.to_rsgi_headers(), response.file_path
            )
        elif isinstance(response, StreamResponse):
            transport = protocol.response_stream(
                response.status, [(k, v) for k, v in response.headers.items()]
            )

            iterator = (
                response.generator()
                if callable(response.generator)
                else response.generator
            )
            async for chunk in iterator:
                if isinstance(chunk, str):
                    await transport.send_str(chunk)
                else:
                    await transport.send_bytes(chunk)
        else:
            if isinstance(response.body, str):
                protocol.response_str(
                    response.status, response.to_rsgi_headers(), response.body
                )
            else:
                protocol.response_bytes(
                    response.status, response.to_rsgi_headers(), response.body
                )

    def visualize_routing(self):
        """Print a detailed visualization of application routing structure.

        Logs a comprehensive view of the routing hierarchy including mounts,
        blueprints, middleware ordering, and effective middleware chains for
        each route. Useful for debugging routing issues, understanding middleware
        execution order, and verifying blueprint composition.

        Examples:
            Call during startup:

            >>> @app.on_startup
            >>> def show_routes():
            ...     app.visualize_routing()

            Output shows:

            >>> # === Routing Visualization ===
            >>> # Mount: /api -> api_v1
            >>> # Blueprint: auth prefix=/auth
            >>> #   MW(prio=100): auth_middleware
            >>> #   Blueprint: admin prefix=/admin
            >>> #     MW(prio=50): admin_check
            >>> # Route ['GET'] /api/users -> MW order: ['cors', 'auth', 'rate_limit']
            >>> # === End Visualization ===

        Note:
            - Shows mounts, blueprints hierarchy, and middleware
            - Displays effective middleware order for each route
            - Middleware order reflects actual execution (app → blueprints → route)
            - Useful for debugging middleware composition issues
            - Output goes to application logger at INFO level

        See Also:
            :meth:`register_blueprint`: Blueprint registration
            :meth:`mount`: Sub-application mounting
            :meth:`add_middleware`: Middleware registration
        """
        self.logger.info("=== Routing Visualization ===")
        if self.mounts:
            for prefix, sub in self.mounts:
                self.logger.info(
                    f"Mount: {prefix} -> {getattr(sub, 'name', repr(sub))}"
                )
        if self.blueprints:

            def _bp_tree(bp, indent=0):
                self.logger.info(
                    "  " * indent
                    + f"Blueprint: {bp.name} prefix={getattr(bp, 'url_prefix', None)}"
                )
                for mw, prio in getattr(bp, "middleware", []) or []:
                    self.logger.info(
                        "  " * (indent + 1)
                        + f"MW(prio={prio}): {getattr(mw, '__name__', repr(mw))}"
                    )
                for child, _ in getattr(bp, "children", []) or []:
                    _bp_tree(child, indent + 1)

            for bp in self.blueprints:
                _bp_tree(bp)
        # List routes and their effective middleware order
        for route in self._all_routes:
            chain = getattr(route, "blueprint_chain", []) or []
            collected: list[tuple[Middleware, int, int, int]] = []
            idx_counter = 0
            for mw, prio in self.middleware:
                collected.append((mw, prio, 0, idx_counter))
                idx_counter += 1
            depth = 1
            for bp in chain:
                for mw, prio in getattr(bp, "middleware", []) or []:
                    collected.append((mw, prio, depth, idx_counter))
                    idx_counter += 1
                depth += 1
            collected.sort(key=lambda t: (-t[1], t[2], t[3]))
            seen_ids: set[int] = set()
            ordered_stack: list[MiddlewareTuple] = []
            for mw, prio, _, _ in collected:
                if id(mw) in seen_ids:
                    continue
                seen_ids.add(id(mw))
                ordered_stack.append((mw, prio))
            eff = [getattr(mw, "__name__", repr(mw)) for mw, _ in ordered_stack] + [
                getattr(mw, "__name__", repr(mw))
                for mw, _ in (getattr(route, "middleware", []) or [])
            ]
            self.logger.info(
                f"Route {route.methods or ['WS']} {route.pattern} -> MW order: {eff}"
            )
        self.logger.info("=== End Visualization ===")

    async def shutdown(self, timeout: float | None = None):
        """Initiate graceful application shutdown with in-flight request handling.

        Performs a graceful shutdown sequence: stops accepting new requests, waits
        for in-flight requests to complete (with timeout), runs shutdown hooks,
        and closes the task queue. This ensures no requests are abruptly terminated
        and resources are properly cleaned up.

        Args:
            timeout: Maximum seconds to wait for in-flight requests (default: None).
                If None, reads from environment variable GOBSTOPPER_SHUTDOWN_TIMEOUT
                (falls back to legacy WOPR_SHUTDOWN_TIMEOUT)
                (default: 10 seconds). After timeout, shutdown proceeds anyway.

        Examples:
            Manual shutdown:

            >>> # In a special endpoint
            >>> @app.post("/admin/shutdown")
            >>> async def trigger_shutdown(request):
            ...     asyncio.create_task(app.shutdown(timeout=30))
            ...     return {"status": "shutting down"}

            Signal handler:

            >>> import signal
            >>> def handle_sigterm(signum, frame):
            ...     asyncio.create_task(app.shutdown())
            >>> signal.signal(signal.SIGTERM, handle_sigterm)

            Custom timeout:

            >>> await app.shutdown(timeout=60)  # Wait up to 60s

        Note:
            Shutdown sequence:
            1. Stop accepting new requests (503 responses)
            2. Wait for in-flight requests to complete (up to timeout)
            3. Run registered shutdown hooks via :meth:`on_shutdown`
            4. Shutdown task queue and workers
            5. Log any errors but continue shutdown

            Environment variable GOBSTOPPER_SHUTDOWN_TIMEOUT (seconds) sets default timeout
            (legacy WOPR_SHUTDOWN_TIMEOUT is also supported).
            In-flight request count is tracked automatically.
            Shutdown hooks run even if timeout expires.

        See Also:
            :meth:`on_shutdown`: Register cleanup handlers
            :meth:`start_task_workers`: Background workers
        """
        with self._shutdown_lock:
            if self._shutdown_started:
                return
            self._shutdown_started = True

        self._accepting_requests = False
        to = timeout
        if to is None:
            try:
                to = float(
                    os.getenv(
                        "GOBSTOPPER_SHUTDOWN_TIMEOUT",
                        os.getenv("WOPR_SHUTDOWN_TIMEOUT", "10"),
                    )
                )
            except Exception:
                to = 10.0
        # Wait for in-flight requests
        if self._inflight_requests > 0:
            self._inflight_zero.clear()
            if self._inflight_requests > 0:
                try:
                    await asyncio.wait_for(self._inflight_zero.wait(), timeout=to)
                except asyncio.TimeoutError:
                    self.logger.warning(
                        "Graceful shutdown timeout reached; continuing shutdown with %d in-flight",
                        self._inflight_requests,
                    )
        # Run shutdown hooks
        for hook in self._shutdown_hooks:
            if asyncio.iscoroutinefunction(hook):
                try:
                    await hook()
                except Exception:
                    self.logger.exception("Error in shutdown hook")
            else:
                try:
                    hook()
                except Exception:
                    self.logger.exception("Error in shutdown hook")
        # Cancel recurring scheduled tasks
        for t in self._running_scheduled:
            t.cancel()
        if self._running_scheduled:
            await asyncio.gather(*self._running_scheduled, return_exceptions=True)
        self._running_scheduled.clear()

        # Cancel supervised in-process tasks
        for t in list(self._supervised_tasks):
            t.cancel()
        if self._supervised_tasks:
            await asyncio.gather(*list(self._supervised_tasks), return_exceptions=True)
        self._supervised_tasks.clear()

        # Shutdown task queue last
        try:
            await self.task_queue.shutdown()
        except Exception:
            self.logger.exception("Error shutting down task queue")

    def __rsgi_init__(self, loop):
        """Granian RSGI lifecycle hook: run startup during worker init."""
        self._startup_via_granian = True
        if self._startup_complete:
            return

        try:
            if loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(
                    self._ensure_startup_complete(), loop
                )
                fut.result()
            else:
                try:
                    loop.run_until_complete(self._ensure_startup_complete())
                except RuntimeError:
                    asyncio.run(self._ensure_startup_complete())
        except Exception:
            self.logger.exception("Error during Granian __rsgi_init__ startup")
            raise

    def __rsgi_del__(self, loop):
        """Granian RSGI lifecycle hook: run graceful shutdown on worker exit."""
        if self._shutdown_started:
            return

        try:
            if loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(self.shutdown(), loop)
                fut.result(timeout=30)
            else:
                try:
                    loop.run_until_complete(self.shutdown())
                except RuntimeError:
                    asyncio.run(self.shutdown())
        except Exception:
            self.logger.exception("Error during Granian __rsgi_del__ shutdown")

    def __rsgi__(self, scope: Scope, protocol):
        """RSGI application entry point called by Granian server.

        Uses synchronous fast-path dispatch for HTTP requests to eliminate two
        redundant coroutine frames on every request (~35-50% lower overhead).
        """
        if type(scope) is dict:
            scope.setdefault("proto", scope.get("type", "http"))
            scope = SimpleNamespace(**scope)

        proto = scope.proto
        if proto == "http":
            # Ultra-fast synchronous dispatch when started, accepting, and no mounts/debug
            rust_match = self._rust_http_match
            if (
                rust_match is not None
                and self._startup_complete
                and self._accepting_requests
                and not self.mounts
                and not self.debug
            ):
                match = rust_match(scope.path, scope.method)
                if match is not None:
                    route, raw_params = match
                    req = Request(scope, protocol)
                    req.app = self
                    if self._default_max_body_bytes is not None:
                        req.max_body_bytes = self._default_max_body_bytes
                    if self._default_max_json_depth is not None:
                        req.max_json_depth = self._default_max_json_depth
                    if raw_params is not None:
                        typed: dict[str, Any] = {}
                        try:
                            for name, conv in route._compiled_param_specs:
                                val = raw_params.get(name)
                                if val is not None:
                                    typed[name] = conv(val) if conv else val
                        except Exception:
                            return self._send_response(
                                protocol,
                                self._problem("Invalid path parameter", 400),
                                request=req,
                            )
                        req.view_args = typed
                    req.endpoint = route.endpoint_name
                    req.url_rule = route.pattern
                    compiled = route._compiled_chain
                    if compiled is None:
                        compiled = self._compile_route_chain(route)
                    return compiled(req, protocol)
            return self._handle_http(scope, protocol)
        elif proto == "ws" or proto == "websocket":
            return self._handle_websocket(scope, protocol)

        async def _noop():
            return None

        return _noop()

    def _allowed_methods_for_path(
        self, path: str, is_websocket: bool = False
    ) -> list[str]:
        """Return list of allowed HTTP methods for a given path.

        Determines which HTTP methods are supported for a specific path by checking
        all registered routes. Used to generate proper 405 Method Not Allowed responses
        with the Allow header listing valid methods.

        Args:
            path: Request path to check (e.g., "/users/123").
            is_websocket: Whether to check WebSocket routes (default: False).
                Generally returns empty list for WebSocket checks.

        Returns:
            Sorted list of allowed HTTP method strings (e.g., ["GET", "POST"]).
            Empty list if no routes match the path or if is_websocket=True.

        Note:
            - With Rust router: Uses built-in allowed_methods() or probes common methods
            - With Python router: Scans all routes for regex matches
            - Used to distinguish 404 (no route) from 405 (wrong method)
            - Result is sorted alphabetically for consistency
        """
        if is_websocket:
            return []
        allowed: set[str] = set()
        if self.rust_router_available:
            if self._router_supports_allowed_methods:
                methods = self.http_router.allowed_methods(path)
                for m in methods:
                    allowed.add(m)
            else:
                # Fallback probing if older router doesn't have allowed_methods
                methods = ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"]
                for m in methods:
                    if self._router_supports_params:
                        match = self.http_router.get_with_params(path, m)
                    else:
                        match = self.http_router.get(f"{m}{path}")
                    if match:
                        handler, _ = match
                        for hm in handler.methods:
                            allowed.add(hm)
        else:
            for route in self.routes:
                if route.is_websocket:
                    continue
                # Try to match path regardless of method
                if route.regex and route.regex.match(path):
                    for hm in route.methods:
                        allowed.add(hm)
        # Do not include pseudo WEBSOCKET
        return sorted(allowed)
