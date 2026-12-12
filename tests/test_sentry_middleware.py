"""Tests for native RSGI SentryMiddleware, init_sentry, and capture_task_exception."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from typing import Any

import pytest

from gobstopper import Gobstopper, ObservabilityMiddleware, SentryMiddleware
from gobstopper.http.errors import HTTPException
from gobstopper.middleware.sentry import (
    capture_task_exception,
    init_sentry,
)
from gobstopper.testing import TestClient


class _FakeScope:
    def __init__(self) -> None:
        self.tags: dict[str, Any] = {}
        self.contexts: dict[str, dict[str, Any]] = {}

    def set_tag(self, key: str, value: Any) -> None:
        self.tags[key] = value

    def set_context(self, key: str, value: dict[str, Any]) -> None:
        self.contexts[key] = value


class _FakeTransaction:
    def __init__(self, op: str, name: str, source: str | None = None, headers: dict[str, str] | None = None) -> None:
        self.op = op
        self.name = name
        self.source = source
        self.headers = headers or {}
        self.http_status: int | None = None
        self.tags: dict[str, Any] = {}

    def set_http_status(self, status: int) -> None:
        self.http_status = status

    def set_tag(self, key: str, value: Any) -> None:
        self.tags[key] = value


class _FakeSentrySDK:
    """In-memory stub mirroring sentry-sdk v2 API."""

    def __init__(self) -> None:
        self.init_calls: list[dict[str, Any]] = []
        self.scopes: list[_FakeScope] = []
        self.transactions: list[_FakeTransaction] = []
        self.captured: list[BaseException] = []
        self.messages: list[tuple[str, str | None]] = []

    def init(self, **kwargs: Any) -> None:
        self.init_calls.append(kwargs)

    @contextmanager
    def isolation_scope(self):
        scope = _FakeScope()
        self.scopes.append(scope)
        yield scope

    def continue_trace(
        self,
        headers: dict[str, str],
        *,
        op: str,
        name: str,
        source: str = "url",
    ) -> _FakeTransaction:
        return _FakeTransaction(op=op, name=name, source=source, headers=dict(headers))

    @contextmanager
    def start_transaction(self, transaction: _FakeTransaction | None = None, **kwargs: Any):
        tx = transaction if transaction is not None else _FakeTransaction(
            op=kwargs.get("op", ""), name=kwargs.get("name", "")
        )
        self.transactions.append(tx)
        yield tx

    def capture_exception(self, exc: BaseException) -> str:
        self.captured.append(exc)
        return f"evt-{len(self.captured)}"

    def capture_message(self, message: str, *, level: str | None = None) -> str:
        self.messages.append((message, level))
        return f"msg-{len(self.messages)}"


class _FakeSentrySDKv1:
    """Stub mimicking sentry-sdk v1 (push_scope, no continue_trace, tag-only tx)."""

    def __init__(self) -> None:
        self.scopes: list[_FakeScope] = []
        self.captured: list[BaseException] = []
        self.tx_tags: list[dict[str, Any]] = []

    @contextmanager
    def push_scope(self):
        scope = _FakeScope()
        self.scopes.append(scope)
        yield scope

    @contextmanager
    def start_transaction(self, **kwargs: Any):
        class _TagOnlyTx:
            def __init__(self, sink: list[dict[str, Any]]) -> None:
                self._sink = sink
                self.tags: dict[str, Any] = {}
                self._sink.append(self.tags)

            def set_tag(self, key: str, value: Any) -> None:
                self.tags[key] = value

        yield _TagOnlyTx(self.tx_tags)

    def capture_exception(self, exc: BaseException) -> str:
        self.captured.append(exc)
        return "v1-evt"


def test_sentry_middleware_passthrough_when_sdk_missing():
    mw = SentryMiddleware(sdk=None)
    # Explicitly clear SDK in case real sentry-sdk is installed in the environment
    mw._sdk = None

    app = Gobstopper(__name__)
    app.add_middleware(mw)

    @app.get("/ping")
    async def ping(request):
        return {"ok": True}

    resp = TestClient(app).get("/ping")
    assert resp.status == 200
    assert resp.json() == {"ok": True}


def test_sentry_middleware_require_sdk_raises_when_missing(monkeypatch):
    import gobstopper.middleware.sentry as sentry_mod

    monkeypatch.setattr(sentry_mod, "_sentry_sdk", None)
    with pytest.raises(ImportError, match="sentry-sdk"):
        SentryMiddleware(require_sdk=True)
    with pytest.raises(ImportError, match="sentry-sdk"):
        init_sentry(dsn="https://example@sentry.io/1")
    assert capture_task_exception(RuntimeError("boom")) is None


def test_sentry_middleware_traces_and_sanitizes_headers():
    sdk = _FakeSentrySDK()
    app = Gobstopper(__name__)
    app.add_middleware(ObservabilityMiddleware(enable_tracing=True), priority=98)
    app.add_middleware(
        SentryMiddleware(sdk=sdk, tags={"service": "billing"}),
        priority=96,
    )

    @app.get("/users/<int:user_id>")
    async def get_user(request, user_id: int):
        return {"user_id": user_id}

    client = TestClient(app)
    resp = client.get(
        "/users/42?expand=roles",
        headers={
            "Authorization": "Bearer super-secret-token",
            "Cookie": "sid=abc123",
            "X-API-Key": "k-secret",
            "X-Request-Source": "web",
            "sentry-trace": "1234567890abcdef1234567890abcdef-1234567890abcdef-1",
            "baggage": "sentry-environment=prod",
        },
    )
    assert resp.status == 200
    assert len(sdk.scopes) == 1
    assert len(sdk.transactions) == 1
    assert sdk.captured == []

    tx = sdk.transactions[0]
    assert tx.op == "http.server"
    assert tx.name == "GET /users/<int:user_id>"
    assert tx.source == "route"
    assert tx.http_status == 200
    assert "sentry-trace" in {k.lower() for k in tx.headers}

    scope = sdk.scopes[0]
    assert scope.tags["http.method"] == "GET"
    assert scope.tags["http.route"] == "/users/<int:user_id>"
    assert scope.tags["http.status_code"] == "200"
    assert scope.tags["service"] == "billing"
    assert "trace_id" in scope.tags

    req_ctx = scope.contexts["request"]
    headers = {k.lower(): v for k, v in req_ctx["headers"].items()}
    assert headers["authorization"] == "[Filtered]"
    assert headers["cookie"] == "[Filtered]"
    assert headers["x-api-key"] == "[Filtered]"
    assert headers["x-request-source"] == "web"
    assert "client_ip" not in req_ctx
    assert req_ctx["query_string"] == "expand=roles"


def test_sentry_middleware_send_default_pii_and_exclude_paths():
    sdk = _FakeSentrySDK()
    app = Gobstopper(__name__)
    app.add_middleware(
        SentryMiddleware(
            sdk=sdk,
            send_default_pii=True,
            exclude_paths=("/health", "/ready", "/metrics"),
        ),
        priority=96,
    )

    @app.get("/whoami")
    async def whoami(request):
        return {"ok": True}

    client = TestClient(app)
    # /health is excluded -> no scope or transaction created
    r_health = client.get("/health")
    assert r_health.status == 200
    assert len(sdk.scopes) == 0

    r_who = client.get(
        "/whoami",
        headers={"Cookie": "sid=visible", "Authorization": "Bearer hidden"},
    )
    assert r_who.status == 200
    assert len(sdk.scopes) == 1
    req_ctx = sdk.scopes[0].contexts["request"]
    headers = {k.lower(): v for k, v in req_ctx["headers"].items()}
    assert headers["cookie"] == "sid=visible"
    assert headers["authorization"] == "[Filtered]"
    assert "client_ip" in req_ctx


def test_sentry_middleware_captures_500_and_5xx_http_exception_but_skips_4xx():
    sdk = _FakeSentrySDK()
    app = Gobstopper(__name__)
    app.add_middleware(
        SentryMiddleware(sdk=sdk, capture_5xx_responses=True),
        priority=96,
    )

    @app.get("/boom")
    async def boom(request):
        raise ValueError("database exploded")

    @app.get("/not-found-exc")
    async def not_found_exc(request):
        raise HTTPException(404, "missing")

    @app.get("/bad-gateway")
    async def bad_gateway(request):
        raise HTTPException(502, "upstream down")

    client = TestClient(app, raise_server_errors=False)

    r_boom = client.get("/boom")
    assert r_boom.status == 500
    assert len(sdk.captured) == 1
    assert isinstance(sdk.captured[0], ValueError)
    assert sdk.transactions[-1].http_status == 500
    assert sdk.messages == []

    r_404 = client.get("/not-found-exc")
    assert r_404.status == 404
    assert len(sdk.captured) == 1  # 404 not reported to Sentry
    assert sdk.messages == []
    assert sdk.transactions[-1].http_status == 404

    r_502 = client.get("/bad-gateway")
    assert r_502.status == 502
    assert len(sdk.messages) == 1
    assert sdk.messages[0] == ("HTTP 502 response on GET /bad-gateway", "error")
    assert sdk.transactions[-1].http_status == 502


@pytest.mark.asyncio
async def test_sentry_middleware_direct_http_and_validation_exceptions():
    from gobstopper.http.errors import (
        BodyValidationError,
        RequestTooLarge,
        UnsupportedMediaType,
    )

    sdk = _FakeSentrySDK()
    mw = SentryMiddleware(sdk=sdk)

    class _Req:
        method = "POST"
        path = "/items"
        url_rule = "/items"
        headers = {}
        id = "r-2"

    for exc_factory, expected_exc, expected_status in (
        (lambda: BodyValidationError("bad"), BodyValidationError, 422),
        (lambda: UnsupportedMediaType("bad"), UnsupportedMediaType, 415),
        (lambda: RequestTooLarge("big"), RequestTooLarge, 413),
        (lambda: HTTPException(403, "denied"), HTTPException, 403),
    ):
        async def _raise_4xx(req, _factory=exc_factory):
            raise _factory()

        with pytest.raises(expected_exc):
            await mw(_Req(), _raise_4xx)
        assert sdk.transactions[-1].http_status == expected_status
        assert sdk.captured == []

    async def _raise_503(req):
        raise HTTPException(503, "down")

    with pytest.raises(HTTPException):
        await mw(_Req(), _raise_503)
    assert sdk.transactions[-1].http_status == 503
    assert len(sdk.captured) == 1
    assert isinstance(sdk.captured[0], HTTPException)


@pytest.mark.asyncio
async def test_sentry_middleware_v1_fallback_and_cancelled_error_not_captured():
    sdk_v1 = _FakeSentrySDKv1()
    mw = SentryMiddleware(sdk=sdk_v1)

    class _DummyReq:
        method = "POST"
        path = "/jobs"
        url_rule = None
        headers = {"x-test": "1"}
        id = "req-1"

    async def _ok_next(req):
        class _Resp:
            status = 201
        return _Resp()

    resp = await mw(_DummyReq(), _ok_next)
    assert resp.status == 201
    assert sdk_v1.tx_tags[-1]["http.status_code"] == 201

    async def _cancel_next(req):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await mw(_DummyReq(), _cancel_next)
    assert sdk_v1.captured == []


def test_init_sentry_and_capture_task_exception():
    sdk = _FakeSentrySDK()
    mw = init_sentry(
        dsn="https://public@o0.ingest.sentry.io/1",
        environment="production",
        release="gobstopper@0.6.1",
        traces_sample_rate=0.25,
        tags={"region": "us-east-1"},
        sdk=sdk,
    )
    assert isinstance(mw, SentryMiddleware)
    assert mw.enable_tracing is True
    assert sdk.init_calls == [
        {
            "dsn": "https://public@o0.ingest.sentry.io/1",
            "environment": "production",
            "release": "gobstopper@0.6.1",
            "traces_sample_rate": 0.25,
            "send_default_pii": False,
        }
    ]

    err = RuntimeError("task failed")
    evt_id = capture_task_exception(
        err,
        task_name="send_invoice",
        task_id="t-123",
        category="billing",
        extra={"attempt": 3},
        sdk=sdk,
    )
    assert evt_id == "evt-1"
    assert sdk.captured == [err]
    scope = sdk.scopes[-1]
    assert scope.tags == {
        "task.name": "send_invoice",
        "task.id": "t-123",
        "task.category": "billing",
    }
    assert scope.contexts["task"] == {"attempt": 3}


@pytest.mark.asyncio
async def test_sentry_middleware_tracing_disabled_and_minimal_sdk():
    class _MinimalSDK:
        def __init__(self) -> None:
            self.captured: list[BaseException] = []

        def capture_exception(self, exc: BaseException) -> str:
            self.captured.append(exc)
            return "min-1"

    min_sdk = _MinimalSDK()
    mw = SentryMiddleware(sdk=min_sdk, enable_tracing=False)

    class _BareReq:
        method = "GET"
        path = "/bare"
        headers = None

    async def _ok(req):
        class _R:
            status = 200
        return _R()

    resp = await mw(_BareReq(), _ok)
    assert resp.status == 200
    assert min_sdk.captured == []
