"""Phase 1 P0 Security Regression Tests for Gobstopper."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace

import msgspec
import pytest

from gobstopper import (
    CORSMiddleware,
    FileResponse,
    Gobstopper,
    LimitsMiddleware,
    MemorySessionStorage,
    Response,
    SecurityMiddleware,
    StaticFileMiddleware,
    redirect,
    send_from_directory,
)
from gobstopper.extensions.datastar import Datastar
from gobstopper.http.errors import BodyValidationError, RequestTooLarge
from gobstopper.http.request import Request
from gobstopper.middleware.rust_static import RustStaticMiddleware
from gobstopper.sessions.storage import FileSessionStorage, is_valid_session_id
from gobstopper.templates.engine import TemplateEngine
from gobstopper.testing import TestClient

# ---------------------------------------------------------------------------
# P0-1: Session Storage Traversal, Unsigned Cookies & Session Fixation
# ---------------------------------------------------------------------------


def test_file_session_storage_blocks_path_traversal_and_arbitrary_delete(tmp_path: Path):
    sess_dir = tmp_path / "sessions"
    storage = FileSessionStorage(sess_dir)

    # Create a sensitive JSON file outside the sessions directory
    outside_file = tmp_path / "config.json"
    outside_file.write_text('{"secret": "do-not-delete"}')

    # Traversal load MUST return None AND MUST NOT unlink outside_file
    assert storage.load("../config.json") is None
    assert outside_file.exists()

    # Traversal save MUST raise ValueError and leave outside_file intact
    with pytest.raises(ValueError):
        storage.save("../config.json", {"pwn": True})
    assert json.loads(outside_file.read_text()) == {"secret": "do-not-delete"}

    # Traversal delete MUST NOT delete outside_file
    storage.delete("../config.json")
    assert outside_file.exists()

    # Valid session ID works, creates 0o600 file, and round-trips
    valid_sid = "A" * 32
    assert is_valid_session_id(valid_sid)
    storage.save(valid_sid, {"user": "alice", "roles": ["admin"]})
    saved_path = sess_dir / valid_sid
    assert saved_path.is_file()
    mode = stat.S_IMODE(saved_path.stat().st_mode)
    assert mode == 0o600
    assert storage.load(valid_sid) == {"user": "alice", "roles": ["admin"]}


def test_security_middleware_defaults_and_production_fail_closed(monkeypatch):
    # Default sign_session_id is True
    sec = SecurityMiddleware(secret_key="x" * 40, session_storage=MemorySessionStorage())
    assert sec.sign_session_id is True

    # In production without secret_key, fail closed
    monkeypatch.setenv("ENV", "production")
    with pytest.raises(ValueError, match="secret_key"):
        SecurityMiddleware(secret_key=None, session_storage=MemorySessionStorage())


def test_security_middleware_prevents_session_fixation_and_tracks_nested_mutations():
    app = Gobstopper(__name__)
    storage = MemorySessionStorage()
    sec = SecurityMiddleware(
        secret_key="s" * 40,
        enable_csrf=False,
        session_storage=storage,
        cookie_secure=False,
    )
    app.add_middleware(sec)

    @app.post("/login")
    async def login(request):
        request.session["user"] = {"id": 42, "roles": ["member"]}
        return {"sid": request.session_id}

    @app.post("/promote")
    async def promote(request):
        # Nested mutation only (previously lost due to shallow copy!)
        request.session["user"]["roles"].append("admin")
        return {"ok": True}

    @app.get("/me")
    async def me(request):
        return {"user": request.session.get("user")}

    with TestClient(app) as client:
        # Attacker supplies a forged/unknown session_id cookie
        attacker_sid = "attacker_fixed_session_id_123456"
        r1 = client.post("/login", headers={"Cookie": f"session_id={attacker_sid}"})
        assert r1.status == 200
        cookie_val = r1.get_cookie("session_id")
        assert cookie_val is not None
        assert not cookie_val.startswith(attacker_sid)

        # Nested mutation is persisted
        r2 = client.post("/promote", headers={"Cookie": f"session_id={cookie_val}"})
        assert r2.status == 200

        r3 = client.get("/me", headers={"Cookie": f"session_id={cookie_val}"})
        assert r3.json()["user"]["roles"] == ["member", "admin"]


def test_security_middleware_regenerate_session_id_sets_new_cookie():
    app = Gobstopper(__name__)
    storage = MemorySessionStorage()
    sec = SecurityMiddleware(
        secret_key="k" * 40,
        enable_csrf=False,
        session_storage=storage,
        cookie_secure=False,
    )
    app.add_middleware(sec)

    @app.post("/init")
    async def init_sess(request):
        request.session["user"] = "bob"
        return {"ok": True}

    @app.post("/rotate")
    async def rotate(request):
        await sec.regenerate_session_id(request)
        return {"ok": True}

    with TestClient(app) as client:
        r1 = client.post("/init")
        c1 = r1.get_cookie("session_id")
        assert c1

        r2 = client.post("/rotate", headers={"Cookie": f"session_id={c1}"})
        c2 = r2.get_cookie("session_id")
        assert c2 and c2 != c1


# ---------------------------------------------------------------------------
# P0-2: Path Traversal & Symlink Escape in Static Serving + send_from_directory
# ---------------------------------------------------------------------------


def test_static_middleware_blocks_sibling_dir_symlink_and_encoded_traversal(tmp_path: Path):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "hello.txt").write_text("hello world")

    # Sibling directory whose name shares prefix with static_dir
    sibling_dir = tmp_path / "static_secret"
    sibling_dir.mkdir()
    secret_file = sibling_dir / "key.txt"
    secret_file.write_text("TOP_SECRET")

    # Symlink inside static_dir pointing outside
    escape_link = static_dir / "escape.txt"
    escape_link.symlink_to(secret_file)

    app = Gobstopper(__name__)
    app.add_middleware(StaticFileMiddleware(str(static_dir), url_prefix="/static"))

    @app.get("/static_other")
    async def other(request):
        return {"route": "other"}

    with TestClient(app) as client:
        # Legitimate static file works
        r_ok = client.get("/static/hello.txt")
        assert r_ok.status == 200
        assert r_ok.text() == "hello world"
        assert "attachment" not in r_ok.headers.get("content-disposition", "")

        # Prefix boundary: /static_other must NOT be intercepted by /static
        r_other = client.get("/static_other")
        assert r_other.status == 200
        assert r_other.json() == {"route": "other"}

        # Traversal attempts blocked
        assert client.get("/static/../static_secret/key.txt").status == 403
        assert client.get("/static/%2e%2e/static_secret/key.txt").status == 403
        assert client.get("/static/escape.txt").status == 403
        assert client.get("/static/hello.txt%00.png").status == 403


def test_rust_static_middleware_blocks_symlink_and_encoded_traversal(tmp_path: Path):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "app.js").write_text("console.log(1);")

    sibling = tmp_path / "static_secret"
    sibling.mkdir()
    secret = sibling / "creds.txt"
    secret.write_text("SECRET")
    (static_dir / "leak.txt").symlink_to(secret)

    app = Gobstopper(__name__)
    app.add_middleware(RustStaticMiddleware(str(static_dir), url_prefix="/static"))

    with TestClient(app) as client:
        assert client.get("/static/app.js").status == 200
        assert client.get("/static/leak.txt").status == 403
        assert client.get("/static/%2e%2e/static_secret/creds.txt").status == 403


def test_send_from_directory_blocks_sibling_prefix_bypass(tmp_path: Path):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "ok.txt").write_text("ok")

    sibling = tmp_path / "uploads_private"
    sibling.mkdir()
    (sibling / "secret.txt").write_text("secret")

    resp = send_from_directory(uploads, "ok.txt")
    assert isinstance(resp, FileResponse)

    with pytest.raises(PermissionError):
        send_from_directory(uploads, "../uploads_private/secret.txt")

    with pytest.raises(PermissionError):
        send_from_directory(uploads, "%2e%2e/uploads_private/secret.txt")


# ---------------------------------------------------------------------------
# P0-3: Body Read / JSON Decode Runs AFTER Middleware & Limits Enforcement
# ---------------------------------------------------------------------------


class ItemPayload(msgspec.Struct):
    name: str


def test_limits_middleware_enforced_before_struct_body_decode():
    app = Gobstopper(__name__)
    app.add_middleware(LimitsMiddleware(max_body_bytes=32, timeout_s=5.0), priority=100)

    called = False

    @app.post("/items")
    async def create_item(request, item: ItemPayload):
        nonlocal called
        called = True
        return {"name": item.name}

    with TestClient(app) as client:
        # Oversized payload must return 413 BEFORE decoding / handler
        r_big = client.post("/items", json={"name": "A" * 200})
        assert r_big.status == 413
        assert not called

        # Small valid payload works
        r_ok = client.post("/items", json={"name": "ok"})
        assert r_ok.status == 200
        assert r_ok.json() == {"name": "ok"}
        assert called


def test_csrf_middleware_blocks_before_struct_body_decode():
    app = Gobstopper(__name__)
    sec = SecurityMiddleware(
        secret_key="c" * 40,
        enable_csrf=True,
        session_storage=MemorySessionStorage(),
        cookie_secure=False,
    )
    app.add_middleware(sec, priority=100)

    @app.post("/items")
    async def create_item(request, item: ItemPayload):
        return {"name": item.name}

    with TestClient(app) as client:
        # Even with invalid JSON body, CSRF must reject with 403 before body parsing
        r = client.post(
            "/items",
            headers={"content-type": "application/json"},
            data=None,
        )
        assert r.status == 403


@pytest.mark.asyncio
async def test_streaming_body_enforces_max_body_bytes_without_content_length():
    class _ChunkedProtocol:
        def __init__(self, chunks):
            self._chunks = chunks
            self.read_count = 0

        async def __call__(self):
            return b"".join(self._chunks)

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for c in self._chunks:
                self.read_count += 1
                yield c

    proto = _ChunkedProtocol([b"x" * 10, b"y" * 10, b"z" * 100])
    scope = SimpleNamespace(
        proto="http", method="POST", path="/upload", query_string="", headers={}
    )
    req = Request(scope, proto)
    req.max_body_bytes = 15

    with pytest.raises(RequestTooLarge):
        await req.get_data()
    # Stopped as soon as limit was crossed (chunk 2), never read chunk 3!
    assert proto.read_count == 2


@pytest.mark.asyncio
async def test_json_depth_enforced_on_request_json():
    nested = "[" * 50 + "1" + "]" * 50

    class _Proto:
        async def __call__(self):
            return nested.encode()

    scope = SimpleNamespace(
        proto="http",
        method="POST",
        path="/deep",
        query_string="",
        headers={"content-type": "application/json"},
    )
    req = Request(scope, _Proto())
    req.max_json_depth = 10

    with pytest.raises(BodyValidationError, match="depth"):
        await req.json()


# ---------------------------------------------------------------------------
# P0-4: CORS Arbitrary Origin Reflection with Credentials
# ---------------------------------------------------------------------------


def test_cors_rejects_wildcard_with_credentials():
    with pytest.raises(ValueError, match="wildcard"):
        CORSMiddleware(origins=["*"], allow_credentials=True)


def test_cors_never_leaks_credentials_to_disallowed_origin_and_sets_vary():
    app = Gobstopper(__name__)
    app.add_middleware(
        CORSMiddleware(
            origins=["https://trusted.example"],
            allow_credentials=True,
        )
    )

    @app.get("/api")
    async def api(request):
        return {"ok": True}

    @app.options("/api")
    async def api_options(request):
        return {"custom": "options"}

    with TestClient(app) as client:
        # Disallowed origin gets NO ACAO and NO ACAC
        r_evil = client.get("/api", headers={"Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in r_evil.headers
        assert "access-control-allow-credentials" not in r_evil.headers

        # Allowed origin gets ACAO, ACAC, and Vary: Origin
        r_ok = client.get("/api", headers={"Origin": "https://trusted.example"})
        assert r_ok.headers.get("access-control-allow-origin") == "https://trusted.example"
        assert r_ok.headers.get("access-control-allow-credentials") == "true"
        assert "Origin" in r_ok.headers.get("vary", "")

        # Preflight from disallowed origin returns 403
        r_pre_bad = client._request(
            "OPTIONS",
            "/api",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert r_pre_bad.status == 403

        # Non-CORS OPTIONS passes through to route handler
        r_opt = client._request("OPTIONS", "/api")
        assert r_opt.status == 200
        assert r_opt.json() == {"custom": "options"}


# ---------------------------------------------------------------------------
# P1 Security: XSS, CRLF Injection, Open Redirect, Header Redaction, Log Format
# ---------------------------------------------------------------------------


def test_crlf_and_content_disposition_sanitization():
    resp = Response("ok")
    with pytest.raises(ValueError):
        resp.set_cookie("a", "b\r\nSet-Cookie: evil=1")
    with pytest.raises(ValueError):
        redirect("/ok\r\nX-Injected: 1")

    fr = FileResponse("/tmp/foo.txt", filename='evil"\r\nX-Bad: 1.txt')
    assert "\r" not in fr.headers["content-disposition"]
    assert "\n" not in fr.headers["content-disposition"]
    assert 'evilX-Bad: 1.txt' in fr.headers["content-disposition"]


def test_trailing_slash_redirect_preserves_query_and_blocks_open_redirect():
    app = Gobstopper(__name__, slash_policy="add_slash")

    @app.get("/items/")
    async def items(request):
        return {"ok": True}

    with TestClient(app) as client:
        r = client.get("/items", params={"a": "1"})
        assert r.status == 308
        assert r.headers["location"] == "/items/?a=1"

        # Protocol-relative path must NOT produce a 308 redirect to //evil.com/
        r_evil = client.get("//evil.com")
        assert r_evil.status != 308


@pytest.mark.asyncio
async def test_jinja2_tojson_escapes_script_breakout(tmp_path: Path):
    (tmp_path / "page.html").write_text("<script>const x = {{ data | tojson }};</script>")
    engine = TemplateEngine(tmp_path)
    rendered = await engine.render_template_async("page.html", data="</script><script>alert(1)</script>")
    assert "</script><script>" not in rendered
    assert "\\u003c/script\\u003e" in rendered


def test_datastar_redirect_blocks_javascript_and_escapes_script_tag():
    with pytest.raises(ValueError, match="scheme"):
        Datastar.redirect("javascript:alert(1)")

    payload = Datastar.redirect("/next?x=</script><script>alert(1)</script>")
    assert "</script><script>" not in payload
    assert "\\u003c/script\\u003e" in payload


def test_loguru_request_id_format_injection_does_not_crash():
    from gobstopper.log import log

    # Previously interpolating `{evil}` into the format string crashed Loguru with KeyError!
    with log.contextualize(request_id="{evil}<red>inject"):
        log.info("safe log message")
