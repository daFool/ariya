"""PostgreSQL repositories for reference data diffing and EVSE status tracking."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from ariya.models import (
    EvseRecord,
    EvseStatusEvent,
    LocationRecord,
    OperatorRecord,
    ReferenceSyncStats,
    StatusSyncStats,
    TariffRecord,
)

logger = logging.getLogger(__name__)


def _to_json_str(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


class AfirRepository:
    """Async repository encapsulating reference data sync and status transition logic."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool
        self._status_lock = asyncio.Lock()

    async def sync_operators(
        self,
        records: Sequence[OperatorRecord],
        *,
        allow_empty: bool = False,
    ) -> ReferenceSyncStats:
        """Synchronize operators and record CREATED/UPDATED/RESTORED/REMOVED history."""
        async with self._pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    if not records and not allow_empty:
                        await cur.execute(
                            "SELECT EXISTS (SELECT 1 FROM operators WHERE is_active)"
                        )
                        row = await cur.fetchone()
                        if row and row[0]:
                            raise ValueError(
                                "Refusing to sync empty operator snapshot while active rows exist"
                            )

                    await cur.execute("SELECT now()")
                    sync_started_at: datetime = (await cur.fetchone())[0]

                    await cur.execute(
                        """
                        CREATE TEMP TABLE tmp_operators (
                            country_code TEXT NOT NULL,
                            party_id     TEXT NOT NULL,
                            operator_id  TEXT NOT NULL,
                            name         TEXT,
                            website      TEXT,
                            content_hash TEXT NOT NULL,
                            raw_payload  JSONB NOT NULL,
                            PRIMARY KEY (country_code, party_id)
                        ) ON COMMIT DROP
                        """
                    )

                    if records:
                        async with cur.copy(
                            """
                            COPY tmp_operators (
                                country_code, party_id, operator_id, name, website,
                                content_hash, raw_payload
                            ) FROM STDIN
                            """
                        ) as copy:
                            for rec in records:
                                await copy.write_row(
                                    (
                                        rec.country_code,
                                        rec.party_id,
                                        rec.operator_id,
                                        rec.name,
                                        rec.website,
                                        rec.content_hash,
                                        _to_json_str(rec.raw_payload),
                                    )
                                )

                    await cur.execute(
                        """
                        WITH changes AS (
                            INSERT INTO operators_history (
                                country_code, party_id, change_type, content_hash,
                                payload, observed_at
                            )
                            SELECT
                                s.country_code,
                                s.party_id,
                                CASE
                                    WHEN t.country_code IS NULL THEN 'CREATED'
                                    WHEN NOT t.is_active THEN 'RESTORED'
                                    ELSE 'UPDATED'
                                END,
                                s.content_hash,
                                s.raw_payload,
                                %s
                            FROM tmp_operators s
                            LEFT JOIN operators t
                              ON t.country_code = s.country_code
                             AND t.party_id = s.party_id
                            WHERE t.country_code IS NULL
                               OR NOT t.is_active
                               OR t.content_hash IS DISTINCT FROM s.content_hash
                            RETURNING change_type
                        )
                        SELECT
                            COUNT(*) FILTER (WHERE change_type = 'CREATED'),
                            COUNT(*) FILTER (WHERE change_type = 'UPDATED'),
                            COUNT(*) FILTER (WHERE change_type = 'RESTORED')
                        FROM changes
                        """,
                        (sync_started_at,),
                    )
                    created, updated, restored = await cur.fetchone()

                    await cur.execute(
                        """
                        INSERT INTO operators (
                            country_code, party_id, operator_id, name, website,
                            content_hash, raw_payload, is_active,
                            first_seen_at, last_seen_at, removed_at
                        )
                        SELECT
                            country_code, party_id, operator_id, name, website,
                            content_hash, raw_payload, true,
                            %s, %s, NULL
                        FROM tmp_operators
                        ON CONFLICT (country_code, party_id) DO UPDATE SET
                            operator_id  = EXCLUDED.operator_id,
                            name         = EXCLUDED.name,
                            website      = EXCLUDED.website,
                            content_hash = EXCLUDED.content_hash,
                            raw_payload  = EXCLUDED.raw_payload,
                            is_active    = true,
                            last_seen_at = EXCLUDED.last_seen_at,
                            removed_at   = NULL
                        """,
                        (sync_started_at, sync_started_at),
                    )

                    await cur.execute(
                        """
                        WITH removed AS (
                            UPDATE operators t
                            SET is_active  = false,
                                removed_at = %s
                            WHERE t.is_active = true
                              AND NOT EXISTS (
                                  SELECT 1 FROM tmp_operators s
                                  WHERE s.country_code = t.country_code
                                    AND s.party_id = t.party_id
                              )
                            RETURNING t.country_code, t.party_id, t.content_hash
                        ),
                        hist AS (
                            INSERT INTO operators_history (
                                country_code, party_id, change_type, content_hash,
                                payload, observed_at
                            )
                            SELECT country_code, party_id, 'REMOVED', content_hash, NULL, %s
                            FROM removed
                            RETURNING 1
                        )
                        SELECT COUNT(*) FROM hist
                        """,
                        (sync_started_at, sync_started_at),
                    )
                    removed = (await cur.fetchone())[0]

        unchanged = len(records) - (created + updated + restored)
        return ReferenceSyncStats(
            total_incoming=len(records),
            created=created,
            updated=updated,
            restored=restored,
            unchanged=max(unchanged, 0),
            removed=removed,
        )

    async def sync_locations_and_evses(
        self,
        locations: Sequence[LocationRecord],
        evses: Sequence[EvseRecord],
        *,
        allow_empty: bool = False,
    ) -> tuple[ReferenceSyncStats, ReferenceSyncStats]:
        """Atomically synchronize locations and their child EVSEs in one transaction."""
        async with self._pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    if not locations and not allow_empty:
                        await cur.execute(
                            "SELECT EXISTS (SELECT 1 FROM locations WHERE is_active)"
                        )
                        row = await cur.fetchone()
                        if row and row[0]:
                            raise ValueError(
                                "Refusing to sync empty locations snapshot while active rows exist"
                            )

                    await cur.execute("SELECT now()")
                    sync_started_at: datetime = (await cur.fetchone())[0]

                    loc_stats = await self._sync_locations_in_tx(cur, locations, sync_started_at)
                    evse_stats = await self._sync_evses_in_tx(cur, evses, sync_started_at)

        return loc_stats, evse_stats

    async def _sync_locations_in_tx(
        self,
        cur: Any,
        records: Sequence[LocationRecord],
        sync_started_at: datetime,
    ) -> ReferenceSyncStats:
        await cur.execute(
            """
            CREATE TEMP TABLE tmp_locations (
                country_code         TEXT NOT NULL,
                party_id             TEXT NOT NULL,
                location_id          TEXT NOT NULL,
                name                 TEXT,
                street               TEXT,
                city                 TEXT,
                postal_code          TEXT,
                address_country_code TEXT,
                parking_type         TEXT,
                charging_when_closed BOOLEAN,
                latitude             DOUBLE PRECISION,
                longitude            DOUBLE PRECISION,
                content_hash         TEXT NOT NULL,
                raw_payload          JSONB NOT NULL,
                source_created_at    TIMESTAMPTZ,
                source_updated_at    TIMESTAMPTZ,
                PRIMARY KEY (country_code, party_id, location_id)
            ) ON COMMIT DROP
            """
        )

        if records:
            async with cur.copy(
                """
                COPY tmp_locations (
                    country_code, party_id, location_id, name, street, city,
                    postal_code, address_country_code, parking_type,
                    charging_when_closed, latitude, longitude, content_hash,
                    raw_payload, source_created_at, source_updated_at
                ) FROM STDIN
                """
            ) as copy:
                for rec in records:
                    await copy.write_row(
                        (
                            rec.country_code,
                            rec.party_id,
                            rec.location_id,
                            rec.name,
                            rec.street,
                            rec.city,
                            rec.postal_code,
                            rec.address_country_code,
                            rec.parking_type,
                            rec.charging_when_closed,
                            rec.latitude,
                            rec.longitude,
                            rec.content_hash,
                            _to_json_str(rec.raw_payload),
                            rec.source_created_at,
                            rec.source_updated_at,
                        )
                    )

        await cur.execute(
            """
            WITH changes AS (
                INSERT INTO locations_history (
                    country_code, party_id, location_id, change_type,
                    content_hash, payload, source_updated_at, observed_at
                )
                SELECT
                    s.country_code,
                    s.party_id,
                    s.location_id,
                    CASE
                        WHEN t.location_id IS NULL THEN 'CREATED'
                        WHEN NOT t.is_active THEN 'RESTORED'
                        ELSE 'UPDATED'
                    END,
                    s.content_hash,
                    s.raw_payload,
                    s.source_updated_at,
                    %s
                FROM tmp_locations s
                LEFT JOIN locations t
                  ON t.country_code = s.country_code
                 AND t.party_id = s.party_id
                 AND t.location_id = s.location_id
                WHERE t.location_id IS NULL
                   OR NOT t.is_active
                   OR t.content_hash IS DISTINCT FROM s.content_hash
                RETURNING change_type
            )
            SELECT
                COUNT(*) FILTER (WHERE change_type = 'CREATED'),
                COUNT(*) FILTER (WHERE change_type = 'UPDATED'),
                COUNT(*) FILTER (WHERE change_type = 'RESTORED')
            FROM changes
            """,
            (sync_started_at,),
        )
        created, updated, restored = await cur.fetchone()

        # geog is a STORED generated column computed automatically from (longitude, latitude).
        await cur.execute(
            """
            INSERT INTO locations (
                country_code, party_id, location_id, name, street, city,
                postal_code, address_country_code, parking_type,
                charging_when_closed, latitude, longitude, content_hash,
                raw_payload, is_active, source_created_at, source_updated_at,
                first_seen_at, last_seen_at, removed_at
            )
            SELECT
                country_code, party_id, location_id, name, street, city,
                postal_code, address_country_code, parking_type,
                charging_when_closed, latitude, longitude, content_hash,
                raw_payload, true, source_created_at, source_updated_at,
                %s, %s, NULL
            FROM tmp_locations
            ON CONFLICT (country_code, party_id, location_id) DO UPDATE SET
                name                 = EXCLUDED.name,
                street               = EXCLUDED.street,
                city                 = EXCLUDED.city,
                postal_code          = EXCLUDED.postal_code,
                address_country_code = EXCLUDED.address_country_code,
                parking_type         = EXCLUDED.parking_type,
                charging_when_closed = EXCLUDED.charging_when_closed,
                latitude             = EXCLUDED.latitude,
                longitude            = EXCLUDED.longitude,
                content_hash         = EXCLUDED.content_hash,
                raw_payload          = EXCLUDED.raw_payload,
                is_active            = true,
                source_created_at    = EXCLUDED.source_created_at,
                source_updated_at    = EXCLUDED.source_updated_at,
                last_seen_at         = EXCLUDED.last_seen_at,
                removed_at           = NULL
            """,
            (sync_started_at, sync_started_at),
        )

        await cur.execute(
            """
            WITH removed AS (
                UPDATE locations t
                SET is_active  = false,
                    removed_at = %s
                WHERE t.is_active = true
                  AND NOT EXISTS (
                      SELECT 1 FROM tmp_locations s
                      WHERE s.country_code = t.country_code
                        AND s.party_id = t.party_id
                        AND s.location_id = t.location_id
                  )
                RETURNING t.country_code, t.party_id, t.location_id,
                          t.content_hash, t.source_updated_at
            ),
            hist AS (
                INSERT INTO locations_history (
                    country_code, party_id, location_id, change_type,
                    content_hash, payload, source_updated_at, observed_at
                )
                SELECT
                    country_code, party_id, location_id, 'REMOVED',
                    content_hash, NULL, source_updated_at, %s
                FROM removed
                RETURNING 1
            )
            SELECT COUNT(*) FROM hist
            """,
            (sync_started_at, sync_started_at),
        )
        removed = (await cur.fetchone())[0]

        unchanged = len(records) - (created + updated + restored)
        return ReferenceSyncStats(
            total_incoming=len(records),
            created=created,
            updated=updated,
            restored=restored,
            unchanged=max(unchanged, 0),
            removed=removed,
        )

    async def _sync_evses_in_tx(
        self,
        cur: Any,
        records: Sequence[EvseRecord],
        sync_started_at: datetime,
    ) -> ReferenceSyncStats:
        await cur.execute(
            """
            CREATE TEMP TABLE tmp_evses (
                evse_id             TEXT PRIMARY KEY,
                country_code        TEXT NOT NULL,
                party_id            TEXT NOT NULL,
                location_id         TEXT NOT NULL,
                physical_reference  TEXT,
                floor_level         TEXT,
                max_power_kw        NUMERIC(8, 2),
                power_types         TEXT[] NOT NULL,
                connector_standards TEXT[] NOT NULL,
                capabilities        TEXT[] NOT NULL,
                tariff_ids          TEXT[] NOT NULL,
                connectors          JSONB NOT NULL,
                content_hash        TEXT NOT NULL,
                raw_payload         JSONB NOT NULL,
                source_created_at   TIMESTAMPTZ,
                source_updated_at   TIMESTAMPTZ
            ) ON COMMIT DROP
            """
        )

        if records:
            async with cur.copy(
                """
                COPY tmp_evses (
                    evse_id, country_code, party_id, location_id,
                    physical_reference, floor_level, max_power_kw,
                    power_types, connector_standards, capabilities, tariff_ids,
                    connectors, content_hash, raw_payload,
                    source_created_at, source_updated_at
                ) FROM STDIN
                """
            ) as copy:
                for rec in records:
                    await copy.write_row(
                        (
                            rec.evse_id,
                            rec.country_code,
                            rec.party_id,
                            rec.location_id,
                            rec.physical_reference,
                            rec.floor_level,
                            rec.max_power_kw,
                            rec.power_types,
                            rec.connector_standards,
                            rec.capabilities,
                            rec.tariff_ids,
                            _to_json_str(rec.connectors),
                            rec.content_hash,
                            _to_json_str(rec.raw_payload),
                            rec.source_created_at,
                            rec.source_updated_at,
                        )
                    )

        await cur.execute(
            """
            WITH changes AS (
                INSERT INTO evses_history (
                    evse_id, country_code, party_id, location_id, change_type,
                    content_hash, payload, source_updated_at, observed_at
                )
                SELECT
                    s.evse_id,
                    s.country_code,
                    s.party_id,
                    s.location_id,
                    CASE
                        WHEN t.evse_id IS NULL THEN 'CREATED'
                        WHEN NOT t.is_active THEN 'RESTORED'
                        ELSE 'UPDATED'
                    END,
                    s.content_hash,
                    s.raw_payload,
                    s.source_updated_at,
                    %s
                FROM tmp_evses s
                LEFT JOIN evses t
                  ON t.evse_id = s.evse_id
                WHERE t.evse_id IS NULL
                   OR NOT t.is_active
                   OR t.content_hash IS DISTINCT FROM s.content_hash
                   OR t.country_code IS DISTINCT FROM s.country_code
                   OR t.party_id IS DISTINCT FROM s.party_id
                   OR t.location_id IS DISTINCT FROM s.location_id
                RETURNING change_type
            )
            SELECT
                COUNT(*) FILTER (WHERE change_type = 'CREATED'),
                COUNT(*) FILTER (WHERE change_type = 'UPDATED'),
                COUNT(*) FILTER (WHERE change_type = 'RESTORED')
            FROM changes
            """,
            (sync_started_at,),
        )
        created, updated, restored = await cur.fetchone()

        await cur.execute(
            """
            INSERT INTO evses (
                evse_id, country_code, party_id, location_id,
                physical_reference, floor_level, max_power_kw,
                power_types, connector_standards, capabilities, tariff_ids,
                connectors, content_hash, raw_payload, is_active,
                source_created_at, source_updated_at,
                first_seen_at, last_seen_at, removed_at
            )
            SELECT
                evse_id, country_code, party_id, location_id,
                physical_reference, floor_level, max_power_kw,
                power_types, connector_standards, capabilities, tariff_ids,
                connectors, content_hash, raw_payload, true,
                source_created_at, source_updated_at,
                %s, %s, NULL
            FROM tmp_evses
            ON CONFLICT (evse_id) DO UPDATE SET
                country_code        = EXCLUDED.country_code,
                party_id            = EXCLUDED.party_id,
                location_id         = EXCLUDED.location_id,
                physical_reference  = EXCLUDED.physical_reference,
                floor_level         = EXCLUDED.floor_level,
                max_power_kw        = EXCLUDED.max_power_kw,
                power_types         = EXCLUDED.power_types,
                connector_standards = EXCLUDED.connector_standards,
                capabilities        = EXCLUDED.capabilities,
                tariff_ids          = EXCLUDED.tariff_ids,
                connectors          = EXCLUDED.connectors,
                content_hash        = EXCLUDED.content_hash,
                raw_payload         = EXCLUDED.raw_payload,
                is_active           = true,
                source_created_at   = EXCLUDED.source_created_at,
                source_updated_at   = EXCLUDED.source_updated_at,
                last_seen_at        = EXCLUDED.last_seen_at,
                removed_at          = NULL
            """,
            (sync_started_at, sync_started_at),
        )

        await cur.execute(
            """
            WITH removed AS (
                UPDATE evses t
                SET is_active  = false,
                    removed_at = %s
                WHERE t.is_active = true
                  AND NOT EXISTS (
                      SELECT 1 FROM tmp_evses s
                      WHERE s.evse_id = t.evse_id
                  )
                RETURNING t.evse_id, t.country_code, t.party_id, t.location_id,
                          t.content_hash, t.source_updated_at
            ),
            hist AS (
                INSERT INTO evses_history (
                    evse_id, country_code, party_id, location_id, change_type,
                    content_hash, payload, source_updated_at, observed_at
                )
                SELECT
                    evse_id, country_code, party_id, location_id, 'REMOVED',
                    content_hash, NULL, source_updated_at, %s
                FROM removed
                RETURNING 1
            )
            SELECT COUNT(*) FROM hist
            """,
            (sync_started_at, sync_started_at),
        )
        removed = (await cur.fetchone())[0]

        unchanged = len(records) - (created + updated + restored)
        return ReferenceSyncStats(
            total_incoming=len(records),
            created=created,
            updated=updated,
            restored=restored,
            unchanged=max(unchanged, 0),
            removed=removed,
        )

    async def sync_tariffs(
        self,
        records: Sequence[TariffRecord],
        *,
        allow_empty: bool = False,
    ) -> ReferenceSyncStats:
        """Synchronize tariffs and record CREATED/UPDATED/RESTORED/REMOVED history."""
        async with self._pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    if not records and not allow_empty:
                        await cur.execute("SELECT EXISTS (SELECT 1 FROM tariffs WHERE is_active)")
                        row = await cur.fetchone()
                        if row and row[0]:
                            raise ValueError(
                                "Refusing to sync empty tariff snapshot while active rows exist"
                            )

                    await cur.execute("SELECT now()")
                    sync_started_at: datetime = (await cur.fetchone())[0]

                    await cur.execute(
                        """
                        CREATE TEMP TABLE tmp_tariffs (
                            country_code      TEXT NOT NULL,
                            party_id          TEXT NOT NULL,
                            tariff_id         TEXT NOT NULL,
                            currency          TEXT,
                            tariff_type       TEXT,
                            tax_included      TEXT,
                            start_at          TIMESTAMPTZ,
                            end_at            TIMESTAMPTZ,
                            elements          JSONB NOT NULL,
                            content_hash      TEXT NOT NULL,
                            raw_payload       JSONB NOT NULL,
                            source_updated_at TIMESTAMPTZ,
                            PRIMARY KEY (country_code, party_id, tariff_id)
                        ) ON COMMIT DROP
                        """
                    )

                    if records:
                        async with cur.copy(
                            """
                            COPY tmp_tariffs (
                                country_code, party_id, tariff_id, currency,
                                tariff_type, tax_included, start_at, end_at,
                                elements, content_hash, raw_payload, source_updated_at
                            ) FROM STDIN
                            """
                        ) as copy:
                            for rec in records:
                                await copy.write_row(
                                    (
                                        rec.country_code,
                                        rec.party_id,
                                        rec.tariff_id,
                                        rec.currency,
                                        rec.tariff_type,
                                        rec.tax_included,
                                        rec.start_at,
                                        rec.end_at,
                                        _to_json_str(rec.elements),
                                        rec.content_hash,
                                        _to_json_str(rec.raw_payload),
                                        rec.source_updated_at,
                                    )
                                )

                    await cur.execute(
                        """
                        WITH changes AS (
                            INSERT INTO tariffs_history (
                                country_code, party_id, tariff_id, change_type,
                                content_hash, payload, source_updated_at, observed_at
                            )
                            SELECT
                                s.country_code,
                                s.party_id,
                                s.tariff_id,
                                CASE
                                    WHEN t.tariff_id IS NULL THEN 'CREATED'
                                    WHEN NOT t.is_active THEN 'RESTORED'
                                    ELSE 'UPDATED'
                                END,
                                s.content_hash,
                                s.raw_payload,
                                s.source_updated_at,
                                %s
                            FROM tmp_tariffs s
                            LEFT JOIN tariffs t
                              ON t.country_code = s.country_code
                             AND t.party_id = s.party_id
                             AND t.tariff_id = s.tariff_id
                            WHERE t.tariff_id IS NULL
                               OR NOT t.is_active
                               OR t.content_hash IS DISTINCT FROM s.content_hash
                            RETURNING change_type
                        )
                        SELECT
                            COUNT(*) FILTER (WHERE change_type = 'CREATED'),
                            COUNT(*) FILTER (WHERE change_type = 'UPDATED'),
                            COUNT(*) FILTER (WHERE change_type = 'RESTORED')
                        FROM changes
                        """,
                        (sync_started_at,),
                    )
                    created, updated, restored = await cur.fetchone()

                    await cur.execute(
                        """
                        INSERT INTO tariffs (
                            country_code, party_id, tariff_id, currency,
                            tariff_type, tax_included, start_at, end_at,
                            elements, content_hash, raw_payload, is_active,
                            source_updated_at, first_seen_at, last_seen_at, removed_at
                        )
                        SELECT
                            country_code, party_id, tariff_id, currency,
                            tariff_type, tax_included, start_at, end_at,
                            elements, content_hash, raw_payload, true,
                            source_updated_at, %s, %s, NULL
                        FROM tmp_tariffs
                        ON CONFLICT (country_code, party_id, tariff_id) DO UPDATE SET
                            currency          = EXCLUDED.currency,
                            tariff_type       = EXCLUDED.tariff_type,
                            tax_included      = EXCLUDED.tax_included,
                            start_at          = EXCLUDED.start_at,
                            end_at            = EXCLUDED.end_at,
                            elements          = EXCLUDED.elements,
                            content_hash      = EXCLUDED.content_hash,
                            raw_payload       = EXCLUDED.raw_payload,
                            is_active         = true,
                            source_updated_at = EXCLUDED.source_updated_at,
                            last_seen_at      = EXCLUDED.last_seen_at,
                            removed_at        = NULL
                        """,
                        (sync_started_at, sync_started_at),
                    )

                    await cur.execute(
                        """
                        WITH removed AS (
                            UPDATE tariffs t
                            SET is_active  = false,
                                removed_at = %s
                            WHERE t.is_active = true
                              AND NOT EXISTS (
                                  SELECT 1 FROM tmp_tariffs s
                                  WHERE s.country_code = t.country_code
                                    AND s.party_id = t.party_id
                                    AND s.tariff_id = t.tariff_id
                              )
                            RETURNING t.country_code, t.party_id, t.tariff_id,
                                      t.content_hash, t.source_updated_at
                        ),
                        hist AS (
                            INSERT INTO tariffs_history (
                                country_code, party_id, tariff_id, change_type,
                                content_hash, payload, source_updated_at, observed_at
                            )
                            SELECT
                                country_code, party_id, tariff_id, 'REMOVED',
                                content_hash, NULL, source_updated_at, %s
                            FROM removed
                            RETURNING 1
                        )
                        SELECT COUNT(*) FROM hist
                        """,
                        (sync_started_at, sync_started_at),
                    )
                    removed = (await cur.fetchone())[0]

        unchanged = len(records) - (created + updated + restored)
        return ReferenceSyncStats(
            total_incoming=len(records),
            created=created,
            updated=updated,
            restored=restored,
            unchanged=max(unchanged, 0),
            removed=removed,
        )

    async def apply_status_snapshot(
        self,
        events: Sequence[EvseStatusEvent],
    ) -> StatusSyncStats:
        """Bulk-apply a deduplicated REST status snapshot via TEMP TABLE + COPY."""
        if not events:
            return StatusSyncStats(total_incoming=0)

        async with self._status_lock:
            async with self._pool.connection() as conn:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        await cur.execute(
                            """
                            CREATE TEMP TABLE tmp_evse_statuses (
                                evse_id         TEXT PRIMARY KEY,
                                status          TEXT NOT NULL,
                                status_at       TIMESTAMPTZ NOT NULL,
                                api_modified_at TIMESTAMPTZ,
                                source          TEXT NOT NULL
                            ) ON COMMIT DROP
                            """
                        )

                        async with cur.copy(
                            """
                            COPY tmp_evse_statuses (
                                evse_id, status, status_at, api_modified_at, source
                            ) FROM STDIN
                            """
                        ) as copy:
                            for ev in events:
                                await copy.write_row(
                                    (
                                        ev.evse_id,
                                        ev.status,
                                        ev.status_at,
                                        ev.api_modified_at,
                                        ev.source,
                                    )
                                )

                        await cur.execute(
                            """
                            WITH inserted AS (
                                INSERT INTO evse_status_history (
                                    evse_id, previous_status, status, status_at, source
                                )
                                SELECT
                                    s.evse_id,
                                    cur.status,
                                    s.status,
                                    s.status_at,
                                    s.source
                                FROM tmp_evse_statuses s
                                LEFT JOIN evse_current_status cur
                                  ON cur.evse_id = s.evse_id
                                WHERE cur.evse_id IS NULL
                                   OR (
                                       s.status_at >= cur.status_at
                                       AND s.status IS DISTINCT FROM cur.status
                                   )
                                RETURNING 1
                            )
                            SELECT COUNT(*) FROM inserted
                            """
                        )
                        history_inserted = (await cur.fetchone())[0]

                        await cur.execute(
                            """
                            WITH upserted AS (
                                INSERT INTO evse_current_status (
                                    evse_id, status, status_at, api_modified_at,
                                    source, updated_at
                                )
                                SELECT
                                    evse_id, status, status_at, api_modified_at,
                                    source, now()
                                FROM tmp_evse_statuses
                                ON CONFLICT (evse_id) DO UPDATE SET
                                    status          = EXCLUDED.status,
                                    status_at       = EXCLUDED.status_at,
                                    api_modified_at = EXCLUDED.api_modified_at,
                                    source          = EXCLUDED.source,
                                    updated_at      = now()
                                WHERE EXCLUDED.status_at > evse_current_status.status_at
                                   OR (
                                       EXCLUDED.status_at = evse_current_status.status_at
                                       AND EXCLUDED.status IS DISTINCT FROM evse_current_status.status
                                   )
                                RETURNING 1
                            )
                            SELECT COUNT(*) FROM upserted
                            """
                        )
                        current_upserted = (await cur.fetchone())[0]

        ignored = max(len(events) - current_upserted, 0)
        return StatusSyncStats(
            total_incoming=len(events),
            history_inserted=history_inserted,
            current_upserted=current_upserted,
            ignored=ignored,
        )

    async def apply_status_events(
        self,
        events: Sequence[EvseStatusEvent],
    ) -> StatusSyncStats:
        """Apply ordered status events (e.g. live MQTT stream or buffered MQTT flush).

        Processes events sequentially inside one transaction so multiple transitions for
        the same evse_id within a burst are all faithfully recorded in evse_status_history.
        """
        if not events:
            return StatusSyncStats(total_incoming=0)

        history_inserted = 0
        current_upserted = 0
        ignored = 0

        async with self._status_lock:
            async with self._pool.connection() as conn:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        for ev in events:
                            await cur.execute(
                                """
                                SELECT status, status_at
                                FROM evse_current_status
                                WHERE evse_id = %s
                                FOR UPDATE
                                """,
                                (ev.evse_id,),
                            )
                            existing = await cur.fetchone()

                            if existing is None:
                                await cur.execute(
                                    """
                                    INSERT INTO evse_current_status (
                                        evse_id, status, status_at, api_modified_at,
                                        source, updated_at
                                    )
                                    VALUES (%s, %s, %s, %s, %s, now())
                                    """,
                                    (
                                        ev.evse_id,
                                        ev.status,
                                        ev.status_at,
                                        ev.api_modified_at,
                                        ev.source,
                                    ),
                                )
                                await cur.execute(
                                    """
                                    INSERT INTO evse_status_history (
                                        evse_id, previous_status, status, status_at, source
                                    )
                                    VALUES (%s, NULL, %s, %s, %s)
                                    """,
                                    (ev.evse_id, ev.status, ev.status_at, ev.source),
                                )
                                current_upserted += 1
                                history_inserted += 1
                                continue

                            old_status, old_status_at = existing
                            if ev.status_at < old_status_at:
                                ignored += 1
                                continue
                            if ev.status_at == old_status_at and ev.status == old_status:
                                ignored += 1
                                continue

                            await cur.execute(
                                """
                                UPDATE evse_current_status
                                SET status          = %s,
                                    status_at       = %s,
                                    api_modified_at = %s,
                                    source          = %s,
                                    updated_at      = now()
                                WHERE evse_id = %s
                                """,
                                (
                                    ev.status,
                                    ev.status_at,
                                    ev.api_modified_at,
                                    ev.source,
                                    ev.evse_id,
                                ),
                            )
                            current_upserted += 1

                            if ev.status != old_status:
                                await cur.execute(
                                    """
                                    INSERT INTO evse_status_history (
                                        evse_id, previous_status, status, status_at, source
                                    )
                                    VALUES (%s, %s, %s, %s, %s)
                                    """,
                                    (
                                        ev.evse_id,
                                        old_status,
                                        ev.status,
                                        ev.status_at,
                                        ev.source,
                                    ),
                                )
                                history_inserted += 1

        return StatusSyncStats(
            total_incoming=len(events),
            history_inserted=history_inserted,
            current_upserted=current_upserted,
            ignored=ignored,
        )
