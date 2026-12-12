"""Tests for Phase 2 optimizations: bounded LRU cache, async singleflight, async file save, TaskQueue offload, RSGI fast-path errors."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from gobstopper import (
    CacheFacade,
    FileStorage,
    Gobstopper,
    MemoryCacheStore,
    TaskQueue,
    abort,
    secure_filename,
)
from gobstopper.tasks.storage import TaskStorage
from gobstopper.testing import TestClient


def test_memory_cache_store_enforces_lru_max_entries():
    store = MemoryCacheStore(max_entries=3)
    store.set("a", 1, ttl=60)
    store.set("b", 2, ttl=60)
    store.set("c", 3, ttl=60)
    # Touch 'a' so 'b' becomes LRU
    assert store.get("a").value == 1
    store.set("d", 4, ttl=60)
    assert store.get("b") is None
    assert store.get("a").value == 1
    assert store.get("c").value == 3
    assert store.get("d").value == 4


@pytest.mark.asyncio
async def test_async_cache_singleflight_deduplicates_concurrent_loaders():
    cache = CacheFacade(l1=MemoryCacheStore(), cache_enabled=True)
    calls = 0

    async def slow_loader():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return {"computed": calls}

    results = await asyncio.gather(
        *(cache.async_get_or_set("hot-key", slow_loader, ttl=60) for _ in range(10))
    )
    assert calls == 1
    assert all(r == {"computed": 1} for r in results)


@pytest.mark.asyncio
async def test_file_storage_save_async_and_hardened_secure_filename(tmp_path: Path):
    fs = FileStorage(b"hello async world", filename="test.txt")
    dst = tmp_path / "nested" / "saved.txt"
    await fs.save_async(dst)
    assert dst.read_bytes() == b"hello async world"

    assert secure_filename("../../etc/passwd\x00.png") == "etc_passwd.png"
    assert secure_filename("CON.txt").startswith("_")
    assert secure_filename("NUL").startswith("_")
    long_name = "a" * 400 + ".json"
    safe_long = secure_filename(long_name)
    assert len(safe_long) <= 255 and safe_long.endswith(".json")


@pytest.mark.asyncio
async def test_task_queue_offloaded_duckdb_lifecycle(tmp_path: Path):
    db_file = tmp_path / "tasks.duckdb"
    queue = TaskQueue(enabled=True, storage_factory=lambda: TaskStorage(db_file))

    @queue.register_task("echo_task")
    async def echo_task(msg: str):
        return {"echo": msg}

    tid = await queue.add_task("echo_task", "default", msg="hi", skip_worker_check=True)
    info = await queue.get_task_info(tid)
    assert info is not None
    assert info.name == "echo_task"
    assert info.kwargs == {"msg": "hi"}

    cancelled = await queue.cancel_task(tid)
    assert cancelled is True
    info2 = await queue.get_task_info(tid)
    assert info2.status.value == "cancelled"


def test_fast_path_rsgi_handles_abort_and_unhandled_500_cleanly():
    app = Gobstopper(__name__, debug=False)

    @app.get("/abort404")
    async def do_abort(request):
        abort(404, "missing item")

    @app.get("/boom")
    async def do_boom(request):
        raise RuntimeError("unexpected failure")

    with TestClient(app, raise_server_errors=False) as client:
        r404 = client.get("/abort404")
        assert r404.status == 404

        r500 = client.get("/boom")
        assert r500.status == 500
        # Never leak internal exception text in non-debug mode
        assert "unexpected failure" not in r500.text()
        assert app._inflight_requests == 0
