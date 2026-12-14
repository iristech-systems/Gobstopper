"""Regression tests verifying base `gobstopper` works with zero optional extras."""

from __future__ import annotations

import subprocess
import sys

import pytest


def test_base_import_and_core_stack_without_any_optional_extras():
    """Simulate a clean `pip install gobstopper` with all optional extras absent."""
    script = """
import sys

blocked = {
    "surrealdb",
    "surrealengine",
    "duckdb",
    "jinja2",
    "click",
    "pyecharts",
    "psutil",
    "aiohttp",
    "redis",
    "asyncpg",
    "opentelemetry",
    "sentry_sdk",
    "anyio",
    "httpx",
}

class _Blocker:
    def find_spec(self, fullname, path, target=None):
        if fullname.split(".")[0] in blocked:
            raise ModuleNotFoundError(f"Blocked optional dep: {fullname}", name=fullname)
        return None

sys.meta_path.insert(0, _Blocker())

import gobstopper
from gobstopper import Gobstopper, ObservabilityMiddleware, SentryMiddleware, CompressionMiddleware
from gobstopper.extensions.openapi import attach_openapi
from gobstopper.extensions.mcp import MCP
from gobstopper.testing import TestClient

app = Gobstopper(__name__)
app.add_middleware(ObservabilityMiddleware(), priority=98)
app.add_middleware(SentryMiddleware(), priority=96)
app.add_middleware(CompressionMiddleware(), priority=70)

@app.get("/ping")
async def ping(request):
    return {"ok": True, "version": gobstopper.__version__}

attach_openapi(app)
mcp = MCP(app, name="base")
mcp.mount(app, path="/mcp")

resp = TestClient(app).get("/ping")
assert resp.status == 200
assert resp.json()["ok"] is True

try:
    gobstopper.SurrealEventStore()
    raise AssertionError("Expected ImportError when surrealengine is absent")
except ImportError as exc:
    assert "gobstopper[eda]" in str(exc)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_surreal_event_store_raises_helpful_error_when_unavailable(monkeypatch):
    import gobstopper.eda.surreal_store as ss

    monkeypatch.setattr(ss, "_SURREAL_AVAILABLE", False)
    with pytest.raises(ImportError, match=r"gobstopper\[eda\]"):
        ss.SurrealEventStore()
    with pytest.raises(ImportError, match=r"gobstopper\[eda\]"):
        ss._build_event_model("gob_events")
