"""Tests for Rust Core v2 (backtracking router, typed validators, %2F safety, GIL-free cached StaticHandler)."""

from __future__ import annotations

from pathlib import Path

import pytest

from gobstopper import Gobstopper
from gobstopper._core import Router, StaticHandler
from gobstopper.testing import TestClient


def test_rust_router_backtracking_static_vs_dynamic_and_converters():
    app = Gobstopper(__name__)

    @app.get("/users/new")
    async def users_new(request):
        return {"route": "static_new"}

    @app.get("/users/<int:user_id>")
    async def user_by_int(request, user_id: int):
        return {"route": "int", "id": user_id}

    @app.get("/users/<uuid:uid>")
    async def user_by_uuid(request, uid):
        return {"route": "uuid", "id": str(uid)}

    @app.get("/users/<name>/edit")
    async def user_edit(request, name: str):
        return {"route": "edit", "name": name}

    @app.get("/users/<name>")
    async def user_by_name(request, name: str):
        return {"route": "name", "name": name}

    @app.get("/files/<path:filepath>")
    async def get_file(request, filepath: str):
        return {"filepath": filepath}

    @app.get("/events/<date:day>")
    async def get_event(request, day):
        return {"day": str(day)}

    with TestClient(app) as client:
        # Static beats dynamic
        assert client.get("/users/new").json() == {"route": "static_new"}
        # Backtracking from static /users/new into /users/<name>/edit!
        assert client.get("/users/new/edit").json() == {"route": "edit", "name": "new"}
        # Typed converters take precedence over str
        assert client.get("/users/42").json() == {"route": "int", "id": 42}
        assert client.get("/users/550e8400-e29b-41d4-a716-446655440000").json() == {
            "route": "uuid",
            "id": "550e8400-e29b-41d4-a716-446655440000",
        }
        assert client.get("/users/alice").json() == {"route": "name", "name": "alice"}
        # Tail <path:...> consumes nested segments
        assert client.get("/files/a/b/c/report.pdf").json() == {
            "filepath": "a/b/c/report.pdf"
        }
        # Date converter validates calendar bounds
        assert client.get("/events/2026-12-12").json() == {"day": "2026-12-12"}
        assert client.get("/events/2026-99-99").status == 404


def test_rust_router_prevents_percent_2f_path_smuggling():
    app = Gobstopper(__name__)

    @app.get("/users/<name>")
    async def user_detail(request, name: str):
        return {"name": name}

    @app.get("/users/<name>/admin")
    async def user_admin(request, name: str):
        return {"admin": name}

    with TestClient(app) as client:
        # %2F MUST NOT split into a second segment matching /users/<name>/admin!
        r = client.get("/users/alice%2Fadmin")
        assert r.status == 200
        assert r.json() == {"name": "alice/admin"}


def test_rust_router_rejects_non_tail_path_converter():
    router = Router()
    with pytest.raises(ValueError, match="must be the last segment"):
        router.insert("/files/<path:rest>/download", "GET", object())


def test_rust_static_handler_canonical_containment_etag_and_caching(tmp_path: Path):
    root = tmp_path / "static"
    root.mkdir()
    (root / "a.txt").write_text("file A")
    (root / "b.txt").write_text("file B")

    outside = tmp_path / "static_secret"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("TOP SECRET")
    (root / "link.txt").symlink_to(secret)

    handler = StaticHandler(str(root))

    # Direct Rust containment blocks symlink, sibling traversal, encoded traversal
    assert handler.serve("/link.txt") is None
    assert handler.serve("/../static_secret/secret.txt") is None
    assert handler.serve("/%2e%2e/static_secret/secret.txt") is None
    assert handler.serve_adv("/link.txt") is None
    assert handler.serve_adv("/../static_secret/secret.txt") is None

    # Distinct files get distinct strong ETags (never hardcoded "deprecated"!)
    body_a, ct_a, etag_a, st_a = handler.serve("/a.txt")
    body_b, ct_b, etag_b, st_b = handler.serve("/b.txt")
    assert st_a == 200 and st_b == 200
    assert body_a == b"file A" and body_b == b"file B"
    assert etag_a != etag_b
    assert etag_a != '"deprecated"'

    # Conditional 304 works on both serve() and serve_adv()
    b304, _, _, st304 = handler.serve("/a.txt", etag_a)
    assert st304 == 304 and b304 == b""

    b_adv, hdrs, st_adv = handler.serve_adv("/a.txt")
    assert st_adv == 200 and b_adv == b"file A"
    b_adv304, _, st_adv304 = handler.serve_adv("/a.txt", hdrs["etag"])
    assert st_adv304 == 304 and b_adv304 == b""

    # Cache hit metrics increment on repeated serve_adv
    m1 = handler.metrics()
    handler.serve_adv("/a.txt")
    m2 = handler.metrics()
    assert m2["cache_hits"] > m1["cache_hits"]
