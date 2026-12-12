"""Observability middleware: W3C Trace Context, Prometheus metrics, OpenTelemetry, and JSON access logs.

Provides low-overhead, enterprise-grade HTTP telemetry with zero mandatory third-party
dependencies:

- **W3C Trace Context (`traceparent`)**: Parses and validates incoming ``traceparent``
  headers (``00-<32hex>-<16hex>-<2hex>``), propagates the trace ID with a fresh per-request
  span ID, sets ``request.trace_id`` / ``request.span_id``, and writes ``traceparent``
  on every response.
- **Prometheus Metrics**: Built-in low-cardinality counters, histograms, and in-flight
  gauge keyed by ``request.url_rule`` (never raw paths, preventing label cardinality
  explosion). Call :meth:`ObservabilityMiddleware.mount_metrics` to expose ``/metrics``.
- **Optional OpenTelemetry**: Automatically creates OTel SERVER spans when
  ``opentelemetry-api`` is installed (``pip install gobstopper[otel]``).
- **Optional Structured JSON Access Logs**: Disabled by default for peak throughput;
  enable with ``access_log=True`` to emit structured logs with trace & request correlation.
"""

from __future__ import annotations

import hmac
import os
import re
import sys
import threading
import time
from collections.abc import Iterable
from typing import Any

import msgspec

from ..http.response import JSONResponse, Response
from ..log import log

_GIL_DISABLED: bool = bool(
    hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled()
)

_TRACEPARENT_RE = re.compile(
    r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$"
)
_ZERO_TRACE_ID = "0" * 32
_ZERO_SPAN_ID = "0" * 16

DEFAULT_DURATION_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

try:
    from opentelemetry import trace as _otel_trace  # type: ignore[import-not-found]
    from opentelemetry.trace import (
        SpanKind as _OtelSpanKind,  # type: ignore[import-not-found]
    )
    from opentelemetry.trace import (
        Status as _OtelStatus,  # type: ignore[import-not-found]
    )
    from opentelemetry.trace import (
        StatusCode as _OtelStatusCode,  # type: ignore[import-not-found]
    )
except ImportError:  # pragma: no cover - optional dependency
    _otel_trace = None
    _OtelSpanKind = None
    _OtelStatus = None
    _OtelStatusCode = None


def _escape_prom_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def parse_traceparent(header: str | None) -> tuple[str, str, str] | None:
    """Parse a W3C ``traceparent`` header into ``(trace_id, parent_span_id, flags)``.

    Returns ``None`` if absent, malformed, version ``ff``, or all-zero IDs.
    """
    if not header:
        return None
    match = _TRACEPARENT_RE.fullmatch(header.strip().lower())
    if not match:
        return None
    version, trace_id, parent_id, flags = match.groups()
    if version == "ff" or trace_id == _ZERO_TRACE_ID or parent_id == _ZERO_SPAN_ID:
        return None
    return trace_id, parent_id, flags


