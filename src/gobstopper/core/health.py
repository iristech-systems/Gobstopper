"""
Built-in health / readiness endpoints for container orchestration.

Routes
------
GET /health  — liveness probe: always 200 if the process is alive.
GET /ready   — readiness probe: 200 when all subsystems are operational,
               503 when any subsystem reports a problem.

Both endpoints are intentionally public (no auth) following the standard
Kubernetes / Docker-health-probe pattern.
"""

import asyncio
import inspect
from importlib.metadata import version, PackageNotFoundError

from ..core.blueprint import Blueprint
from ..http.request import Request
from ..http.response import JSONResponse

health_bp = Blueprint("health")

try:
    _CACHED_APP_VERSION = version("gobstopper")
except PackageNotFoundError:
    _CACHED_APP_VERSION = "dev"


def _app_version() -> str:
    return _CACHED_APP_VERSION


@health_bp.get("/health")
async def liveness(request: Request):
    """Liveness probe — always 200 if the process is alive."""
    return JSONResponse({"status": "ok", "version": _CACHED_APP_VERSION})


@health_bp.get("/ready")
async def readiness(request: Request):
    """Readiness probe — checks draining state, startup completion, and custom checks."""
    app = request.app
    checks: dict[str, str] = {}
    degraded = False

    if not getattr(app, "_accepting_requests", True):
        checks["server"] = "draining"
        degraded = True
    elif not getattr(app, "_startup_complete", True):
        checks["server"] = "starting"
        degraded = True
    else:
        checks["server"] = "ok"

    # Task queue check
    task_queue = getattr(app, "task_queue", None)
    if task_queue is not None:
        try:
            if getattr(task_queue, "_db", None) is None and not getattr(task_queue, "_initialized", True):
                raise RuntimeError("queue not initialised")
            checks["tasks"] = "ok"
        except Exception as exc:
            checks["tasks"] = f"error: {exc}"
            degraded = True

    # User-registered async/sync readiness checks (e.g. Postgres, Redis, upstream health)
    custom_checks = getattr(app, "_readiness_checks", None) or []
    if custom_checks:
        async def _run_one(name: str, fn, timeout: float):
            try:
                res = fn()
                if inspect.isawaitable(res):
                    res = await asyncio.wait_for(res, timeout=timeout)
                if res is False:
                    return name, "failed", True
                return name, "ok", False
            except asyncio.TimeoutError:
                return name, f"timeout ({timeout}s)", True
            except Exception as exc:
                return name, f"error: {type(exc).__name__}", True

        results = await asyncio.gather(
            *(_run_one(name, fn, timeout) for name, fn, timeout in custom_checks)
        )
        for name, state, failed in results:
            checks[name] = state
            if failed:
                degraded = True

    status = "degraded" if degraded else "ok"
    http_status = 503 if degraded else 200
    return JSONResponse({"status": status, "checks": checks}, status=http_status)
