"""Regression tests for v0.6.1 SonarQube quality, reliability, and security fixes."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import os
import tempfile
from typing import TypedDict

import pytest

from gobstopper import Gobstopper
from gobstopper.cache import CacheFacade, MemoryCacheStore
from gobstopper.cli.main import detect_local_ip
from gobstopper.core.schemas import parse_docstring_sections
from gobstopper.extensions.mcp.embedding import (
    KnowledgeMCP,
    PipelineStep,
    RunStatus,
    StepResult,
)
from gobstopper.extensions.openapi.adapters_dataclasses import DataclassesAdapter
from gobstopper.extensions.openapi.adapters_typeddict import TypedDictAdapter
from gobstopper.extensions.openapi.typing_adapters import TypeRegistry
from gobstopper.tasks.queue import TaskQueue
from gobstopper.templates.validator import TemplateEngine, TemplateValidator
from gobstopper.testing import TestClient


@dc.dataclass
class _Node:
    name: str
    count: int = 1
    child: _Node | None = None


class _ItemTD(TypedDict, total=False):
    id: int
    label: str


class _RequiredTD(TypedDict):
    id: int
    name: str


def test_parse_docstring_sections_google_and_sphinx():
    google_doc = """Fetch an item.

    Args:
        item_id (int): The item identifier
            continued on next line.
        active: Whether item is active.

    Returns:
        dict: The item payload.
    """
    summary, desc, params = parse_docstring_sections(google_doc)
    assert summary == "Fetch an item."
    assert "Fetch an item." in desc
    assert params == {
        "item_id": "The item identifier continued on next line.",
        "active": "Whether item is active.",
    }

    sphinx_doc = """Lookup user.

    :param user_id: Unique user ID
    :param include_roles: Include RBAC roles
    :return: User dict
    """
    s2, d2, p2 = parse_docstring_sections(sphinx_doc)
    assert s2 == "Lookup user."
    assert ":param" not in d2
    assert p2 == {"user_id": "Unique user ID", "include_roles": "Include RBAC roles"}
    assert parse_docstring_sections(None) == ("", "", {})


def test_openapi_dataclass_and_typeddict_adapters_cycle_safe():
    reg = TypeRegistry()
    dc_adapter = DataclassesAdapter()
    td_adapter = TypedDictAdapter()

    assert dc_adapter.can_handle(_Node)
    assert not dc_adapter.can_handle(int)
    ref1 = dc_adapter.to_json_schema(_Node, reg)
    ref2 = dc_adapter.to_json_schema(_Node, reg)
    assert ref1 == ref2
    assert "$ref" in ref1

    assert td_adapter.can_handle(_ItemTD)
    assert not td_adapter.can_handle(str)
    td_ref1 = td_adapter.to_json_schema(_ItemTD, reg)
    td_ref2 = td_adapter.to_json_schema(_ItemTD, reg)
    assert td_ref1 == td_ref2
    assert "$ref" in td_ref1

    req_ref = td_adapter.to_json_schema(_RequiredTD, reg)
    assert "$ref" in req_ref
    req_schema = reg.components[req_ref["$ref"].split("/")[-1]]
    assert set(req_schema["required"]) == {"id", "name"}


def test_template_validator_autoescape_and_linear_patterns(tmp_path):
    validator = TemplateValidator()
    if validator.jinja_env is not None:
        assert validator.jinja_env.autoescape is True

    # Engine detection
    assert validator._detect_engine("{{ x | safe }}{% endif %}", "view.html") == TemplateEngine.TERA
    assert validator._detect_engine("{{ x | upper }}{% set a = 1 %}", "view.html") == TemplateEngine.JINJA2

    # Jinja2 inline-if & function call detection
    j_issues = validator._check_jinja2_patterns("{{ a if b else c }}\n{{ now() }}")
    assert any("Inline if" in i.message for i in j_issues)
    assert any("Function call" in i.message for i in j_issues)

    # Tera 'is' test & old default filter detection
    t_issues = validator._check_tera_patterns(
        "{% if x is defined %}{{ name | default('anon') }}{% endif %}"
    )
    assert any("'is' test" in i.message for i in t_issues)
    assert any("Old default filter" in i.message for i in t_issues)

    # Valid Tera template passes cleanly
    clean_file = tmp_path / "clean.tera"
    clean_file.write_text("{% if ok %}{{ title | default(value='hi') }}{% endif %}", encoding="utf-8")
    res = validator.validate_file(str(clean_file))
    assert res.is_valid


def test_detect_local_ip_no_hardcoded_public_ip(monkeypatch):
    # Should return a string IP or None without raising
    result = detect_local_ip()
    assert result is None or isinstance(result, str)

    # Exercise optional GOBSTOPPER_PROBE_HOST fallback with loopback and OSError path
    import socket

    def _fail_getaddrinfo(*_args, **_kwargs):
        raise OSError("no dns")

    monkeypatch.setattr(socket, "getaddrinfo", _fail_getaddrinfo)
    monkeypatch.setenv("GOBSTOPPER_PROBE_HOST", "127.0.0.1")
    result2 = detect_local_ip()
    assert result2 == "127.0.0.1" or result2 is None

    monkeypatch.setenv("GOBSTOPPER_PROBE_HOST", "invalid..host..local")
    assert detect_local_ip() is None


def test_request_empty_body_returns_none_for_json_form_multipart():
    app = Gobstopper(__name__)

    @app.post("/json")
    async def handle_json(request):
        return {"val": await request.json()}

    @app.post("/form")
    async def handle_form(request):
        return {"val": await request.form()}

    @app.post("/multipart")
    async def handle_multipart(request):
        return {"val": await request.multipart()}

    client = TestClient(app)
    r1 = client.post("/json", data=b"", headers={"content-type": ""})
    assert r1.status == 200 and r1.json() == {"val": None}

    r2 = client.post("/form", data=b"", headers={"content-type": ""})
    assert r2.status == 200 and r2.json() == {"val": None}

    r3 = client.post("/form", data=b"", headers={"content-type": "text/plain"})
    assert r3.status == 200 and r3.json() == {"val": None}

    r4 = client.post("/multipart", data=b"", headers={"content-type": "text/plain"})
    assert r4.status == 200 and r4.json() == {"val": None}


def test_request_json_depth_form_and_multipart_parsing(monkeypatch):
    import msgspec

    import gobstopper.http.request as req_mod
    from gobstopper.http.errors import BodyValidationError, UnsupportedMediaType
    from gobstopper.http.response import JSONResponse

    class _ItemIn(msgspec.Struct):
        name: str
        qty: str = "1"

    app = Gobstopper(__name__)

    @app.post("/json-model")
    async def json_model(request):
        request.max_json_depth = 3
        try:
            item = await request.json(model=_ItemIn)
            return {"name": item.name, "qty": item.qty}
        except UnsupportedMediaType:
            return JSONResponse({"err": "media"}, status=415)
        except BodyValidationError as e:
            return JSONResponse({"err": str(e)}, status=422)

    @app.post("/json-raw")
    async def json_raw(request):
        request.max_json_depth = 2
        try:
            data = await request.json()
            return {"data": data}
        except BodyValidationError as e:
            return JSONResponse({"err": str(e)}, status=422)

    @app.post("/form-model")
    async def form_model(request):
        try:
            item = await request.form(model=_ItemIn)
            return {"name": item.name, "qty": item.qty}
        except UnsupportedMediaType:
            return JSONResponse({"err": "media"}, status=415)
        except BodyValidationError as e:
            return JSONResponse({"err": str(e)}, status=422)

    @app.post("/mp-model")
    async def mp_model(request):
        try:
            item = await request.multipart(model=_ItemIn)
            return {"name": item.name, "qty": item.qty}
        except BodyValidationError as e:
            return JSONResponse({"err": str(e)}, status=422)

    client = TestClient(app)

    # Exercise pure-Python _check_json_depth fallback (dict & list nesting)
    monkeypatch.setattr(req_mod, "_rs_check_json_depth", None)
    assert client._request("POST", "/json-model", body=b'{"name":"ok"}', headers={"content-type": "application/json"}).status == 200
    assert client._request("POST", "/json-model", body=b"", headers={"content-type": "application/json"}).status == 422
    assert client._request("POST", "/json-model", body=b"{bad", headers={"content-type": "application/json"}).status == 422
    assert client._request("POST", "/json-model", body=b"abc", headers={"content-type": "text/plain"}).status == 415
    assert client._request("POST", "/json-model", body=b"abc", headers={"content-type": ""}).status == 415
    assert client._request("POST", "/json-raw", body=b'{"a":{"b":{"c":1}}}', headers={"content-type": "application/json"}).status == 422
    assert client._request("POST", "/json-raw", body=b"[[[1]]]", headers={"content-type": "application/json"}).status == 422
    assert client._request("POST", "/json-raw", body=b'{"a":1}', headers={"content-type": "application/json"}).status == 200

    # Exercise form() with valid model, wrong content-type + body, and missing required field
    r_form = client._request(
        "POST",
        "/form-model",
        body=b"name=widget&qty=5",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert r_form.status == 200 and r_form.json() == {"name": "widget", "qty": "5"}
    assert client._request("POST", "/form-model", body=b"x=1", headers={"content-type": ""}).status == 415
    assert client._request("POST", "/form-model", body=b"x=1", headers={"content-type": "text/plain"}).status == 415
    assert client._request("POST", "/form-model", body=b"qty=5", headers={"content-type": "application/x-www-form-urlencoded"}).status == 422

    # Exercise multipart() with valid text fields and boundary errors
    mp_body = (
        b"--bound\r\n"
        b'Content-Disposition: form-data; name="name"\r\n\r\n'
        b"bolt\r\n"
        b"--bound\r\n"
        b'Content-Disposition: form-data; name="qty"\r\n\r\n'
        b"9\r\n"
        b"--bound--\r\n"
    )
    r_mp = client._request(
        "POST",
        "/mp-model",
        body=mp_body,
        headers={"content-type": "multipart/form-data; boundary=bound"},
    )
    assert r_mp.status == 200 and r_mp.json() == {"name": "bolt", "qty": "9"}
    assert client._request("POST", "/mp-model", body=b"x", headers={"content-type": "multipart/form-data"}).status == 422
    assert client._request("POST", "/mp-model", body=b"no-boundary", headers={"content-type": "multipart/form-data; boundary=bound"}).status == 422


@pytest.mark.asyncio
async def test_cache_facade_swr_tracks_background_refresh_tasks():
    cache = CacheFacade(
        l1=MemoryCacheStore(),
        cache_enabled=True,
        cache_swr_enabled=True,
    )
    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return f"v{calls}"

    # Seed entry that expires immediately but stays stale for 5s
    await cache.async_set("k1", "v0", ttl=0.001, stale_ttl=5.0)
    await asyncio.sleep(0.01)

    val = await cache.async_get_or_set("k1", loader, ttl=5.0, stale_ttl=10.0)
    assert val == "v0"
    # Wait for background refresh task to finish and auto-discard from _bg_tasks
    if cache._bg_tasks:
        await asyncio.gather(*list(cache._bg_tasks))
    assert len(cache._bg_tasks) == 0
    assert await cache.async_get("k1") == "v1"


@pytest.mark.asyncio
async def test_knowledge_mcp_pipeline_tracks_tasks_and_utc_timestamps():
    app = Gobstopper(__name__)
    kmcp = KnowledgeMCP(app, namespace="kb")

    for step in PipelineStep.ordered():
        @kmcp.step(step, retries=0)
        async def _ok_step(ctx, _s=step):
            return StepResult(output={"step": _s.value})

    res = await kmcp._mcp.server.handle_request(
        "tools/call",
        {
            "name": "kb_embed_pipeline_run",
            "arguments": {
                "tenant_id": "t1",
                "partner_id": "p1",
                "source": {"kind": "text", "value": "hello"},
                "idempotency_key": "idem-1",
                "options": {},
            },
        },
    )
    assert res is not None
    if kmcp._background_tasks:
        await asyncio.gather(*list(kmcp._background_tasks))
    assert len(kmcp._background_tasks) == 0
    run = next(iter(kmcp._runs.values()))
    assert run.status == RunStatus.SUCCEEDED
    assert run.completed_at is not None and "+00:00" in run.completed_at

    # Exercise failure, retry, and cancel paths
    app2 = Gobstopper(__name__)
    kmcp2 = KnowledgeMCP(app2, namespace="kb2")
    should_fail = True

    @kmcp2.step(PipelineStep.INGEST, retries=0)
    async def _flaky_ingest(ctx):
        if should_fail:
            raise RuntimeError("ingest error")
        return StepResult(output={"ok": True})

    for step in PipelineStep.ordered()[1:]:
        @kmcp2.step(step, retries=0)
        async def _rest(ctx, _s=step):
            return StepResult(output={"step": _s.value})

    await kmcp2._mcp.server.handle_request(
        "tools/call",
        {
            "name": "kb2_embed_pipeline_run",
            "arguments": {
                "tenant_id": "t1",
                "partner_id": "p1",
                "source": {"kind": "text", "value": "fail-then-retry"},
                "idempotency_key": "idem-2",
                "options": {},
            },
        },
    )
    if kmcp2._background_tasks:
        await asyncio.gather(*list(kmcp2._background_tasks))
    run2 = next(iter(kmcp2._runs.values()))
    assert run2.status == RunStatus.FAILED

    # Retry now that ingest succeeds
    should_fail = False
    await kmcp2._mcp.server.handle_request(
        "tools/call",
        {
            "name": "kb2_embed_pipeline_retry",
            "arguments": {"pipeline_run_id": run2.run_id},
        },
    )
    if kmcp2._background_tasks:
        await asyncio.gather(*list(kmcp2._background_tasks))
    assert run2.status == RunStatus.SUCCEEDED

    # Cancel a pending run
    run2.status = RunStatus.PENDING
    await kmcp2._mcp.server.handle_request(
        "tools/call",
        {
            "name": "kb2_embed_pipeline_cancel",
            "arguments": {"pipeline_run_id": run2.run_id},
        },
    )
    assert run2.status == RunStatus.CANCELLED
    assert run2.completed_at is not None and "+00:00" in run2.completed_at


@pytest.mark.asyncio
async def test_task_queue_worker_event_wait_and_clean_cancellation():
    orig = os.getcwd()
    with tempfile.TemporaryDirectory() as tmpdir:
        os.chdir(tmpdir)
        try:
            q = TaskQueue(enabled=True)

            @q.register_task("double", "default")
            async def double(x: int) -> int:
                return x * 2

            await q.start_workers("default", worker_count=1, skip_worker_check=True)
            tid = await q.add_task("double", "default", x=21)
            info = None
            for _ in range(40):
                info = await q.get_task_info(tid)
                if info and info.status.value == "success":
                    break
                await asyncio.sleep(0.05)
            assert info is not None and info.result == 42
            await q.shutdown()
        finally:
            os.chdir(orig)
