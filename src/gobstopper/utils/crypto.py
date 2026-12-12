"""GIL-free cryptography utilities powered by Gobstopper's Rust Core.

All heavy cryptographic primitives run inside Rust ``py.allow_threads(...)`` so
hashing, HMAC verification, and OWASP Argon2id password hashing never block the
Python GIL. Async wrappers additionally offload to a worker thread so the asyncio
event loop stays responsive during password login/registration spikes.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac as _py_hmac

try:
    from .._core import (
        hash_password as _rs_hash_password,
    )
    from .._core import (
        hmac_sha256_hex as _rs_hmac_sha256_hex,
    )
    from .._core import (
        hmac_sha256_verify as _rs_hmac_sha256_verify,
    )
    from .._core import (
        is_gil_free_ready as _rs_is_gil_free_ready,
    )
    from .._core import (
        sha256_hex as _rs_sha256_hex,
    )
    from .._core import (
        verify_password as _rs_verify_password,
    )
except ImportError:  # pragma: no cover - pure Python fallback
    _rs_sha256_hex = None
    _rs_hmac_sha256_hex = None
    _rs_hmac_sha256_verify = None
    _rs_hash_password = None
    _rs_verify_password = None
    _rs_is_gil_free_ready = None


def is_gil_free_ready() -> bool:
    """Return True if the compiled Rust extension is loaded with PEP 703 ``gil_used = false``."""
    return bool(_rs_is_gil_free_ready and _rs_is_gil_free_ready())


def sha256_hex(data: bytes | str) -> str:
    """Compute SHA-256 hex digest (GIL-free in Rust when available)."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    if _rs_sha256_hex is not None:
        return _rs_sha256_hex(raw)
    return hashlib.sha256(raw).hexdigest()


def hmac_sha256_hex(key: bytes | str, data: bytes | str) -> str:
    """Compute HMAC-SHA256 hex digest (GIL-free in Rust when available)."""
    k = key.encode("utf-8") if isinstance(key, str) else key
    d = data.encode("utf-8") if isinstance(data, str) else data
    if _rs_hmac_sha256_hex is not None:
        return _rs_hmac_sha256_hex(k, d)
    return _py_hmac.new(k, d, hashlib.sha256).hexdigest()


def hmac_sha256_verify(key: bytes | str, data: bytes | str, expected_hex: str) -> bool:
    """Constant-time HMAC-SHA256 hex verification (GIL-free in Rust when available)."""
    k = key.encode("utf-8") if isinstance(key, str) else key
    d = data.encode("utf-8") if isinstance(data, str) else data
    if _rs_hmac_sha256_verify is not None:
        return _rs_hmac_sha256_verify(k, d, expected_hex)
    computed = _py_hmac.new(k, d, hashlib.sha256).hexdigest()
    return _py_hmac.compare_digest(computed, expected_hex)


def hash_password(
    password: str,
    *,
    m_cost: int = 19_456,
    t_cost: int = 2,
    p_cost: int = 1,
) -> str:
    """Hash a password with OWASP Argon2id completely off the GIL (returns PHC string)."""
    if _rs_hash_password is None:
        raise RuntimeError(
            "Argon2id password hashing requires the Gobstopper Rust Core extension."
        )
    return _rs_hash_password(password, m_cost, t_cost, p_cost)


def verify_password(password: str, phc_hash: str) -> bool:
    """Verify a password against an Argon2id PHC hash completely off the GIL."""
    if _rs_verify_password is None:
        raise RuntimeError(
            "Argon2id password verification requires the Gobstopper Rust Core extension."
        )
    return _rs_verify_password(password, phc_hash)


async def hash_password_async(
    password: str,
    *,
    m_cost: int = 19_456,
    t_cost: int = 2,
    p_cost: int = 1,
) -> str:
    """Non-blocking Argon2id password hashing (runs off both the GIL and the asyncio loop)."""
    return await asyncio.to_thread(
        hash_password, password, m_cost=m_cost, t_cost=t_cost, p_cost=p_cost
    )


async def verify_password_async(password: str, phc_hash: str) -> bool:
    """Non-blocking Argon2id password verification (runs off both the GIL and the asyncio loop)."""
    return await asyncio.to_thread(verify_password, password, phc_hash)


__all__ = [
    "is_gil_free_ready",
    "sha256_hex",
    "hmac_sha256_hex",
    "hmac_sha256_verify",
    "hash_password",
    "verify_password",
    "hash_password_async",
    "verify_password_async",
]
