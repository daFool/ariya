"""Tests for AfirRepository status transition logic and reference sync safeguards."""

from __future__ import annotations

import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from ariya.models import EvseRecord, EvseStatusEvent, LocationRecord, OperatorRecord
from ariya.repository import AfirRepository


class _InMemoryStatusDB:
    """In-memory fake PostgreSQL cursor supporting AfirRepository.apply_status_events."""

    def __init__(self) -> None:
        self.current: dict[str, dict[str, Any]] = {}
        self.history: list[dict[str, Any]] = []

    @asynccontextmanager
    async def connection(self) -> Any:
        db = self

        class _Cursor:
            def __init__(self) -> None:
                self._row: Any = None

            async def __aenter__(self) -> _Cursor:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            async def execute(self, query: str, params: Any = None) -> None:
                q = " ".join(query.split())
                if q.startswith("SELECT status, status_at FROM evse_current_status"):
                    rec = db.current.get(params[0])
                    self._row = (rec["status"], rec["status_at"]) if rec else None
                elif q.startswith("INSERT INTO evse_current_status"):
                    evse_id, status, status_at, api_mod, source = params
                    db.current[evse_id] = {
                        "status": status,
                        "status_at": status_at,
                        "api_modified_at": api_mod,
                        "source": source,
                    }
                elif q.startswith("UPDATE evse_current_status"):
                    status, status_at, api_mod, source, evse_id = params
                    db.current[evse_id] = {
                        "status": status,
                        "status_at": status_at,
                        "api_modified_at": api_mod,
                        "source": source,
                    }
                elif q.startswith("INSERT INTO evse_status_history"):
                    if "VALUES (%s, NULL, %s, %s, %s)" in q:
                        evse_id, status, status_at, source = params
                        prev = None
                    else:
                        evse_id, prev, status, status_at, source = params
                    db.history.append(
                        {
                            "evse_id": evse_id,
                            "previous_status": prev,
                            "status": status,
                            "status_at": status_at,
                            "source": source,
                        }
                    )

            async def fetchone(self) -> Any:
                return self._row

        class _Conn:
            @asynccontextmanager
            async def transaction(self) -> Any:
                yield

            def cursor(self) -> _Cursor:
                return _Cursor()

        yield _Conn()


class _RecordingSyncPool:
    """Records SQL statements and COPY rows issued by bulk sync methods."""

    def __init__(self, *, active_exists: bool = False) -> None:
        self.active_exists = active_exists
        self.queries: list[str] = []
        self.copied_rows: dict[str, list[tuple[Any, ...]]] = {}

    @asynccontextmanager
    async def connection(self) -> Any:
        pool = self

        class _Copy:
            def __init__(self, target: str) -> None:
                self._target = target

            async def __aenter__(self) -> _Copy:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            async def write_row(self, row: tuple[Any, ...]) -> None:
                pool.copied_rows.setdefault(self._target, []).append(row)

        class _Cursor:
            def __init__(self) -> None:
                self._result: Any = None

            async def __aenter__(self) -> _Cursor:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            async def execute(self, query: str, params: Any = None) -> None:
                compact = " ".join(query.split())
                pool.queries.append(compact)
                if compact.startswith("SELECT EXISTS"):
                    self._result = (pool.active_exists,)
                elif compact == "SELECT now()":
                    self._result = (datetime(2026, 11, 29, 12, 0, tzinfo=UTC),)
                elif "COUNT(*) FILTER (WHERE change_type = 'CREATED')" in compact:
                    self._result = (1, 0, 0)
                elif compact.startswith("WITH removed AS"):
                    self._result = (0,)
                elif compact.startswith("WITH inserted AS") or compact.startswith("WITH upserted AS"):
                    self._result = (1,)

            def copy(self, statement: str) -> _Copy:
                compact = " ".join(statement.split())
                pool.queries.append(compact)
                table = compact.split()[1]
                return _Copy(table)

            async def fetchone(self) -> Any:
                return self._result

        class _Conn:
            @asynccontextmanager
            async def transaction(self) -> Any:
                yield

            def cursor(self) -> _Cursor:
                return _Cursor()

        yield _Conn()


class RepositoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_apply_status_events_timestamp_and_transition_rules(self) -> None:
        db = _InMemoryStatusDB()
        repo = AfirRepository(db)
        t0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)

        # 1. First observation -> current inserted + history inserted with previous_status=None.
        s1 = await repo.apply_status_events(
            [EvseStatusEvent("E1", "AVAILABLE", t0, None, "REST")]
        )
        self.assertEqual((s1.current_upserted, s1.history_inserted, s1.ignored), (1, 1, 0))
        self.assertEqual(db.history[-1]["previous_status"], None)

        # 2. Stale event (older timestamp) -> ignored.
        s2 = await repo.apply_status_events(
            [EvseStatusEvent("E1", "CHARGING", t0 - timedelta(seconds=5), None, "MQTT")]
        )
        self.assertEqual((s2.current_upserted, s2.history_inserted, s2.ignored), (0, 0, 1))
        self.assertEqual(db.current["E1"]["status"], "AVAILABLE")

        # 3. Exact duplicate (same timestamp, same status) -> ignored.
        s3 = await repo.apply_status_events(
            [EvseStatusEvent("E1", "AVAILABLE", t0, None, "MQTT")]
        )
        self.assertEqual((s3.current_upserted, s3.history_inserted, s3.ignored), (0, 0, 1))

        # 4. Same timestamp, DIFFERENT status -> updated + history recorded.
        s4 = await repo.apply_status_events(
            [EvseStatusEvent("E1", "CHARGING", t0, None, "MQTT")]
        )
        self.assertEqual((s4.current_upserted, s4.history_inserted, s4.ignored), (1, 1, 0))
        self.assertEqual(db.history[-1]["previous_status"], "AVAILABLE")
        self.assertEqual(db.history[-1]["status"], "CHARGING")

        # 5. Newer timestamp, SAME status -> current updated, NO history row.
        s5 = await repo.apply_status_events(
            [EvseStatusEvent("E1", "CHARGING", t0 + timedelta(seconds=10), None, "MQTT")]
        )
        self.assertEqual((s5.current_upserted, s5.history_inserted, s5.ignored), (1, 0, 0))
        self.assertEqual(len(db.history), 2)

        # 6. Burst with multiple transitions for the same EVSE -> both recorded in order.
        s6 = await repo.apply_status_events(
            [
                EvseStatusEvent("E1", "AVAILABLE", t0 + timedelta(seconds=20), None, "MQTT"),
                EvseStatusEvent("E1", "OUTOFORDER", t0 + timedelta(seconds=30), None, "MQTT"),
            ]
        )
        self.assertEqual((s6.current_upserted, s6.history_inserted, s6.ignored), (2, 2, 0))
        self.assertEqual(
            [(h["previous_status"], h["status"]) for h in db.history],
            [
                (None, "AVAILABLE"),
                ("AVAILABLE", "CHARGING"),
                ("CHARGING", "AVAILABLE"),
                ("AVAILABLE", "OUTOFORDER"),
            ],
        )

    async def test_empty_snapshot_guard_blocks_accidental_wipe(self) -> None:
        pool = _RecordingSyncPool(active_exists=True)
        repo = AfirRepository(pool)

        with self.assertRaises(ValueError):
            await repo.sync_operators([])
        with self.assertRaises(ValueError):
            await repo.sync_locations_and_evses([], [])
        with self.assertRaises(ValueError):
            await repo.sync_tariffs([])

    async def test_locations_synced_before_evses_in_same_transaction(self) -> None:
        pool = _RecordingSyncPool()
        repo = AfirRepository(pool)

        loc = LocationRecord(
            country_code="FI",
            party_id="ABC",
            location_id="L1",
            name="Test",
            street="Katu 1",
            city="Helsinki",
            postal_code="00100",
            address_country_code="FIN",
            parking_type="PARKING_LOT",
            charging_when_closed=True,
            latitude=60.17,
            longitude=24.94,
            content_hash="h1",
            raw_payload={"type": "Feature"},
            source_created_at=None,
            source_updated_at=None,
        )
        evse = EvseRecord(
            evse_id="FI*ABC*E1",
            country_code="FI",
            party_id="ABC",
            location_id="L1",
            physical_reference="1",
            floor_level=None,
            max_power_kw=Decimal("150.00"),
            power_types=["DC"],
            connector_standards=["IEC_62196_T2_COMBO"],
            capabilities=["RFID_READER"],
            tariff_ids=["T1"],
            connectors=[],
            content_hash="h2",
            raw_payload={"id": "FI*ABC*E1"},
            source_created_at=None,
            source_updated_at=None,
        )

        loc_stats, evse_stats = await repo.sync_locations_and_evses([loc], [evse])
        self.assertEqual(loc_stats.created, 1)
        self.assertEqual(evse_stats.created, 1)

        loc_upsert_idx = next(
            i for i, q in enumerate(pool.queries) if q.startswith("INSERT INTO locations (")
        )
        evse_upsert_idx = next(
            i for i, q in enumerate(pool.queries) if q.startswith("INSERT INTO evses (")
        )
        self.assertLess(loc_upsert_idx, evse_upsert_idx)
        self.assertEqual(len(pool.copied_rows["tmp_locations"]), 1)
        self.assertEqual(len(pool.copied_rows["tmp_evses"]), 1)

        op = OperatorRecord("FI", "ABC", "FI*ABC", "ABC", None, "h0", {"id": "FI*ABC"})
        op_stats = await repo.sync_operators([op])
        self.assertEqual(op_stats.created, 1)


if __name__ == "__main__":
    unittest.main()
