"""Optional Sentry SDK integration middleware for Gobstopper RSGI applications.

Provides native RSGI support for ``sentry-sdk`` (since ``sentry-sdk`` ships ASGI/WSGI
integrations but not an RSGI integration) with zero mandatory third-party dependencies:

- **Per-request isolated scopes** (``sentry_sdk.isolation_scope()`` with v1 fallback
  to ``push_scope()``) so tags, breadcrumbs, and user context never leak across
  concurrent async requests.
- **Distributed tracing**: Continues incoming ``sentry-trace`` and ``baggage`` headers
  via ``sentry_sdk.continue_trace()`` and records low-cardinality ``http.server``
  transactions named after ``request.url_rule`` (e.g. ``GET /users/<int:id>``).
- **Safe request enrichment**: Attaches HTTP method, URL, route pattern, query string,
  ``request_id``, ``trace_id``, and redacted headers (stripping credentials and cookies
  unless ``send_default_pii=True``).
- **Smart exception capture**: Captures unhandled exceptions and 5xx ``HTTPException``
  errors while ignoring expected 4xx responses, client disconnects, and task
  cancellations.

Install optional dependency::

    pip install "gobstopper[sentry]"

Example::

    import sentry_sdk
    from gobstopper import Gobstopper, SentryMiddleware

    sentry_sdk.init(dsn="https://...@o0.ingest.sentry.io/0", traces_sample_rate=0.2)

    app = Gobstopper(__name__)
    app.add_middleware(SentryMiddleware(), priority=96)
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from typing import Any

from ..http.errors import (
    BodyValidationError,
    HTTPException,
    RequestTooLarge,
    UnsupportedMediaType,
)

try:
    from granian.rsgi import RSGIProtocolClosed as _RSGIProtocolClosed
except ImportError:  # pragma: no cover - optional runtime class
    _RSGIProtocolClosed = None

try:
    import sentry_sdk as _sentry_sdk  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional dependency
    _sentry_sdk = None

DEFAULT_SENSITIVE_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-csrf-token",
        "x-gobstopper-token",
    }
)


def _sanitize_headers(
    headers: Mapping[str, str],
    *,
    send_default_pii: bool,
    sensitive_headers: frozenset[str],
) -> dict[str, str]:
    """Return a copy of HTTP headers with secret/PII fields redacted."""
    always_redact = sensitive_headers - ({"cookie", "set-cookie"} if send_default_pii else frozenset())
    sanitized: dict[str, str] = {}
    for key, value in headers.items():
        lower = key.lower()
        if lower in always_redact:
            sanitized[key] = "[Filtered]"
        else:
            sanitized[key] = value
    return sanitized


def _extract_headers(request: Any) -> dict[str, str]:
    """Safely extract request headers as a plain string dict."""
    raw = getattr(request, "headers", None)
    if raw is None:
        return {}
    if hasattr(raw, "items"):
        return {str(k): str(v) for k, v in raw.items()}
    return {}


def _set_transaction_http_status(transaction: Any, status_code: int) -> None:
    """Record HTTP status on a Sentry transaction/span (SDK v2 and v1 compatible)."""
    if transaction is None:
        return
    if hasattr(transaction, "set_http_status"):
        transaction.set_http_status(status_code)
    elif hasattr(transaction, "set_tag"):
        transaction.set_tag("http.status_code", status_code)


def _open_scope(sdk: Any):
    """Open an isolated per-request scope on Sentry SDK v2 or v1."""
    if hasattr(sdk, "isolation_scope"):
        return sdk.isolation_scope()
    if hasattr(sdk, "push_scope"):
        return sdk.push_scope()
    return nullcontext(None)


def _is_client_disconnect(exc: BaseException) -> bool:
    return _RSGIProtocolClosed is not None and isinstance(exc, _RSGIProtocolClosed)


class SentryMiddleware:
    """RSGI middleware integrating ``sentry-sdk`` error tracking and tracing.

    Degrades gracefully to a zero-overhead pass-through when ``sentry-sdk`` is not
    installed unless ``require_sdk=True``.
    """

    def __init__(
        self,
        *,
        exclude_paths: Iterable[str] = ("/health", "/ready", "/metrics"),
        enable_tracing: bool = True,
        send_default_pii: bool = False,
        min_http_error_status: int = 500,
        capture_5xx_responses: bool = False,
        sensitive_headers: Iterable[str] = DEFAULT_SENSITIVE_HEADERS,
        tags: dict[str, str] | None = None,
        require_sdk: bool = False,
        sdk: Any = None,
    ) -> None:
        resolved_sdk = sdk if sdk is not None else _sentry_sdk
        if require_sdk and resolved_sdk is None:
            raise ImportError(
                "sentry-sdk is required when require_sdk=True. "
                "Install it with: pip install 'gobstopper[sentry]'"
            )
        self._sdk = resolved_sdk
        self.exclude_paths: frozenset[str] = frozenset(exclude_paths)
        self.enable_tracing = enable_tracing
        self.send_default_pii = send_default_pii
        self.min_http_error_status = int(min_http_error_status)
        self.capture_5xx_responses = capture_5xx_responses
        self.sensitive_headers: frozenset[str] = frozenset(
            h.lower() for h in sensitive_headers
        )
        self.tags: dict[str, str] = dict(tags) if tags else {}

    def _populate_scope(
        self,
        scope: Any,
        request: Any,
        method: str,
        route_label: str,
        raw_headers: dict[str, str],
    ) -> None:
        if scope is None:
            return

        if hasattr(scope, "set_tag"):
            scope.set_tag("http.method", method)
            scope.set_tag("http.route", route_label)
            request_id = getattr(request, "id", None)
            if request_id:
                scope.set_tag("request_id", str(request_id))
            trace_id = getattr(request, "trace_id", None)
            if trace_id:
                scope.set_tag("trace_id", str(trace_id))
            for k, v in self.tags.items():
                scope.set_tag(k, v)

        if hasattr(scope, "set_context"):
            sanitized_headers = _sanitize_headers(
                raw_headers,
                send_default_pii=self.send_default_pii,
                sensitive_headers=self.sensitive_headers,
            )
            req_ctx: dict[str, Any] = {
                "method": method,
                "path": getattr(request, "path", ""),
                "route": route_label,
                "headers": sanitized_headers,
            }
            query_string = getattr(request, "query_string", None)
            if query_string:
                req_ctx["query_string"] = query_string
            if self.send_default_pii:
                client_ip = getattr(request, "client_ip", None)
                if client_ip:
                    req_ctx["client_ip"] = client_ip
            scope.set_context("request", req_ctx)

    async def __call__(self, request: Any, next_handler: Any) -> Any:
        sdk = self._sdk
        path = getattr(request, "path", "")
        if sdk is None or path in self.exclude_paths:
            return await next_handler(request)

        method = getattr(request, "method", "GET")
        url_rule = getattr(request, "url_rule", None)
        if url_rule:
            route_label = str(url_rule)
            tx_source = "route"
        else:
            route_label = path or "/"
            tx_source = "url"
        tx_name = f"{method} {route_label}"
        raw_headers = _extract_headers(request)

        with _open_scope(sdk) as scope:
            self._populate_scope(scope, request, method, route_label, raw_headers)

            if self.enable_tracing and hasattr(sdk, "start_transaction"):
                if hasattr(sdk, "continue_trace"):
                    tx = sdk.continue_trace(
                        raw_headers,
                        op="http.server",
                        name=tx_name,
                        source=tx_source,
                    )
                    tx_cm = sdk.start_transaction(tx)
                else:
                    tx_cm = sdk.start_transaction(op="http.server", name=tx_name)
            else:
                tx_cm = nullcontext(None)

            with tx_cm as active_tx:
                try:
                    response = await next_handler(request)
                except asyncio.CancelledError:
                    raise
                except (BodyValidationError, UnsupportedMediaType, RequestTooLarge) as exc:
                    status_code = (
                        415
                        if isinstance(exc, UnsupportedMediaType)
                        else 413
                        if isinstance(exc, RequestTooLarge)
                        else 422
                    )
                    _set_transaction_http_status(active_tx, status_code)
                    raise
                except HTTPException as exc:
                    _set_transaction_http_status(active_tx, exc.status)
                    if exc.status >= self.min_http_error_status and hasattr(
                        sdk, "capture_exception"
                    ):
                        sdk.capture_exception(exc)
                    raise
                except Exception as exc:
                    if _is_client_disconnect(exc):
                        raise
                    _set_transaction_http_status(active_tx, 500)
                    if hasattr(sdk, "capture_exception"):
                        sdk.capture_exception(exc)
                    raise

                status = getattr(response, "status", 200)
                if isinstance(status, int):
                    _set_transaction_http_status(active_tx, status)
                    if scope is not None and hasattr(scope, "set_tag"):
                        scope.set_tag("http.status_code", str(status))
                    if (
                        self.capture_5xx_responses
                        and status >= self.min_http_error_status
                        and hasattr(sdk, "capture_message")
                    ):
                        sdk.capture_message(
                            f"HTTP {status} response on {tx_name}",
                            level="error",
                        )
                return response


def init_sentry(
    dsn: str | None = None,
    *,
    environment: str | None = None,
    release: str | None = None,
    traces_sample_rate: float = 0.0,
    send_default_pii: bool = False,
    exclude_paths: Iterable[str] = ("/health", "/ready", "/metrics"),
    min_http_error_status: int = 500,
    capture_5xx_responses: bool = False,
    tags: dict[str, str] | None = None,
    sdk: Any = None,
    **sentry_kwargs: Any,
) -> SentryMiddleware:
    """Initialize ``sentry-sdk`` and return a configured :class:`SentryMiddleware`.

    Example::

        app.add_middleware(
            init_sentry(dsn=os.environ["SENTRY_DSN"], traces_sample_rate=0.1),
            priority=96,
        )
    """
    resolved_sdk = sdk if sdk is not None else _sentry_sdk
    if resolved_sdk is None:
        raise ImportError(
            "sentry-sdk is not installed. Install it with: pip install 'gobstopper[sentry]'"
        )

    init_args: dict[str, Any] = {
        "dsn": dsn,
        "traces_sample_rate": traces_sample_rate,
        "send_default_pii": send_default_pii,
        **sentry_kwargs,
    }
    if environment is not None:
        init_args["environment"] = environment
    if release is not None:
        init_args["release"] = release

    resolved_sdk.init(**init_args)
    return SentryMiddleware(
        exclude_paths=exclude_paths,
        enable_tracing=traces_sample_rate > 0.0,
        send_default_pii=send_default_pii,
        min_http_error_status=min_http_error_status,
        capture_5xx_responses=capture_5xx_responses,
        tags=tags,
        sdk=resolved_sdk,
    )


def capture_task_exception(
    exc: BaseException,
    *,
    task_name: str | None = None,
    task_id: str | None = None,
    category: str | None = None,
    extra: dict[str, Any] | None = None,
    sdk: Any = None,
) -> Any:
    """Report a background task failure to Sentry inside an isolated scope.

    No-op returning ``None`` when ``sentry-sdk`` is not installed.
    """
    resolved_sdk = sdk if sdk is not None else _sentry_sdk
    if resolved_sdk is None or not hasattr(resolved_sdk, "capture_exception"):
        return None

    with _open_scope(resolved_sdk) as scope:
        if scope is not None:
            if hasattr(scope, "set_tag"):
                if task_name:
                    scope.set_tag("task.name", task_name)
                if task_id:
                    scope.set_tag("task.id", task_id)
                if category:
                    scope.set_tag("task.category", category)
            if extra and hasattr(scope, "set_context"):
                scope.set_context("task", dict(extra))
        return resolved_sdk.capture_exception(exc)
