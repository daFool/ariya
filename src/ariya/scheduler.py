"""Scheduled periodic sync tasks for reference data and partition maintenance."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from ariya.api_client import AfirRestClient
from ariya.config import Settings
from ariya.db import ensure_status_history_partitions
from ariya.health import HealthState
from ariya.repository import AfirRepository
from ariya.transform import parse_locations_and_evses, parse_operators, parse_tariffs

logger = logging.getLogger(__name__)


async def _wait_or_shutdown(shutdown_event: asyncio.Event, delay_seconds: float) -> bool:
    """Sleep for delay_seconds unless shutdown_event triggers first. Returns True if shutting down."""
    try:
        await asyncio.wait_for(shutdown_event.wait(), timeout=delay_seconds)
        return True
    except TimeoutError:
        return shutdown_event.is_set()


async def run_periodic_job(
    *,
    name: str,
    interval_seconds: int,
    job: Callable[[], Awaitable[None]],
    shutdown_event: asyncio.Event,
    run_immediately: bool = True,
    initial_retry_seconds: float = 30.0,
    max_retry_seconds: float = 900.0,
) -> None:
    """Run an async job on a fixed interval with exponential backoff on errors."""
    if not run_immediately:
        if await _wait_or_shutdown(shutdown_event, float(interval_seconds)):
            return

    consecutive_failures = 0

    while not shutdown_event.is_set():
        try:
            await job()
            consecutive_failures = 0
            sleep_for = float(interval_seconds)
        except asyncio.CancelledError:
            raise
        except Exception:
            consecutive_failures += 1
            retry_delay = min(
                initial_retry_seconds * (2 ** (consecutive_failures - 1)),
                max_retry_seconds,
                float(interval_seconds),
            )
            logger.exception(
                "Scheduled job %r failed (consecutive_failures=%d); retrying in %.0fs",
                name,
                consecutive_failures,
                retry_delay,
            )
            sleep_for = retry_delay

        if await _wait_or_shutdown(shutdown_event, sleep_for):
            break

    logger.info("Scheduled job %r stopped", name)


class ReferenceSyncScheduler:
    """Coordinates periodic REST snapshots for operators, locations+EVSEs, tariffs, and partitions."""

    def __init__(
        self,
        settings: Settings,
        api_client: AfirRestClient,
        repository: AfirRepository,
        pool: Any,
        health_state: HealthState,
    ) -> None:
        self._settings = settings
        self._api_client = api_client
        self._repository = repository
        self._pool = pool
        self._health_state = health_state

    async def sync_operators_once(self) -> None:
        logger.info("Starting operators sync from /operators")
        result = await self._api_client.fetch_operators()
        if result.not_modified:
            self._health_state.mark_operators_synced()
            logger.info("Operators unchanged (HTTP 304); skipping DB update")
            return
        records = parse_operators(result.data)
        stats = await self._repository.sync_operators(records)
        self._health_state.mark_operators_synced()
        logger.info(
            "Operators sync complete: incoming=%d created=%d updated=%d restored=%d unchanged=%d removed=%d",
            stats.total_incoming,
            stats.created,
            stats.updated,
            stats.restored,
            stats.unchanged,
            stats.removed,
        )

    async def sync_locations_and_evses_once(self) -> None:
        logger.info("Starting locations & EVSEs sync from /locations/all")
        result = await self._api_client.fetch_locations()
        if result.not_modified:
            self._health_state.mark_locations_synced()
            logger.info("Locations & EVSEs unchanged (HTTP 304); skipping DB update")
            return
        locations, evses = parse_locations_and_evses(result.data)
        loc_stats, evse_stats = await self._repository.sync_locations_and_evses(locations, evses)
        self._health_state.mark_locations_synced()
        logger.info(
            "Locations sync complete: incoming=%d created=%d updated=%d restored=%d unchanged=%d removed=%d",
            loc_stats.total_incoming,
            loc_stats.created,
            loc_stats.updated,
            loc_stats.restored,
            loc_stats.unchanged,
            loc_stats.removed,
        )
        logger.info(
            "EVSEs sync complete: incoming=%d created=%d updated=%d restored=%d unchanged=%d removed=%d",
            evse_stats.total_incoming,
            evse_stats.created,
            evse_stats.updated,
            evse_stats.restored,
            evse_stats.unchanged,
            evse_stats.removed,
        )

    async def sync_tariffs_once(self) -> None:
        logger.info("Starting tariffs sync from /tariffs/all")
        result = await self._api_client.fetch_tariffs()
        if result.not_modified:
            self._health_state.mark_tariffs_synced()
            logger.info("Tariffs unchanged (HTTP 304); skipping DB update")
            return
        records = parse_tariffs(result.data)
        stats = await self._repository.sync_tariffs(records)
        self._health_state.mark_tariffs_synced()
        logger.info(
            "Tariffs sync complete: incoming=%d created=%d updated=%d restored=%d unchanged=%d removed=%d",
            stats.total_incoming,
            stats.created,
            stats.updated,
            stats.restored,
            stats.unchanged,
            stats.removed,
        )

    async def maintain_partitions_once(self) -> None:
        await ensure_status_history_partitions(
            self._pool,
            lookahead_months=self._settings.partition_lookahead_months,
        )

    def create_tasks(self, shutdown_event: asyncio.Event) -> list[asyncio.Task[None]]:
        """Spawn background tasks for all scheduled sync jobs."""
        return [
            asyncio.create_task(
                run_periodic_job(
                    name="operators-sync",
                    interval_seconds=self._settings.operators_sync_interval_seconds,
                    job=self.sync_operators_once,
                    shutdown_event=shutdown_event,
                    run_immediately=True,
                ),
                name="operators-sync",
            ),
            asyncio.create_task(
                run_periodic_job(
                    name="locations-sync",
                    interval_seconds=self._settings.locations_sync_interval_seconds,
                    job=self.sync_locations_and_evses_once,
                    shutdown_event=shutdown_event,
                    run_immediately=True,
                ),
                name="locations-sync",
            ),
            asyncio.create_task(
                run_periodic_job(
                    name="tariffs-sync",
                    interval_seconds=self._settings.tariffs_sync_interval_seconds,
                    job=self.sync_tariffs_once,
                    shutdown_event=shutdown_event,
                    run_immediately=True,
                ),
                name="tariffs-sync",
            ),
            asyncio.create_task(
                run_periodic_job(
                    name="partition-maintenance",
                    interval_seconds=self._settings.partition_maintenance_interval_seconds,
                    job=self.maintain_partitions_once,
                    shutdown_event=shutdown_event,
                    run_immediately=False,
                ),
                name="partition-maintenance",
            ),
        ]
