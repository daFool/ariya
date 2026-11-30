"""Top-level async lifecycle orchestrator with SIGTERM/SIGINT graceful shutdown."""

from __future__ import annotations

import asyncio
import logging
import signal
from contextlib import suppress

from ariya import __version__
from ariya.api_client import AfirRestClient
from ariya.config import Settings
from ariya.db import (
    create_db_pool,
    ensure_status_history_partitions,
    ping_database,
    run_migrations,
)
from ariya.health import HealthServer, HealthState
from ariya.logging_config import configure_logging
from ariya.mqtt_listener import MqttStatusListener
from ariya.repository import AfirRepository
from ariya.scheduler import ReferenceSyncScheduler

logger = logging.getLogger(__name__)


def _install_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    shutdown_event: asyncio.Event,
) -> None:
    def _handle_signal(sig: signal.Signals) -> None:
        if not shutdown_event.is_set():
            logger.info("Received %s; initiating graceful shutdown", sig.name)
            shutdown_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _handle_signal, sig)
        except NotImplementedError:
            # Windows fallback if run outside Linux containers.
            signal.signal(sig, lambda _s, _f, _sig=sig: _handle_signal(_sig))


async def run_application(settings: Settings) -> None:
    """Run migrations, start healthcheck, launch sync tasks & MQTT listener, and handle shutdown."""
    configure_logging(level=settings.log_level, log_format=settings.log_format)
    logger.info("Starting ariya AFIR collector v%s", __version__)

    if settings.digitraffic_user_is_default:
        logger.warning(
            "DIGITRAFFIC_USER is not set; using default %r. "
            "Set DIGITRAFFIC_USER to identify your organization/application.",
            settings.digitraffic_user,
        )

    shutdown_event = asyncio.Event()
    _install_signal_handlers(asyncio.get_running_loop(), shutdown_event)

    health_state = HealthState()
    pool = await create_db_pool(settings)
    health_server: HealthServer | None = None
    api_client = AfirRestClient(settings)
    tasks: list[asyncio.Task[None]] = []

    try:
        # 1. Apply schema migrations & ensure status history partitions exist before syncing.
        await run_migrations(pool, settings.migrations_dir)
        await ensure_status_history_partitions(
            pool,
            lookahead_months=settings.partition_lookahead_months,
        )
        health_state.mark_migrations_done()

        # 2. Start HTTP healthcheck server (/healthz, /readyz).
        if settings.health_port > 0:
            health_server = HealthServer(
                host=settings.health_host,
                port=settings.health_port,
                state=health_state,
                db_check=lambda: ping_database(pool),
                mqtt_grace_seconds=settings.health_mqtt_grace_seconds,
            )
            await health_server.start()

        # 3. Launch concurrent reference sync scheduler and real-time MQTT status listener.
        repository = AfirRepository(pool)
        scheduler = ReferenceSyncScheduler(
            settings=settings,
            api_client=api_client,
            repository=repository,
            pool=pool,
            health_state=health_state,
        )
        mqtt_listener = MqttStatusListener(
            settings=settings,
            api_client=api_client,
            repository=repository,
            health_state=health_state,
        )

        tasks = scheduler.create_tasks(shutdown_event)
        tasks.append(
            asyncio.create_task(
                mqtt_listener.run(shutdown_event),
                name="mqtt-status-listener",
            )
        )

        shutdown_waiter = asyncio.create_task(shutdown_event.wait(), name="shutdown-waiter")
        try:
            done, _ = await asyncio.wait(
                [*tasks, shutdown_waiter],
                return_when=asyncio.FIRST_COMPLETED,
            )

            # If a worker task died unexpectedly before shutdown_event was set, propagate failure.
            for finished in done:
                if finished is shutdown_waiter:
                    continue
                exc = finished.exception()
                if exc is not None:
                    logger.error("Background task %s crashed unexpectedly", finished.get_name(), exc_info=exc)
                    shutdown_event.set()
                    raise exc
        finally:
            shutdown_waiter.cancel()
            with suppress(asyncio.CancelledError):
                await shutdown_waiter

        # 4. Graceful shutdown: give tasks time to complete in-flight transactions before cancelling.
        shutdown_event.set()
        if tasks:
            done_tasks, pending_tasks = await asyncio.wait(tasks, timeout=15.0)
            for pending in pending_tasks:
                logger.warning("Cancelling task %s after shutdown grace period", pending.get_name())
                pending.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            for finished in done_tasks:
                if not finished.cancelled():
                    exc = finished.exception()
                    if exc is not None:
                        logger.error("Task %s exited with error", finished.get_name(), exc_info=exc)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        if health_server is not None:
            await health_server.close()
        await api_client.close()
        await pool.close()
        logger.info("Shutdown complete")
