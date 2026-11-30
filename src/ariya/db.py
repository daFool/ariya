"""Database connection pool, SQL migration runner, and monthly partition management."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ariya.config import Settings

logger = logging.getLogger(__name__)

# Fixed PostgreSQL advisory lock IDs for schema and partition DDL serialization.
_MIGRATION_LOCK_ID = 6_417_231_901
_PARTITION_LOCK_ID = 6_417_231_902


@dataclass(frozen=True, slots=True)
class PartitionSpec:
    """Monthly range partition definition for evse_status_history."""

    table_name: str
    start_bound: str
    end_bound: str


def _add_months(year: int, month: int, delta: int) -> tuple[int, int]:
    zero_based = (year * 12 + (month - 1)) + delta
    new_year, new_month_zero = divmod(zero_based, 12)
    return new_year, new_month_zero + 1


def month_partition_specs(
    reference_time: datetime | None = None,
    lookahead_months: int = 3,
) -> list[PartitionSpec]:
    """Generate monthly UTC partition specs for the current month and lookahead months."""
    if lookahead_months < 0:
        raise ValueError("lookahead_months must be >= 0")

    now = (reference_time or datetime.now(UTC)).astimezone(UTC)
    specs: list[PartitionSpec] = []
    for offset in range(0, lookahead_months + 1):
        start_year, start_month = _add_months(now.year, now.month, offset)
        end_year, end_month = _add_months(start_year, start_month, 1)
        specs.append(
            PartitionSpec(
                table_name=f"evse_status_history_{start_year:04d}_{start_month:02d}",
                start_bound=f"{start_year:04d}-{start_month:02d}-01 00:00:00+00",
                end_bound=f"{end_year:04d}-{end_month:02d}-01 00:00:00+00",
            )
        )
    return specs


def discover_migrations(migrations_dir: Path) -> list[tuple[str, Path]]:
    """Return sorted (version, path) tuples for all .sql files in migrations_dir."""
    if not migrations_dir.is_dir():
        raise FileNotFoundError(f"Migrations directory does not exist: {migrations_dir}")
    files = sorted(p for p in migrations_dir.iterdir() if p.is_file() and p.suffix == ".sql")
    return [(path.stem, path) for path in files]


async def create_db_pool(settings: Settings) -> Any:
    """Create and open a psycopg AsyncConnectionPool."""
    from psycopg_pool import AsyncConnectionPool

    pool = AsyncConnectionPool(
        conninfo=settings.database_dsn,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        open=False,
        kwargs={
            "connect_timeout": settings.db_connect_timeout_seconds,
            "application_name": "ariya-afir-collector",
        },
    )
    await pool.open(wait=True, timeout=float(settings.db_connect_timeout_seconds) * 3.0)
    logger.info(
        "Database pool opened (min_size=%d, max_size=%d)",
        settings.db_pool_min_size,
        settings.db_pool_max_size,
    )
    return pool


async def run_migrations(pool: Any, migrations_dir: Path) -> list[str]:
    """Apply all pending numbered SQL migrations in order and return applied versions."""
    migrations = discover_migrations(migrations_dir)
    applied_now: list[str] = []

    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK_ID,))
                await cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version     TEXT PRIMARY KEY,
                        applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """
                )
                await cur.execute("SELECT version FROM schema_migrations")
                rows = await cur.fetchall()
                already_applied = {row[0] for row in rows}

                for version, sql_path in migrations:
                    if version in already_applied:
                        continue
                    sql_text = sql_path.read_text(encoding="utf-8")
                    logger.info("Applying database migration %s", version)
                    await cur.execute(sql_text)
                    await cur.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s)",
                        (version,),
                    )
                    applied_now.append(version)

    if applied_now:
        logger.info("Applied %d migration(s): %s", len(applied_now), ", ".join(applied_now))
    else:
        logger.info("Database schema is up to date (%d migration(s) verified)", len(migrations))

    return applied_now


async def ensure_status_history_partitions(
    pool: Any,
    lookahead_months: int = 3,
    reference_time: datetime | None = None,
) -> list[str]:
    """Ensure current + lookahead monthly partitions and the default partition exist."""
    specs = month_partition_specs(reference_time=reference_time, lookahead_months=lookahead_months)
    ensured: list[str] = []

    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute("SELECT pg_advisory_xact_lock(%s)", (_PARTITION_LOCK_ID,))

                # Create monthly partitions BEFORE attaching the DEFAULT partition so a fresh DB
                # immediately routes current and upcoming months to dedicated partitions.
                for spec in specs:
                    ddl = (
                        f"CREATE TABLE IF NOT EXISTS {spec.table_name} "
                        f"PARTITION OF evse_status_history "
                        f"FOR VALUES FROM ('{spec.start_bound}') TO ('{spec.end_bound}')"
                    )
                    await cur.execute(ddl)
                    ensured.append(spec.table_name)

                await cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS evse_status_history_default
                        PARTITION OF evse_status_history DEFAULT
                    """
                )
                ensured.append("evse_status_history_default")

    logger.info("Verified evse_status_history partitions: %s", ", ".join(ensured))
    return ensured


async def ping_database(pool: Any, timeout_seconds: float = 3.0) -> bool:
    """Return True if the database responds to a lightweight SELECT 1 query."""

    async def _check() -> bool:
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1")
                row = await cur.fetchone()
                return row is not None and row[0] == 1

    try:
        return await asyncio.wait_for(_check(), timeout=timeout_seconds)
    except Exception:
        logger.warning("Database health check failed", exc_info=True)
        return False
