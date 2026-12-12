"""Behavioral coverage tests for gobstopper.core.schemas and CompressionMiddleware."""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import pathlib
import secrets
import uuid
from typing import Any, Literal, TypedDict

import msgspec
import pytest

from gobstopper import CompressionMiddleware, Gobstopper, Response
from gobstopper.core.schemas import (
    SchemaEngine,
    _apply_msgspec_meta,
    _enrich_datetime_formats,
    _json_safe_default,
    _schema_hook,
)
from gobstopper.middleware.compression import _append_vary, _py_negotiate_gzip
from gobstopper.testing import TestClient


class _StrEnum(enum.Enum):
    A = "a"
    B = "b"


class _IntEnum(enum.Enum):
    ONE = 1
    TWO = 2


class _BoolEnum(enum.Enum):
    YES = True
    NO = False


class _FakePydantic:
    @classmethod
    def model_json_schema(cls, ref_template: str = "#/$defs/{name}") -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"sub": {"$ref": ref_template.format(name="Sub")}},
            "$defs": {"Sub": {"type": "string"}},
        }


class _CustomObj:
    pass


@dataclasses.dataclass
class _FallbackDC:
    req: str
    opt: int = 7
    bad: Any = dataclasses.field(default_factory=_CustomObj)


class _FallbackTD(TypedDict):
    key: str
    val: int


class _FallbackStruct(msgspec.Struct):
    name: str
    count: int = 3


def test_schema_hook_and_enrich_datetime():
    assert _schema_hook(pathlib.Path) == {"type": "string"}
    assert _schema_hook(_FakePydantic)["type"] == "object"
    with pytest.raises(NotImplementedError):
        _schema_hook(_CustomObj)

    enriched = _enrich_datetime_formats({"type": "string"}, datetime.datetime)
    assert enriched == {"type": "string", "format": "date-time"}
    assert _enrich_datetime_formats({"type": "integer"}, int) == {"type": "integer"}


def test_json_safe_default_variants():
    assert _json_safe_default(_StrEnum.A) == (True, "a")
    assert _json_safe_default(msgspec.UNSET) == (False, None)
    assert _json_safe_default(dataclasses.MISSING) == (False, None)
    assert _json_safe_default(datetime.date(2026, 12, 12)) == (True, "2026-12-12")
    uid = uuid.uuid4()
    assert _json_safe_default(uid) == (True, str(uid))
    assert _json_safe_default(decimal.Decimal("1.50")) == (True, "1.50")
    assert _json_safe_default(pathlib.Path("/tmp/a")) == (True, "/tmp/a")
    assert _json_safe_default([1, "x"]) == (True, [1, "x"])
    assert _json_safe_default([_CustomObj()]) == (False, None)
    assert _json_safe_default({"a": 1}) == (True, {"a": 1})
    assert _json_safe_default({1: "a"}) == (False, None)
    assert _json_safe_default({"a": _CustomObj()}) == (False, None)
    assert _json_safe_default(_CustomObj()) == (False, None)


def test_apply_msgspec_meta_all_constraints():
    meta_str = msgspec.Meta(
        title="Code",
        description="Item code",
        examples=["AB-1"],
        min_length=2,
        max_length=10,
        pattern="^[A-Z]+-[0-9]+$",
        extra_json_schema={"x-tag": True},
    )
    out_str = _apply_msgspec_meta({"type": "string"}, meta_str)
    assert out_str["title"] == "Code"
    assert out_str["description"] == "Item code"
    assert out_str["examples"] == ["AB-1"]
    assert out_str["minLength"] == 2
    assert out_str["maxLength"] == 10
    assert out_str["pattern"] == "^[A-Z]+-[0-9]+$"
    assert out_str["x-tag"] is True

    meta_exclusive = msgspec.Meta(gt=0, lt=100, multiple_of=5)
    out_ex = _apply_msgspec_meta({"type": "integer"}, meta_exclusive)
    assert out_ex["exclusiveMinimum"] == 0
    assert out_ex["exclusiveMaximum"] == 100
    assert out_ex["multipleOf"] == 5

    meta_inclusive = msgspec.Meta(ge=1, le=99)
    out_inc = _apply_msgspec_meta({"type": "integer"}, meta_inclusive)
    assert out_inc["minimum"] == 1
    assert out_inc["maximum"] == 99

    meta_arr = msgspec.Meta(min_length=1, max_length=4)
    out_arr = _apply_msgspec_meta({"type": "array"}, meta_arr)
    assert out_arr["minItems"] == 1
    assert out_arr["maxItems"] == 4


