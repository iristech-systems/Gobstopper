# src/gobstopper/sessions/sql_storage.py
import datetime
import re
import msgspec
from typing import Any, Dict, Optional, TYPE_CHECKING

try:
    import asyncpg
    ASYNCPG_AVAILABLE = True
except ImportError:
    ASYNCPG_AVAILABLE = False
    asyncpg = None

from .storage import SESSION_EXPIRATION_TIME, AsyncBaseSessionStorage, is_valid_session_id

_SAFE_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")

if TYPE_CHECKING or ASYNCPG_AVAILABLE:
    if ASYNCPG_AVAILABLE:
        PoolType = asyncpg.Pool
    else:
        PoolType = Any
else:
    PoolType = Any


class PostgresSessionStorage(AsyncBaseSessionStorage):
    def __init__(
        self,
        pool: PoolType,
        ttl_seconds: int = SESSION_EXPIRATION_TIME,
        table: str = "sessions",
    ):
        if not ASYNCPG_AVAILABLE:
            raise ImportError("asyncpg is required for PostgresSessionStorage. Install it with: pip install asyncpg")
        if not _SAFE_TABLE_RE.fullmatch(table):
            raise ValueError(f"Unsafe SQL table identifier: {table!r}")
        self.pool = pool
        self.ttl = ttl_seconds
        self.table = table

    async def load(self, session_id: str) -> Optional[Dict[str, Any]]:
        if not is_valid_session_id(session_id):
            return None
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT data, expires_at FROM {self.table} WHERE session_id=$1",
                session_id,
            )
            if not row:
                return None
            now = datetime.datetime.now(datetime.timezone.utc)
            if row["expires_at"] < now:
                await conn.execute(
                    f"DELETE FROM {self.table} WHERE session_id=$1", session_id
                )
                return None
            data = row["data"]
            if isinstance(data, dict):
                return data
            decoded = msgspec.json.decode(data)
            return decoded if isinstance(decoded, dict) else None

    async def save(self, session_id: str, data: Dict[str, Any]) -> None:
        if not is_valid_session_id(session_id):
            raise ValueError("Invalid session_id")
        expires = datetime.datetime.now(
            datetime.timezone.utc
        ) + datetime.timedelta(seconds=self.ttl)
        async with self.pool.acquire() as conn:
            await conn.execute(
                f"""
                INSERT INTO {self.table} (session_id, data, expires_at)
                VALUES ($1, $2, $3)
                ON CONFLICT (session_id) DO UPDATE
                  SET data = EXCLUDED.data, expires_at = EXCLUDED.expires_at
            """,
                session_id,
                msgspec.json.encode(data).decode("utf-8"),
                expires,
            )

    async def delete(self, session_id: str) -> None:
        if not is_valid_session_id(session_id):
            return
        async with self.pool.acquire() as conn:
            await conn.execute(
                f"DELETE FROM {self.table} WHERE session_id=$1", session_id
            )

    async def cleanup(self) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(f"DELETE FROM {self.table} WHERE expires_at < NOW()")
