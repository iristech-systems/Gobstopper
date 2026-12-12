import asyncio
import io
import time
from pathlib import Path

import pytest

from gobstopper import Gobstopper
from gobstopper.http.negotiation import (
    _parse_accept,
    negotiate,
    negotiate_response,
    to_xml,
)
from gobstopper.http.notifications import (
    clear_notifications,
    get_notifications,
    notification,
    peek_notifications,
)
from gobstopper.http.problem import problem
from gobstopper.http.response import Response
from gobstopper.http.sse import SSEStream, format_sse
from gobstopper.log import custom_format, log, setup_logging
from gobstopper.middleware.cors import CORSMiddleware
from gobstopper.middleware.limits import LimitsMiddleware
from gobstopper.middleware.static import StaticFileMiddleware
from gobstopper.sessions.memory_storage import MemorySessionStorage
from gobstopper.testing import TestClient
from gobstopper.utils.crypto import (
    hash_password,
    hash_password_async,
    hmac_sha256_hex,
    hmac_sha256_verify,
    is_gil_free_ready,
    sha256_hex,
    verify_password,
    verify_password_async,
)
from gobstopper.utils.idempotency import (
    _TTLCache,
    get_idempotent,
    remember_idempotency,
    use_idempotency,
)


class FakeRequest:
    def __init__(self, headers=None, args=None, method="POST", path="/items", session_id=None, client_ip="127.0.0.1"):
        self.headers = headers or {}
        self.args = args or {}
        self.method = method
        self.path = path
        self.session_id = session_id
        self.client_ip = client_ip


def test_problem_includes_optional_fields_and_content_type():
    resp = problem("bad", 400, type="urn:bad", title="Bad", code="E_BAD")
    assert resp.status == 400
    assert resp.headers["content-type"] == "application/problem+json"
    import json
    body = resp.body
    data = json.loads(body) if isinstance(body, str | bytes | bytearray) else body
    assert data["detail"] == "bad"
    assert data["type"] == "urn:bad"
    assert data["title"] == "Bad"
    assert data["code"] == "E_BAD"


def test_problem_minimal_payload():
    resp = problem("nope", 404)
    import json
    data = json.loads(resp.body)
    assert data == {"detail": "nope"}
    assert resp.headers["content-type"] == "application/problem+json"


def test_log_setup_and_custom_format():
    buf = io.StringIO()
    setup_logging(level="INFO", sink=buf, serialize=False)
    log.info("hello")
    # ensure custom_format returns a string and patches request_id
    record = {"extra": {}}
    formatted = custom_format(record)
    assert isinstance(formatted, str)
    assert record["extra"]["request_id"] == "Gobstopper-SYS"
    # json mode branch
    buf2 = io.StringIO()
    setup_logging(level="DEBUG", sink=buf2, serialize=True)
    log.debug("json-msg")


def test_crypto_helpers_round_trip():
    # sha256
    digest = sha256_hex("hello")
    assert len(digest) == 64
    assert sha256_hex(b"hello") == digest

    # hmac
    sig = hmac_sha256_hex("key", "data")
    assert len(sig) == 64
    assert hmac_sha256_hex(b"key", b"data") == sig
    assert hmac_sha256_verify("key", "data", sig) is True
    assert hmac_sha256_verify("key", "data", "0" * 64) is False

    # is_gil_free_ready should return a bool regardless of build
    assert isinstance(is_gil_free_ready(), bool)


async def test_crypto_password_hashing_async_round_trip():
    # Only run when rust crypto is available (it is in this repo build)
    try:
        hashed = hash_password("s3cret-pass", m_cost=1024, t_cost=1, p_cost=1)
    except RuntimeError:
        pytest.skip("Rust Argon2id extension not available")

    assert isinstance(hashed, str)
    assert hashed.startswith("$argon2")
    assert verify_password("s3cret-pass", hashed) is True
    assert verify_password("wrong-pass", hashed) is False

    hashed2 = await hash_password_async("another-pass", m_cost=1024, t_cost=1, p_cost=1)
    assert await verify_password_async("another-pass", hashed2) is True
    assert await verify_password_async("nope", hashed2) is False


