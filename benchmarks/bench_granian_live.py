"""End-to-end live Granian RSGI HTTP/1.1 load benchmark (TCP keep-alive).

Spawns real Granian RSGI workers on localhost and measures true socket-to-socket
throughput (req/s) and p50 / p95 / p99 latency comparing:
  - Raw Granian RSGI baseline
  - Gobstopper (Static JSON, Dynamic <int>, Dynamic <uuid>, POST msgspec.Struct)

Run with:
    .venv/bin/python benchmarks/bench_granian_live.py
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import msgspec

from gobstopper import Gobstopper


class OrderIn(msgspec.Struct):
    id: int
    sku: str
    qty: int


# ---------------------------------------------------------------------------
# App definitions loaded directly by Granian subprocesses
# ---------------------------------------------------------------------------

raw_encoder = msgspec.json.Encoder()
RAW_HEADERS = [("content-type", "application/json")]


async def raw_rsgi_app(scope, protocol):
    if scope.proto == "http":
        protocol.response_bytes(
            200,
            RAW_HEADERS,
            raw_encoder.encode({"hello": "world", "ok": True}),
        )


gob_app = Gobstopper("live_bench", debug=False, health_check=False)


@gob_app.get("/json")
async def gob_json(request):
    return {"hello": "world", "ok": True}


@gob_app.get("/users/<int:user_id>")
async def gob_user(request, user_id: int):
    return {"user_id": user_id}


@gob_app.get("/orders/<uuid:order_id>")
async def gob_order(request, order_id):
    return {"order_id": str(order_id)}


@gob_app.post("/orders")
async def gob_create_order(request, payload: OrderIn):
    return {"id": payload.id, "sku": payload.sku, "qty": payload.qty}


# ---------------------------------------------------------------------------
# Fast HTTP/1.1 Keep-Alive Load Generator
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _wait_ready(port: int, path: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    req = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(req)
            await writer.drain()
            data = await reader.read(256)
            writer.close()
            await writer.wait_closed()
            if b"200 OK" in data:
                return
        except Exception:
            await asyncio.sleep(0.05)
    raise RuntimeError(f"Granian server on port {port} did not become ready")


async def _read_http_response(reader: asyncio.StreamReader) -> int:
    header_block = await reader.readuntil(b"\r\n\r\n")
    status_line = header_block.split(b"\r\n", 1)[0]
    status = int(status_line.split(b" ", 2)[1])
    content_length = 0
    for line in header_block.split(b"\r\n")[1:]:
        if line.lower().startswith(b"content-length:"):
            content_length = int(line.split(b":", 1)[1].strip())
            break
    if content_length > 0:
        await reader.readexactly(content_length)
    return status


async def _run_load(
    port: int,
    raw_request: bytes,
    *,
    concurrency: int = 32,
    duration_s: float = 2.0,
) -> tuple[float, float, float, float, int]:
    stop_at = time.monotonic() + duration_s
    latencies_ms: list[float] = []
    errors = 0

    async def worker():
        nonlocal errors
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        local_lats: list[float] = []
        try:
            while time.monotonic() < stop_at:
                t0 = time.perf_counter()
                writer.write(raw_request)
                await writer.drain()
                status = await _read_http_response(reader)
                dt = (time.perf_counter() - t0) * 1000.0
                if status == 200:
                    local_lats.append(dt)
                else:
                    errors += 1
        finally:
            writer.close()
            await writer.wait_closed()
        latencies_ms.extend(local_lats)

    # Warmup
    w_reader, w_writer = await asyncio.open_connection("127.0.0.1", port)
    for _ in range(50):
        w_writer.write(raw_request)
        await w_writer.drain()
        await _read_http_response(w_reader)
    w_writer.close()
    await w_writer.wait_closed()

    t_start = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(concurrency)))
    elapsed = time.perf_counter() - t_start

    total = len(latencies_ms)
    rps = total / elapsed if elapsed > 0 else 0.0
    latencies_ms.sort()
    p50 = latencies_ms[int(total * 0.50)] if total else 0.0
    p95 = latencies_ms[int(total * 0.95)] if total else 0.0
    p99 = latencies_ms[int(total * 0.99)] if total else 0.0
    return rps, p50, p95, p99, errors


def _start_granian(target: str, port: int) -> subprocess.Popen:
    granian_bin = str(Path(sys.executable).parent / "granian")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    env["GOBSTOPPER_LOG_LEVEL"] = "WARNING"
    return subprocess.Popen(
        [
            granian_bin,
            "--interface",
            "rsgi",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--workers",
            "1",
            "--runtime-threads",
            "1",
            "--runtime-mode",
            "st",
            "--loop",
            "uvloop",
            "--no-access-log",
            "--log-level",
            "warning",
            target,
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


async def main():
    print("=" * 80)
    print("Live Granian RSGI End-to-End HTTP/1.1 Benchmark (1 worker, uvloop, 32 conns)")
    print("=" * 80)
    print(f"{'Scenario':<32} {'RPS':>11} {'p50 ms':>9} {'p95 ms':>9} {'p99 ms':>9} {'Err':>5}")
    print("-" * 80)

    p_raw = _free_port()
    p_gob = _free_port()
    proc_raw = _start_granian("benchmarks.bench_granian_live:raw_rsgi_app", p_raw)
    proc_gob = _start_granian("benchmarks.bench_granian_live:gob_app", p_gob)

    try:
        await _wait_ready(p_raw, "/json")
        await _wait_ready(p_gob, "/json")

        post_payload = msgspec.json.encode({"id": 7, "sku": "WIDGET-9", "qty": 3})
        cases = [
            (
                "Raw Granian RSGI /json",
                p_raw,
                f"GET /json HTTP/1.1\r\nHost: 127.0.0.1:{p_raw}\r\nConnection: keep-alive\r\n\r\n".encode(),
            ),
            (
                "Gobstopper GET /json",
                p_gob,
                f"GET /json HTTP/1.1\r\nHost: 127.0.0.1:{p_gob}\r\nConnection: keep-alive\r\n\r\n".encode(),
            ),
            (
                "Gobstopper GET /users/<int>",
                p_gob,
                f"GET /users/123456 HTTP/1.1\r\nHost: 127.0.0.1:{p_gob}\r\nConnection: keep-alive\r\n\r\n".encode(),
            ),
            (
                "Gobstopper GET /orders/<uuid>",
                p_gob,
                f"GET /orders/550e8400-e29b-41d4-a716-446655440000 HTTP/1.1\r\nHost: 127.0.0.1:{p_gob}\r\nConnection: keep-alive\r\n\r\n".encode(),
            ),
            (
                "Gobstopper POST Struct /orders",
                p_gob,
                (
                    f"POST /orders HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{p_gob}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(post_payload)}\r\n"
                    f"Connection: keep-alive\r\n\r\n"
                ).encode()
                + post_payload,
            ),
        ]

        results = {}
        for label, port, raw_req in cases:
            rps, p50, p95, p99, errs = await _run_load(port, raw_req)
            results[label] = rps
            print(f"{label:<32} {rps:>11,.0f} {p50:>9.3f} {p95:>9.3f} {p99:>9.3f} {errs:>5}")

        if results.get("Raw Granian RSGI /json", 0) > 0:
            pct = (results["Gobstopper GET /json"] / results["Raw Granian RSGI /json"]) * 100.0
            print("-" * 80)
            print(f"Gobstopper /json reaches {pct:.1f}% of raw bare-metal Granian RSGI speed!")
    finally:
        for p in (proc_raw, proc_gob):
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    asyncio.run(main())
