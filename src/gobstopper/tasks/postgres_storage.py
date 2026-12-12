"""PostgreSQL multi-worker task storage using asyncpg and SELECT FOR UPDATE SKIP LOCKED.

Unlike embedded DuckDB storage (single-writer process), ``PostgresTaskStorage``
is safe for concurrent multi-worker Granian deployments and horizontally scaled
Kubernetes replicas.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

import msgspec

from .models import TaskInfo, TaskPriority, TaskStatus

_SAFE_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
_PG_JSON_ENC = msgspec.json.Encoder()
_PG_JSON_DEC = msgspec.json.Decoder()


class PostgresTaskStorage:
    """Async PostgreSQL task storage backend with ``SKIP LOCKED`` atomic claiming."""

    is_distributed: bool = True

    def __init__(self, pool: Any, *, table: str = "gobstopper_tasks"):
        if not _SAFE_TABLE_RE.fullmatch(table):
            raise ValueError(f"Unsafe SQL table identifier: {table!r}")
        self.pool = pool
        self.table = table

    async def ensure_schema(self) -> None:
        """Create the tasks table and indexes if they do not exist."""
        t = self.table
        idx_prefix = t.replace(".", "_")
        ddl = f"""
        CREATE TABLE IF NOT EXISTS {t} (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            priority INTEGER NOT NULL,
            status TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            started_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            elapsed_seconds DOUBLE PRECISION DEFAULT 0.0,
            result JSONB,
            error TEXT,
            retry_count INTEGER DEFAULT 0,
            max_retries INTEGER DEFAULT 0,
            attempt INTEGER DEFAULT 0,
            max_attempts INTEGER DEFAULT 1,
            idempotency_key TEXT,
            not_before TIMESTAMPTZ,
            next_attempt_at TIMESTAMPTZ,
            lease_owner TEXT,
            lease_expires_at TIMESTAMPTZ,
            claimed_at TIMESTAMPTZ,
            last_heartbeat_at TIMESTAMPTZ,
            args JSONB DEFAULT '[]'::jsonb,
            kwargs JSONB DEFAULT '{{}}'::jsonb,
            progress DOUBLE PRECISION DEFAULT 0.0,
            progress_message TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_{idx_prefix}_claim
            ON {t} (category, status, priority DESC, created_at ASC)
            WHERE status IN ('pending', 'retry');
        CREATE INDEX IF NOT EXISTS idx_{idx_prefix}_idempotency
            ON {t} (idempotency_key)
            WHERE idempotency_key IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_{idx_prefix}_lease
            ON {t} (lease_expires_at)
            WHERE status = 'started';
        """
        async with self.pool.acquire() as conn:
            await conn.execute(ddl)

    async def save_task(self, task_info: TaskInfo) -> None:
        t = self.table
        sql = f"""
        INSERT INTO {t} (
            id, name, category, priority, status, created_at, started_at, completed_at,
            elapsed_seconds, result, error, retry_count, max_retries,
            attempt, max_attempts, idempotency_key, not_before, next_attempt_at,
            lease_owner, lease_expires_at, claimed_at, last_heartbeat_at,
            args, kwargs, progress, progress_message
        ) VALUES (
            $1, $2, $3, $4, $5, $6, $7, $8,
            $9, $10::jsonb, $11, $12, $13,
            $14, $15, $16, $17, $18,
            $19, $20, $21, $22,
            $23::jsonb, $24::jsonb, $25, $26
        )
        ON CONFLICT (id) DO UPDATE SET
            status = EXCLUDED.status,
            started_at = EXCLUDED.started_at,
            completed_at = EXCLUDED.completed_at,
            elapsed_seconds = EXCLUDED.elapsed_seconds,
            result = EXCLUDED.result,
            error = EXCLUDED.error,
            retry_count = EXCLUDED.retry_count,
            attempt = EXCLUDED.attempt,
            next_attempt_at = EXCLUDED.next_attempt_at,
            lease_owner = EXCLUDED.lease_owner,
            lease_expires_at = EXCLUDED.lease_expires_at,
            claimed_at = EXCLUDED.claimed_at,
            last_heartbeat_at = EXCLUDED.last_heartbeat_at,
            progress = EXCLUDED.progress,
            progress_message = EXCLUDED.progress_message
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                sql,
                task_info.id,
                task_info.name,
                task_info.category,
                task_info.priority.value,
                task_info.status.value,
                task_info.created_at,
                task_info.started_at,
                task_info.completed_at,
                task_info.elapsed_seconds,
                _PG_JSON_ENC.encode(task_info.result).decode("utf-8"),
                task_info.error,
                task_info.retry_count,
                task_info.max_retries,
                task_info.attempt,
                task_info.max_attempts,
                task_info.idempotency_key,
                task_info.not_before,
                task_info.next_attempt_at,
                task_info.lease_owner,
                task_info.lease_expires_at,
                task_info.claimed_at,
                task_info.last_heartbeat_at,
                _PG_JSON_ENC.encode(list(task_info.args)).decode("utf-8"),
                _PG_JSON_ENC.encode(task_info.kwargs).decode("utf-8"),
                task_info.progress,
                task_info.progress_message,
            )

    async def get_task(self, task_id: str) -> TaskInfo | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(f"SELECT * FROM {self.table} WHERE id = $1", task_id)
        return self._row_to_task_info(row) if row else None

    async def get_task_by_idempotency_key(self, idempotency_key: str) -> TaskInfo | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT * FROM {self.table} WHERE idempotency_key = $1 ORDER BY created_at DESC LIMIT 1",
                idempotency_key,
            )
        return self._row_to_task_info(row) if row else None

    async def get_tasks(
        self,
        category: str | None = None,
        status: TaskStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TaskInfo]:
        clauses = ["1=1"]
        params: list[Any] = []
        if category:
            params.append(category)
            clauses.append(f"category = ${len(params)}")
        if status:
            params.append(status.value)
            clauses.append(f"status = ${len(params)}")
        params.append(limit)
        lim_p = len(params)
        params.append(offset)
        off_p = len(params)
        sql = (
            f"SELECT * FROM {self.table} WHERE {' AND '.join(clauses)} "
            f"ORDER BY created_at DESC LIMIT ${lim_p} OFFSET ${off_p}"
        )
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [self._row_to_task_info(r) for r in rows]

    async def claim_next(
        self,
        category: str,
        worker_id: str,
        now: datetime,
        lease_seconds: int,
    ) -> TaskInfo | None:
        """Atomically claim the next ready task across any number of workers using SKIP LOCKED."""
        lease_expires = now + timedelta(seconds=lease_seconds)
        sql = f"""
        WITH next_task AS (
            SELECT id
            FROM {self.table}
            WHERE category = $1
              AND status IN ('pending', 'retry')
              AND (next_attempt_at IS NULL OR next_attempt_at <= $2)
              AND (not_before IS NULL OR not_before <= $2)
              AND (lease_expires_at IS NULL OR lease_expires_at <= $2)
            ORDER BY priority DESC, created_at ASC
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        )
        UPDATE {self.table} AS t
        SET status = 'started',
            attempt = COALESCE(t.attempt, 0) + 1,
            lease_owner = $3,
            lease_expires_at = $4,
            claimed_at = COALESCE(t.claimed_at, $2),
            last_heartbeat_at = $2,
            started_at = $2,
            next_attempt_at = NULL
        FROM next_task
        WHERE t.id = next_task.id
        RETURNING t.*
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(sql, category, now, worker_id, lease_expires)
        return self._row_to_task_info(row) if row else None

    async def renew_lease(
        self,
        task_id: str,
        worker_id: str,
        now: datetime,
        lease_seconds: int,
    ) -> bool:
        lease_expires = now + timedelta(seconds=lease_seconds)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                UPDATE {self.table}
                SET lease_expires_at = $1, last_heartbeat_at = $2
                WHERE id = $3 AND lease_owner = $4 AND status = 'started'
                RETURNING id
                """,
                lease_expires,
                now,
                task_id,
                worker_id,
            )
        return row is not None

    async def reclaim_expired_leases(self, now: datetime, limit: int = 1000) -> int:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                WITH expired AS (
                    SELECT id FROM {self.table}
                    WHERE status = 'started'
                      AND lease_expires_at IS NOT NULL
                      AND lease_expires_at < $1
                    FOR UPDATE SKIP LOCKED
                    LIMIT $2
                )
                UPDATE {self.table} AS t
                SET status = 'retry',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_heartbeat_at = NULL,
                    next_attempt_at = $1
                FROM expired
                WHERE t.id = expired.id
                RETURNING t.id
                """,
                now,
                limit,
            )
        return len(rows)

    async def cleanup_old_tasks(
        self, days: int = None, months: int = None, years: int = None
    ) -> int:
        if not any([days, months, years]):
            return 0
        cutoff = datetime.now()
        if days:
            cutoff -= timedelta(days=days)
        if months:
            cutoff -= timedelta(days=months * 30)
        if years:
            cutoff -= timedelta(days=years * 365)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                DELETE FROM {self.table}
                WHERE completed_at < $1
                  AND status IN ('success', 'failed', 'cancelled')
                RETURNING id
                """,
                cutoff,
            )
        return len(rows)

    @staticmethod
    def _decode_json(val: Any, default: Any) -> Any:
        if val is None:
            return default
        if isinstance(val, str | bytes | bytearray):
            return _PG_JSON_DEC.decode(val)
        return val

    def _row_to_task_info(self, row: Any) -> TaskInfo:
        args_val = self._decode_json(row["args"], [])
        kwargs_val = self._decode_json(row["kwargs"], {})
        result_val = self._decode_json(row["result"], None)
        return TaskInfo(
            id=row["id"],
            name=row["name"],
            category=row["category"],
            priority=TaskPriority(row["priority"]),
            status=TaskStatus(row["status"]),
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            elapsed_seconds=row["elapsed_seconds"] or 0.0,
            result=result_val,
            error=row["error"],
            retry_count=row["retry_count"] or 0,
            max_retries=row["max_retries"] or 0,
            attempt=row["attempt"] or 0,
            max_attempts=row["max_attempts"] or ((row["max_retries"] or 0) + 1),
            idempotency_key=row["idempotency_key"],
            not_before=row["not_before"],
            next_attempt_at=row["next_attempt_at"],
            lease_owner=row["lease_owner"],
            lease_expires_at=row["lease_expires_at"],
            claimed_at=row["claimed_at"],
            last_heartbeat_at=row["last_heartbeat_at"],
            args=tuple(args_val) if args_val else (),
            kwargs=kwargs_val if isinstance(kwargs_val, dict) else {},
            progress=row["progress"] or 0.0,
            progress_message=row["progress_message"] or "",
        )