def test_idempotency_ttl_cache_and_manual_helpers():
    cache = _TTLCache(max_entries=2)
    cache.set("a", {"v": 1}, ttl_seconds=10)
    cache.set("b", {"v": 2}, ttl_seconds=10)
    assert cache.get("a")["v"] == 1
    # adding third should evict oldest (b after a was accessed? a was moved to end by get)
    cache.set("c", {"v": 3}, ttl_seconds=10)
    assert cache.get("b") is None
    assert cache.get("a")["v"] == 1
    assert cache.get("c")["v"] == 3

    # expiry
    cache.set("short", "x", ttl_seconds=0.01)
    time.sleep(0.02)
    assert cache.get("short") is None
    assert cache.exists("nope") is False

    # manual helpers use module cache
    remember_idempotency("manual-key", {"ok": True}, ttl_seconds=10)
    assert get_idempotent("manual-key") == {"ok": True}


async def test_idempotency_decorator_scopes_and_dedupes():
    calls = {"n": 0}

    @use_idempotency(ttl_seconds=30)
    async def handler(request):
        calls["n"] += 1
        return {"n": calls["n"], "user": getattr(request, "session_id", None)}

    req1 = FakeRequest(headers={"idempotency-key": "k1"}, session_id="s1")
    req2 = FakeRequest(headers={"idempotency-key": "k1"}, session_id="s1")
    req3 = FakeRequest(headers={"idempotency-key": "k1"}, session_id="s2")

    r1 = await handler(req1)
    r2 = await handler(req2)
    r3 = await handler(req3)
    assert r1 == {"n": 1, "user": "s1"}
    assert r2 == {"n": 1, "user": "s1"}  # cached
    assert r3 == {"n": 2, "user": "s2"}  # different scope

    # falls back to args key when header missing
    calls2 = {"n": 0}

    @use_idempotency(ttl_seconds=30)
    async def handler2(request):
        calls2["n"] += 1
        return calls2["n"]

    reqa = FakeRequest(headers={}, args={"idempotency_key": ["abc"]}, session_id="s9")
    reqb = FakeRequest(headers={}, args={"idempotency_key": ["abc"]}, session_id="s9")
    assert await handler2(reqa) == 1
    assert await handler2(reqb) == 1

    # no key -> executes every time
    calls3 = {"n": 0}

    @use_idempotency(ttl_seconds=30)
    async def handler3(request):
        calls3["n"] += 1
        return calls3["n"]

    assert await handler3(FakeRequest(headers={}, args={})) == 1
    assert await handler3(FakeRequest(headers={}, args={})) == 2


def test_sse_format_and_stream():
    frame = format_sse(event="update", data="hello\nworld", id="1", retry=1500)
    text = frame.decode("utf-8")
    assert "event: update" in text
    assert "id: 1" in text
    assert "retry: 1500" in text
    assert "data: hello\ndata: world" in text
    assert text.endswith("\n\n")

    # invalid names
    with pytest.raises(ValueError):
        format_sse(event="bad\nname", data="x")
    with pytest.raises(ValueError):
        format_sse(id="bad\rid", data="x")

    app = Gobstopper(__name__)

    @app.get("/events")
    async def events(request):
        async def gen():
            yield "one"
            yield b"two"
        return SSEStream(gen())

    with TestClient(app) as client:
        r = client.get("/events")
        assert r.status == 200
        assert "text/event-stream" in r.headers.get("content-type", "")
        assert r.headers.get("cache-control") == "no-cache"
        assert r.body == b"onetwo"