def test_schema_engine_fallback_resolvers():
    engine = SchemaEngine(ref_template="#/components/schemas/{name}")

    # Pydantic v2 model + $defs lifting
    pyd_ref = engine._resolve_fallback(_FakePydantic)
    assert "$ref" in pyd_ref
    assert "Sub" in engine.components

    # Enums (bool, str, int)
    for enum_cls, expected_type in (
        (_BoolEnum, "boolean"),
        (_StrEnum, "string"),
        (_IntEnum, "integer"),
    ):
        ref = engine._resolve_fallback(enum_cls)
        comp = engine.components[ref["$ref"].split("/")[-1]]
        assert comp["type"] == expected_type

    # Unions (None-only, multi-type with None)
    assert engine._resolve_fallback(None | msgspec.UnsetType) == {"type": "null"}
    multi = engine._resolve_fallback(int | str | None)
    assert "anyOf" in multi and {"type": "null"} in multi["anyOf"]

    # Literals (bool, str, int, float)
    assert engine._resolve_fallback(Literal[True, False])["type"] == "boolean"
    assert engine._resolve_fallback(Literal["x", "y"])["type"] == "string"
    assert engine._resolve_fallback(Literal[1, 2])["type"] == "integer"
    assert engine._resolve_fallback(Literal[1.5, 2.5])["type"] == "number"

    # Tuples (bare, variadic, fixed)
    assert engine._resolve_fallback(tuple) == {"type": "array"}
    assert engine._resolve_fallback(tuple[int, ...]) == {"type": "array", "items": {"type": "integer"}}
    fixed = engine._resolve_fallback(tuple[int, str])
    assert fixed["minItems"] == 2 and fixed["maxItems"] == 2

    # Dataclass, TypedDict, Struct, and arbitrary class fallback
    dc_ref = engine._resolve_fallback(_FallbackDC)
    assert "$ref" in dc_ref
    assert "req" in engine.components[dc_ref["$ref"].split("/")[-1]]["required"]
    td_ref = engine._resolve_fallback(_FallbackTD)
    assert "required" in engine.components[td_ref["$ref"].split("/")[-1]]
    st_ref = engine._resolve_fallback(_FallbackStruct)
    st_comp = engine.components[st_ref["$ref"].split("/")[-1]]
    assert st_comp["properties"]["count"]["default"] == 3
    obj_ref = engine._resolve_fallback(_CustomObj)
    assert engine.components[obj_ref["$ref"].split("/")[-1]] == {"type": "object"}
    assert engine._resolve_fallback(object()) == {}


def test_compression_helpers_and_edge_cases(monkeypatch):
    assert _py_negotiate_gzip("br, gzip;q=0.8") == "gzip"
    assert _py_negotiate_gzip("gzip;q=0") is None
    assert _py_negotiate_gzip("gzip;q=notanumber") is None
    assert _py_negotiate_gzip("br") is None
    assert _py_negotiate_gzip("*;q=0.5") == "gzip"

    hdrs: dict[str, str] = {}
    _append_vary(hdrs, "Accept-Encoding")
    assert hdrs["Vary"] == "Accept-Encoding"
    _append_vary(hdrs, "Accept-Encoding")
    assert hdrs["Vary"] == "Accept-Encoding"

    app = Gobstopper(__name__)
    app.add_middleware(
        CompressionMiddleware(minimum_size=64, encodings=("gzip",), thread_offload_bytes=512),
        priority=70,
    )

    @app.get("/no-content")
    async def no_content(request):
        return Response(b"", status=204)

    @app.get("/pre-encoded")
    async def pre_encoded(request):
        return Response(b"x" * 200, headers={"Content-Encoding": "gzip"})

    @app.get("/pdf")
    async def pdf(request):
        return Response(b"x" * 200, content_type="application/pdf")

    @app.get("/large")
    async def large(request):
        return Response("hello world " * 200, content_type="text/plain")

    @app.get("/incompressible")
    async def incompressible(request):
        return Response(secrets.token_bytes(80), content_type="text/plain")

    client = TestClient(app)
    assert client.get("/no-content", headers={"Accept-Encoding": "gzip"}).status == 204
    assert client.get("/pre-encoded", headers={"Accept-Encoding": "gzip"}).headers.get("content-encoding") == "gzip"
    assert client.get("/large").headers.get("content-encoding") is None  # no Accept-Encoding
    assert client.get("/pdf", headers={"Accept-Encoding": "gzip"}).headers.get("content-encoding") is None
    r_large = client.get("/large", headers={"Accept-Encoding": "gzip"})
    assert r_large.headers.get("content-encoding") == "gzip"
    # High-entropy 80-byte payload expands under gzip -> returned uncompressed
    assert client.get("/incompressible", headers={"Accept-Encoding": "gzip"}).headers.get("content-encoding") is None

    # Exercise pure-Python fallback path when Rust helpers are unavailable
    import gobstopper.middleware.compression as comp_mod

    monkeypatch.setattr(comp_mod, "_rs_negotiate_encoding", None)
    monkeypatch.setattr(comp_mod, "_rs_compress_bytes", None)
    r_py = client.get("/large", headers={"Accept-Encoding": "gzip"})
    assert r_py.headers.get("content-encoding") == "gzip"
    assert client.get("/large", headers={"Accept-Encoding": "br"}).headers.get("content-encoding") is None
