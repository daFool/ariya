"""Tests for SQL migration runner, schema SQL, and monthly partition management."""

from __future__ import annotations

import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ariya.db import ensure_status_history_partitions, month_partition_specs, run_migrations


class _FakeMigrationCursor:
    def __init__(self, applied_versions: set[str]) -> None:
        self.applied_versions = applied_versions
        self.executed: list[tuple[str, Any]] = []
        self._last_rows: list[tuple[Any, ...]] = []

    async def __aenter__(self) -> _FakeMigrationCursor:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, query: str, params: Any = None) -> None:
        self.executed.append((query.strip(), params))
        if query.strip() == "SELECT version FROM schema_migrations":
            self._last_rows = [(v,) for v in sorted(self.applied_versions)]
        elif query.strip().startswith("INSERT INTO schema_migrations"):
            self.applied_versions.add(params[0])

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return self._last_rows


class _FakeMigrationPool:
    def __init__(self, applied_versions: set[str] | None = None) -> None:
        self.applied_versions = set(applied_versions or set())
        self.cursors: list[_FakeMigrationCursor] = []

    @asynccontextmanager
    async def connection(self) -> Any:
        pool = self

        class _Conn:
            @asynccontextmanager
            async def transaction(self) -> Any:
                yield

            def cursor(self) -> _FakeMigrationCursor:
                cur = _FakeMigrationCursor(pool.applied_versions)
                pool.cursors.append(cur)
                return cur

        yield _Conn()


class MigrationsAndPartitionsTests(unittest.IsolatedAsyncioTestCase):
    def test_month_partition_specs_across_year_boundary(self) -> None:
        ref = datetime(2026, 11, 29, 19, 55, tzinfo=UTC)
        specs = month_partition_specs(reference_time=ref, lookahead_months=3)
        self.assertEqual(
            [(s.table_name, s.start_bound, s.end_bound) for s in specs],
            [
                (
                    "evse_status_history_2026_11",
                    "2026-11-01 00:00:00+00",
                    "2026-12-01 00:00:00+00",
                ),
                (
                    "evse_status_history_2026_12",
                    "2026-12-01 00:00:00+00",
                    "2027-01-01 00:00:00+00",
                ),
                (
                    "evse_status_history_2027_01",
                    "2027-01-01 00:00:00+00",
                    "2027-02-01 00:00:00+00",
                ),
                (
                    "evse_status_history_2027_02",
                    "2027-02-01 00:00:00+00",
                    "2027-03-01 00:00:00+00",
                ),
            ],
        )

    async def test_run_migrations_applies_only_pending_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mig_dir = Path(tmpdir)
            (mig_dir / "001_first.sql").write_text("CREATE TABLE t1 (id INT);", encoding="utf-8")
            (mig_dir / "002_second.sql").write_text("CREATE TABLE t2 (id INT);", encoding="utf-8")

            pool = _FakeMigrationPool(applied_versions={"001_first"})
            applied = await run_migrations(pool, mig_dir)
            self.assertEqual(applied, ["002_second"])
            self.assertEqual(pool.applied_versions, {"001_first", "002_second"})

            # Second run should be a no-op.
            applied_again = await run_migrations(pool, mig_dir)
            self.assertEqual(applied_again, [])

    async def test_ensure_partitions_creates_monthly_before_default(self) -> None:
        pool = _FakeMigrationPool()
        ref = datetime(2026, 11, 15, tzinfo=UTC)
        ensured = await ensure_status_history_partitions(pool, lookahead_months=2, reference_time=ref)
        self.assertEqual(
            ensured,
            [
                "evse_status_history_2026_11",
                "evse_status_history_2026_12",
                "evse_status_history_2027_01",
                "evse_status_history_default",
            ],
        )
        ddls = [q for q, _ in pool.cursors[0].executed if q.startswith("CREATE TABLE")]
        self.assertEqual(len(ddls), 4)
        self.assertIn("evse_status_history_2026_11", ddls[0])
        self.assertIn("evse_status_history_default", ddls[-1])

    def test_initial_schema_migration_contains_required_objects(self) -> None:
        sql_path = Path(__file__).resolve().parents[1] / "migrations" / "001_initial_schema.sql"
        sql = sql_path.read_text(encoding="utf-8")
        for expected in (
            "CREATE EXTENSION IF NOT EXISTS postgis",
            "CREATE TABLE IF NOT EXISTS schema_migrations",
            "CREATE TABLE IF NOT EXISTS operators",
            "CREATE TABLE IF NOT EXISTS operators_history",
            "CREATE TABLE IF NOT EXISTS locations",
            "GEOGRAPHY(Point, 4326) GENERATED ALWAYS AS",
            "USING GIST (geog)",
            "CREATE TABLE IF NOT EXISTS locations_history",
            "CREATE TABLE IF NOT EXISTS evses",
            "REFERENCES locations (country_code, party_id, location_id)",
            "CREATE TABLE IF NOT EXISTS evses_history",
            "CREATE TABLE IF NOT EXISTS tariffs",
            "CREATE TABLE IF NOT EXISTS tariffs_history",
            "CREATE TABLE IF NOT EXISTS evse_current_status",
            "CREATE TABLE IF NOT EXISTS evse_status_history",
            "PARTITION BY RANGE (status_at)",
            "USING BRIN (status_at)",
        ):
            self.assertIn(expected, sql)


if __name__ == "__main__":
    unittest.main()
