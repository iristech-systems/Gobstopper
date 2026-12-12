"""Tests for PEP 703 GIL-free Rust Core v2.1 capabilities:
- PyO3 `gil_used = false` probe (`is_gil_free_ready`)
- GIL-free Rust response compression (`CompressionMiddleware`: zstd / br / gzip / deflate + RFC 9110 q=)
- GIL-free SIMD multipart/form-data parser with max_parts & max_header_bytes DoS limits
- GIL-free pre-allocation JSON nesting depth scanner (string/escape aware)
- GIL-free crypto (SHA-256, constant-time HMAC-SHA256, OWASP Argon2id password hashing)
- Rust Router `<float:...>` converter and `QUERY` fast method slot
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
from types import SimpleNamespace

import msgspec
import pytest

from gobstopper import (
    BodyValidationError,
    CompressionMiddleware,
    Gobstopper,
    Response,
    StreamResponse,
    hash_password,
    hash_password_async,
    hmac_sha256_hex,
    hmac_sha256_verify,
    is_gil_free_ready,
    sha256_hex,
    verify_password,
    verify_password_async,
)
from gobstopper._core import (
    check_json_depth,
    compress_bytes,
    negotiate_encoding,
)
from gobstopper.http.multipart import parse_multipart, parse_multipart_async
from gobstopper.http.request import Request
from gobstopper.testing import TestClient


def test_rust_core_reports_gil_free_ready():
    assert is_gil_free_ready() is True


def test_rust_compression_negotiation_and_middleware():
    # RFC 9110 q= weights & q=0 rejection
    assert negotiate_encoding("gzip, deflate, br, zstd", ["zstd", "br", "gzip"]) == "zstd"
    assert negotiate_encoding("zstd;q=0, br;q=0.8, gzip;q=0.9", ["zstd", "br", "gzip"]) == "gzip"
    assert negotiate_encoding("zstd;q=0, br;q=0, gzip;q=0", ["zstd", "br", "gzip"]) is None
    assert negotiate_encoding("br", ["zstd", "br", "gzip"]) == "br"

    # Direct zstd / br / gzip compression shrinks repetitive data dramatically
    raw = (b'{"message": "hello gobstopper enterprise server"} ' * 200)
    zstd_out = compress_bytes(raw, "zstd", 3)
    br_out = compress_bytes(raw, "br", 4)
    gz_out = compress_bytes(raw, "gzip", 5)
    assert len(zstd_out) < len(raw) // 5
    assert len(br_out) < len(raw) // 5
    assert gzip.decompress(gz_out) == raw

    app = Gobstopper()
    app.add_middleware(CompressionMiddleware(minimum_size=512), priority=70)

    @app.get("/big")
    async def big(request):
        resp = Response(
            msgspec.json.encode({"items": ["gobstopper-fast"] * 200}),
            content_type="application/json",
            headers={"Vary": "Origin"},
        )
        return resp

    @app.get("/small")
    async def small(request):
        return {"ok": True}

    @app.get("/img")
    async def img(request):
        return Response(b"\x89PNG" * 500, content_type="image/png")

    @app.get("/sse")
    async def sse(request):
        async def gen():
            yield "data: hello\n\n"

        return StreamResponse(gen(), content_type="text/event-stream; charset=utf-8")

    client = TestClient(app)

    # Gzip round-trip + Vary preserved
    r_gz = client.get("/big", headers={"Accept-Encoding": "gzip"})
    assert r_gz.status == 200
    assert r_gz.headers.get("content-encoding") == "gzip"
    assert "Origin" in r_gz.headers.get("vary", "")
    assert "Accept-Encoding" in r_gz.headers.get("vary", "")
    assert msgspec.json.decode(gzip.decompress(r_gz.body))["items"][0] == "gobstopper-fast"

    # Zstd preferred over gzip/br when supported
    r_zstd = client.get("/big", headers={"Accept-Encoding": "gzip, br, zstd"})
    assert r_zstd.headers.get("content-encoding") == "zstd"
    assert len(r_zstd.body) < 200

    # Small payload skipped
    r_small = client.get("/small", headers={"Accept-Encoding": "zstd, gzip"})
    assert "content-encoding" not in r_small.headers

    # Incompressible image/png skipped
    r_img = client.get("/img", headers={"Accept-Encoding": "zstd, gzip"})
    assert "content-encoding" not in r_img.headers

    # SSE stream skipped
    r_sse = client.get("/sse", headers={"Accept-Encoding": "zstd, gzip"})
    assert "content-encoding" not in r_sse.headers


@pytest.mark.asyncio
async def test_rust_simd_multipart_parser_and_dos_limits():
    boundary = "----GobBoundary123"
    ct = f'multipart/form-data; boundary="{boundary}"'
    binary_payload = b"\x00\x01\r\nhello\r\n\xff\xfe"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="title"\r\n\r\n'
        f"Quarterly Report\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="tag"\r\n\r\n'
        f"finance\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="tag"\r\n\r\n'
        f"2026\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="doc"; filename="report.bin"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + binary_payload + f"\r\n--{boundary}--\r\n".encode()

    form, files = await parse_multipart_async(body, ct)
    assert form == {"title": ["Quarterly Report"], "tag": ["finance", "2026"]}
    assert "doc" in files
    assert files["doc"].filename == "report.bin"
    assert files["doc"].content_type == "application/octet-stream"
    assert files["doc"].read() == binary_payload

    # Enforce max_parts DoS limit
    with pytest.raises(ValueError, match="max_parts"):
        parse_multipart(body, ct, max_parts=2)

    # Enforce max_header_bytes DoS limit
    with pytest.raises(ValueError, match="max_header_bytes"):
        parse_multipart(body, ct, max_header_bytes=16)


@pytest.mark.asyncio
async def test_rust_preallocation_json_depth_scanner():
    # Brackets inside strings & escaped quotes MUST NOT trigger false positives!
    tricky = rb'{"text": "[[[[[[[[[[[[[[[", "escaped": "\"{{{{{{{{{{{{{{{", "ok": [1, 2]}'
    assert check_json_depth(tricky, 3) == 2

    # Deeply nested JSON blocked before allocation
    deep = (b"[" * 32) + b"1" + (b"]" * 32)
    with pytest.raises(ValueError, match="depth"):
        check_json_depth(deep, 10)

    # End-to-end through Request.json(model=...)
    class Payload(msgspec.Struct):
        data: list

    class _Proto:
        async def __call__(self):
            return (b'{"data": ' + b"[" * 25 + b"1" + b"]" * 25 + b"}")

    scope = SimpleNamespace(
        proto="http",
        method="POST",
        path="/deep",
        query_string="",
        headers={"content-type": "application/json"},
    )
    req = Request(scope, _Proto())
    req.max_json_depth = 8
    with pytest.raises(BodyValidationError, match="depth"):
        await req.json(model=Payload)


@pytest.mark.asyncio
async def test_rust_gil_free_crypto_sha256_hmac_and_argon2id():
    data = b"gobstopper-enterprise-payload" * 100
    key = b"super-secret-hmac-key"

    assert sha256_hex(data) == hashlib.sha256(data).hexdigest()

    expected_mac = hmac.new(key, data, hashlib.sha256).hexdigest()
    assert hmac_sha256_hex(key, data) == expected_mac
    assert hmac_sha256_verify(key, data, expected_mac) is True
    assert hmac_sha256_verify(key, data, "0" * 64) is False
    assert hmac_sha256_verify(key, data, "not-valid-hex") is False

    # Argon2id (lightweight params for fast unit test; defaults are OWASP m=19456, t=2)
    phc = hash_password("correct horse battery staple", m_cost=1024, t_cost=1, p_cost=1)
    assert phc.startswith("$argon2id$v=19$")
    assert verify_password("correct horse battery staple", phc) is True
    assert verify_password("wrong password", phc) is False
    assert verify_password("anything", "invalid-phc-string") is False

    # Concurrent async Argon2id verification does not block event loop
    hashes = await asyncio.gather(
        hash_password_async("pw-1", m_cost=1024, t_cost=1),
        hash_password_async("pw-2", m_cost=1024, t_cost=1),
    )
    checks = await asyncio.gather(
        verify_password_async("pw-1", hashes[0]),
        verify_password_async("pw-2", hashes[1]),
        verify_password_async("wrong", hashes[0]),
    )
    assert checks == [True, True, False]


def test_rust_router_float_converter_and_query_method():
    app = Gobstopper()

    @app.get("/prices/<float:amount>")
    async def get_price(request, amount: float):
        return {"amount": amount, "type": type(amount).__name__}

    @app.query("/filter")
    async def filter_items(request):
        return {"method": request.method}

    client = TestClient(app, raise_server_errors=False)
    r1 = client.get("/prices/19.95")
    assert r1.status == 200
    assert r1.json() == {"amount": 19.95, "type": "float"}

    assert client.get("/prices/not-a-float").status == 404
    assert client.get("/prices/NaN").status == 404

    r_q = client._request("QUERY", "/filter")
    assert r_q.status == 200
    assert r_q.json() == {"method": "QUERY"}