class ObservabilityMiddleware:
    """HTTP observability middleware (W3C tracing, Prometheus metrics, OTel, JSON access logs).

    Example::

        obs = ObservabilityMiddleware(service_name="billing-api", access_log=True)
        app.add_middleware(obs, priority=95)
        obs.mount_metrics(app, path="/metrics")
    """

    def __init__(
        self,
        *,
        service_name: str = "gobstopper",
        enable_metrics: bool = True,
        enable_tracing: bool = True,
        enable_otel: bool = True,
        access_log: bool = False,
        buckets: Iterable[float] = DEFAULT_DURATION_BUCKETS,
        exclude_paths: Iterable[str] = ("/metrics", "/health", "/ready"),
        expose_trace_header: bool = True,
    ) -> None:
        self.service_name = service_name
        self.enable_metrics = enable_metrics
        self.enable_tracing = enable_tracing
        self.enable_otel = bool(enable_otel and _otel_trace is not None)
        self.access_log = access_log
        self.buckets: tuple[float, ...] = tuple(sorted(float(b) for b in buckets))
        self.exclude_paths: frozenset[str] = frozenset(exclude_paths)
        self.expose_trace_header = expose_trace_header

        # In-process Prometheus metric storage (lock-free on GIL builds; Lock-guarded on PEP 703 free-threaded builds)
        self._lock: threading.Lock | None = threading.Lock() if _GIL_DISABLED else None
        self.in_flight: int = 0
        # (method, route, status_str) -> count
        self._req_counts: dict[tuple[str, str, str], int] = {}
        # (method, route) -> [bucket_0, ..., bucket_n-1, +Inf_count, sum_seconds]
        self._dur_hist: dict[tuple[str, str], list[float]] = {}
        self._tracer = (
            _otel_trace.get_tracer(service_name) if self.enable_otel else None
        )

    def _record_metrics(
        self, method: str, route: str, status: int, duration_s: float
    ) -> None:
        lock = self._lock
        if lock is not None:
            lock.acquire()
        try:
            key = (method, route, str(status))
            self._req_counts[key] = self._req_counts.get(key, 0) + 1

            hkey = (method, route)
            buckets = self.buckets
            nb = len(buckets)
            entry = self._dur_hist.get(hkey)
            if entry is None:
                entry = [0.0] * (nb + 2)
                self._dur_hist[hkey] = entry
            for i, upper in enumerate(buckets):
                if duration_s <= upper:
                    entry[i] += 1.0
            entry[nb] += 1.0  # +Inf / total count
            entry[nb + 1] += duration_s  # _sum
        finally:
            if lock is not None:
                lock.release()

    def render_prometheus(self) -> str:
        """Render current metrics in Prometheus text exposition format (0.0.4)."""
        lines: list[str] = [
            "# HELP gobstopper_http_requests_in_flight Current number of in-flight HTTP requests.",
            "# TYPE gobstopper_http_requests_in_flight gauge",
            f"gobstopper_http_requests_in_flight {self.in_flight}",
            "# HELP gobstopper_http_requests_total Total HTTP requests handled.",
            "# TYPE gobstopper_http_requests_total counter",
        ]
        for (method, route, status), count in sorted(self._req_counts.items()):
            m = _escape_prom_label(method)
            r = _escape_prom_label(route)
            s = _escape_prom_label(status)
            lines.append(
                f'gobstopper_http_requests_total{{method="{m}",route="{r}",status="{s}"}} {count}'
            )

        lines.append(
            "# HELP gobstopper_http_request_duration_seconds HTTP request duration in seconds."
        )
        lines.append("# TYPE gobstopper_http_request_duration_seconds histogram")
        buckets = self.buckets
        nb = len(buckets)
        for (method, route), entry in sorted(self._dur_hist.items()):
            m = _escape_prom_label(method)
            r = _escape_prom_label(route)
            for i, upper in enumerate(buckets):
                lines.append(
                    f'gobstopper_http_request_duration_seconds_bucket{{method="{m}",route="{r}",le="{upper:g}"}} {int(entry[i])}'
                )
            total_count = int(entry[nb])
            lines.append(
                f'gobstopper_http_request_duration_seconds_bucket{{method="{m}",route="{r}",le="+Inf"}} {total_count}'
            )
            lines.append(
                f'gobstopper_http_request_duration_seconds_sum{{method="{m}",route="{r}"}} {entry[nb + 1]:.6f}'
            )
            lines.append(
                f'gobstopper_http_request_duration_seconds_count{{method="{m}",route="{r}"}} {total_count}'
            )

        return "\n".join(lines) + "\n"

    def mount_metrics(
        self,
        app: Any,
        path: str = "/metrics",
        *,
        auth_token: str | None = None,
    ) -> None:
        """Mount a Prometheus scrape endpoint on ``app``."""
        self.exclude_paths = frozenset((*self.exclude_paths, path))

        @app.get(path)
        async def _prometheus_metrics(request: Any) -> Response:
            if auth_token is not None:
                auth_header = request.headers.get("authorization", "")
                provided = (
                    auth_header[7:].strip()
                    if auth_header.lower().startswith("bearer ")
                    else ""
                )
                if not hmac.compare_digest(provided, auth_token):
                    return JSONResponse({"error": "Unauthorized"}, status=401)
            return Response(
                self.render_prometheus(),
                status=200,
                content_type="text/plain; version=0.0.4; charset=utf-8",
            )

    async def __call__(self, request: Any, next_handler: Any) -> Any:
        # 1. W3C traceparent parsing / generation
        traceparent_out: str | None = None
        if self.enable_tracing:
            parsed = parse_traceparent(request.headers.get("traceparent"))
            if parsed is not None:
                trace_id, _parent_span_id, flags = parsed
            else:
                trace_id = os.urandom(16).hex()
                flags = "01"
            span_id = os.urandom(8).hex()
            request.trace_id = trace_id
            request.span_id = span_id
            traceparent_out = f"00-{trace_id}-{span_id}-{flags}"

        path = request.path
        track_metrics = self.enable_metrics and path not in self.exclude_paths
        start = time.perf_counter()
        if track_metrics:
            self.in_flight += 1

        status = 500
        otel_cm = None
        otel_span = None
        if self._tracer is not None:
            otel_cm = self._tracer.start_as_current_span(
                f"{request.method} {request.url_rule or path}",
                kind=_OtelSpanKind.SERVER,
            )
            otel_span = otel_cm.__enter__()
            otel_span.set_attribute("http.request.method", request.method)
            otel_span.set_attribute("url.path", path)
            if request.url_rule:
                otel_span.set_attribute("http.route", request.url_rule)

        try:
            response = await next_handler(request)
            status = getattr(response, "status", 200)
            if (
                self.expose_trace_header
                and traceparent_out is not None
                and hasattr(response, "headers")
            ):
                response.headers["traceparent"] = traceparent_out
            if otel_span is not None:
                otel_span.set_attribute("http.response.status_code", status)
                if status >= 500:
                    otel_span.set_status(_OtelStatus(_OtelStatusCode.ERROR))
            return response
        except Exception as exc:
            if otel_span is not None:
                otel_span.record_exception(exc)
                otel_span.set_status(_OtelStatus(_OtelStatusCode.ERROR, str(exc)))
            raise
        finally:
            duration_s = time.perf_counter() - start
            if otel_cm is not None:
                otel_cm.__exit__(None, None, None)
            if track_metrics:
                self.in_flight = max(0, self.in_flight - 1)
                route_label = request.url_rule or "UNMATCHED"
                self._record_metrics(request.method, route_label, status, duration_s)
            if self.access_log and path not in self.exclude_paths:
                record = {
                    "event": "http_request",
                    "method": request.method,
                    "path": path,
                    "route": request.url_rule or "UNMATCHED",
                    "status": status,
                    "duration_ms": round(duration_s * 1000.0, 3),
                    "trace_id": request.trace_id,
                    "span_id": request.span_id,
                    "request_id": request._id,
                    "client_ip": request.client_ip,
                }
                log.info(msgspec.json.encode(record).decode("utf-8"))