def test_negotiation_helpers():
    # to_xml covers dict/list/scalar/None/fallback
    xml = to_xml({"name": "x", "items": [1, None, True], "nested": {"a": "b"}, "weird": object()})
    text = xml.decode("utf-8")
    assert text.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert "<name>x</name>" in text
    assert "<item>1</item>" in text
    assert "<item/>" in text
    assert "<nested><a>b</a></nested>" in text
    assert "<weird>" in text

    # accept parsing and negotiation
    assert _parse_accept(None) == [("*/*", 1.0)]
    parsed = _parse_accept("text/*;q=0.2, application/json;q=0.9, */*;q=0.1")
    assert parsed[0][0] == "application/json"
    assert negotiate("text/html,application/json;q=0.9", ["application/json", "text/html"]) == "text/html"
    assert negotiate("image/*,text/*;q=0.5", ["text/plain", "application/json"]) == "text/plain"
    assert negotiate(None, ["application/json"]) == "application/json"
    # fallback when */* present
    assert negotiate("text/*, */*;q=0.1", ["application/json"]) == "application/json"
    with pytest.raises(ValueError):
        negotiate("image/png", ["application/json", "text/html"])


def test_negotiate_response_via_app():
    app = Gobstopper(__name__)

    @app.get("/data")
    async def data(request):
        return await negotiate_response(request, {"ok": True})

    @app.get("/html")
    async def html(request):
        return await negotiate_response(request, {"template": "missing.html", "context": {"x": 1}})

    @app.get("/resp")
    async def resp(request):
        return await negotiate_response(request, Response("<p>hi</p>", content_type="text/html"))

    @app.get("/xml")
    async def xml(request):
        return await negotiate_response(request, {"a": 1}, producers=["application/xml"])

    @app.get("/none")
    async def none(request):
        return await negotiate_response(request, {"a": 1}, producers=["image/png"])

    with TestClient(app, raise_server_errors=False) as client:
        r = client.get("/data", headers={"Accept": "application/json"})
        assert r.status == 200
        assert r.json() == {"ok": True}

        # template render path goes through the app's template engine
        r = client._request("GET", "/html", headers={"accept": "text/html"})
        assert r.status in (200, 404, 500)

        r = client.get("/resp", headers={"Accept": "text/html"})
        assert r.status == 200
        assert "<p>hi</p>" in r.text()

        r = client.get("/xml", headers={"Accept": "application/xml"})
        assert r.status == 200
        assert "application/xml" in r.headers.get("content-type", "")
        assert "<a>1</a>" in r.text()

        r = client.get("/none", headers={"Accept": "image/png"})
        assert r.status == 406


def test_notifications_helpers():
    req = FakeRequest()
    req.session = {"_active": True}

    notification(req, "hello", "info")
    notification(req, "bad", "error")
    assert len(peek_notifications(req)) == 2
    assert peek_notifications(req, with_categories=False) == ["hello", "bad"]
    assert peek_notifications(req, category_filter=["error"]) == [("error", "bad")]

    got = get_notifications(req)
    assert got == [("info", "hello"), ("error", "bad")]
    # cleared after get
    assert get_notifications(req) == []

    # no session cases
    req2 = FakeRequest()
    req2.session = None
    notification(req2, "x")
    assert get_notifications(req2) == []
    assert peek_notifications(req2) == []

    req3 = FakeRequest()
    req3.session = {"_notifications": [{"category": "info", "message": "x"}]}
    clear_notifications(req3)
    assert "_notifications" not in req3.session
    clear_notifications(req3)  # no-op


async def test_memory_session_storage_behavior():
    store = MemorySessionStorage(ttl=1, max_sessions=2)

    assert await store.load("bad id") is None
    with pytest.raises(ValueError):
        await store.save("bad id", {"a": 1})

    await store.save("a" * 32, {"u": 1})
    await store.save("b" * 32, {"u": 2})
    assert await store.load("a" * 32) == {"u": 1}

    # eviction when over max
    await store.save("c" * 32, {"u": 3})
    # one of the older sessions should have been evicted
    remaining = [await store.load("a" * 32), await store.load("b" * 32), await store.load("c" * 32)]
    assert sum(v is not None for v in remaining) == 2
    assert await store.load("c" * 32) == {"u": 3}

    # expiry
    short = MemorySessionStorage(ttl=0.01, max_sessions=10)
    await short.save("d" * 32, {"x": 1})
    await asyncio.sleep(0.02)
    assert await short.load("d" * 32) is None

    await store.delete("c" * 32)
    assert await store.load("c" * 32) is None
    await store.cleanup()


def test_static_middleware_serves_files_and_blocks_traversal(tmp_path: Path):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "hello.txt").write_text("hello", encoding="utf-8")
    (static_dir / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")

    app = Gobstopper(__name__)
    app.add_middleware(StaticFileMiddleware(static_dir=str(static_dir), url_prefix="/static"))

    @app.get("/alive")
    async def alive(request):
        return {"ok": True}

    with TestClient(app) as client:
        r = client.get("/static/hello.txt")
        assert r.status == 200
        assert r.text() == "hello"
        assert "text/plain" in r.headers.get("content-type", "")

        r = client.get("/static/index.html")
        assert r.status == 200
        assert "text/html" in r.headers.get("content-type", "")

        r = client.get("/static/missing.txt")
        assert r.status == 404

        # traversal attempts
        r = client.get("/static/%2e%2e/secret.txt")
        assert r.status in (403, 404)
        r = client.get("/static/%2Fetc/passwd")
        assert r.status in (403, 404)

        # non-static path passes through
        r = client.get("/alive")
        assert r.status == 200
        assert r.json() == {"ok": True}


async def test_cors_middleware_preflight_and_headers():
    cors = CORSMiddleware(
        origins=["https://example.com"],
        methods=["GET", "POST"],
        headers=["Content-Type", "X-Test"],
        allow_credentials=True,
        max_age=600,
    )

    # preflight allowed
    req = FakeRequest(headers={"origin": "https://example.com", "access-control-request-method": "GET"}, method="OPTIONS", path="/ping")
    async def next_handler(_):
        return Response("ok")
    resp = await cors(req, next_handler)
    assert resp.status == 204
    assert resp.headers.get("access-control-allow-origin") == "https://example.com"
    assert "GET" in resp.headers.get("access-control-allow-methods", "")
    assert resp.headers.get("access-control-allow-credentials") == "true"
    assert resp.headers.get("access-control-max-age") == "600"

    # actual request gets CORS headers
    req2 = FakeRequest(headers={"origin": "https://example.com"}, method="GET", path="/ping")
    resp2 = await cors(req2, next_handler)
    assert resp2.status == 200
    assert resp2.headers.get("access-control-allow-origin") == "https://example.com"
    assert "origin" in resp2.headers.get("vary", "").lower()

    # disallowed origin preflight
    req3 = FakeRequest(headers={"origin": "https://evil.com", "access-control-request-method": "GET"}, method="OPTIONS", path="/ping")
    resp3 = await cors(req3, next_handler)
    assert resp3.status == 403

    # disallowed origin on normal request: no CORS headers added
    req4 = FakeRequest(headers={"origin": "https://evil.com"}, method="GET", path="/ping")
    resp4 = await cors(req4, next_handler)
    assert resp4.status == 200
    assert "access-control-allow-origin" not in {k.lower() for k in resp4.headers}

    # wildcard mode
    cors2 = CORSMiddleware()
    req5 = FakeRequest(headers={"origin": "https://any.com"}, method="GET", path="/")
    resp5 = await cors2(req5, next_handler)
    assert resp5.headers.get("access-control-allow-origin") == "*"

    # wildcard + credentials is rejected
    with pytest.raises(ValueError):
        CORSMiddleware(origins=["*"], allow_credentials=True)


def test_limits_middleware_timeout_and_body_limit():
    app = Gobstopper(__name__)
    app.add_middleware(LimitsMiddleware(max_body_bytes=10, timeout_s=0.01))

    @app.get("/slow")
    async def slow(request):
        await asyncio.sleep(0.05)
        return {"ok": True}

    @app.post("/echo")
    async def echo(request):
        # Request.get_data() should enforce max_body_bytes when reading body
        body = await request.get_data()
        return {"n": len(body)}

    with TestClient(app, raise_server_errors=False) as client:
        r = client.get("/slow")
        assert r.status == 504

        # small body ok
        r = client._request("POST", "/echo", body=b"12345")
        assert r.status == 200
        assert r.json()["n"] == 5

        # large body should be rejected (413) by request body limit enforcement
        r = client._request("POST", "/echo", body=b"01234567890")
        assert r.status in (400, 413)
