"""Resilient MQTT WebSocket listener with pre-snapshot buffering and ordered flush."""

from __future__ import annotations

import asyncio
import logging
import re
import ssl
import uuid
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from ariya.api_client import AfirRestClient
from ariya.config import Settings
from ariya.health import HealthState
from ariya.models import EvseStatusEvent
from ariya.repository import AfirRepository
from ariya.transform import parse_mqtt_status, parse_rest_statuses

logger = logging.getLogger(__name__)

_SAFE_CLIENT_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _build_mqtt_client_id(digitraffic_user: str) -> str:
    prefix = _SAFE_CLIENT_ID_RE.sub("-", digitraffic_user).strip("-")[:32] or "ariya"
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _default_mqtt_client_factory(settings: Settings) -> Any:
    import aiomqtt

    tls_context = ssl.create_default_context() if settings.mqtt_use_tls else None
    return aiomqtt.Client(
        hostname=settings.mqtt_host,
        port=settings.mqtt_port,
        transport="websockets",
        websocket_path=settings.mqtt_ws_path,
        tls_context=tls_context,
        keepalive=settings.mqtt_keepalive,
        identifier=_build_mqtt_client_id(settings.digitraffic_user),
    )


class MqttStatusListener:
    """Subscribes to status-v1/#, buffers messages while REST snapshot loads, then streams."""

    def __init__(
        self,
        settings: Settings,
        api_client: AfirRestClient,
        repository: AfirRepository,
        health_state: HealthState,
        *,
        client_factory: Callable[[Settings], Any] | None = None,
    ) -> None:
        self._settings = settings
        self._api_client = api_client
        self._repository = repository
        self._health_state = health_state
        self._client_factory = client_factory or _default_mqtt_client_factory

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Main reconnect loop running until shutdown_event is set."""
        backoff = self._settings.mqtt_reconnect_min_seconds

        while not shutdown_event.is_set():
            try:
                await self._run_single_session(shutdown_event)
                # Clean exit due to shutdown_event
                backoff = self._settings.mqtt_reconnect_min_seconds
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._health_state.mark_mqtt_disconnected(str(exc))
                if shutdown_event.is_set():
                    break
                logger.warning(
                    "MQTT session interrupted (%s); reconnecting in %.1fs",
                    exc,
                    backoff,
                    exc_info=logger.isEnabledFor(logging.DEBUG),
                )
                try:
                    await asyncio.wait_for(shutdown_event.wait(), timeout=backoff)
                except TimeoutError:
                    pass
                backoff = min(backoff * 2.0, self._settings.mqtt_reconnect_max_seconds)

        self._health_state.mark_mqtt_disconnected("shutdown")
        logger.info("MQTT status listener stopped")

    async def _run_single_session(self, shutdown_event: asyncio.Event) -> None:
        client = self._client_factory(self._settings)
        logger.info(
            "Connecting to MQTT broker %s:%d%s (topic=%s, tls=%s)",
            self._settings.mqtt_host,
            self._settings.mqtt_port,
            self._settings.mqtt_ws_path,
            self._settings.mqtt_topic,
            self._settings.mqtt_use_tls,
        )

        async with client:
            await client.subscribe(self._settings.mqtt_topic)
            self._health_state.mark_mqtt_connected()
            logger.info("Subscribed to MQTT topic %s; buffering messages before REST snapshot",
                        self._settings.mqtt_topic)

            queue: asyncio.Queue[tuple[str, bytes | str] | None] = asyncio.Queue()
            reader_error: list[BaseException] = []

            async def _reader() -> None:
                try:
                    async for message in client.messages:
                        if shutdown_event.is_set():
                            break
                        if queue.qsize() >= self._settings.mqtt_max_buffer_size:
                            # Drop oldest item only under extreme backpressure to bound memory.
                            with suppress(asyncio.QueueEmpty):
                                queue.get_nowait()
                            logger.error(
                                "MQTT buffer reached limit (%d); dropped oldest message",
                                self._settings.mqtt_max_buffer_size,
                            )
                        queue.put_nowait((str(message.topic), message.payload))
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    reader_error.append(exc)
                finally:
                    queue.put_nowait(None)

            reader_task = asyncio.create_task(_reader(), name="mqtt-reader")
            try:
                # 1. Fetch & apply REST status snapshot while MQTT reader buffers messages.
                await self._sync_rest_status_snapshot(reader_task, shutdown_event)
                if shutdown_event.is_set():
                    return

                # 2. Drain all buffered MQTT messages in strict arrival order.
                buffered_count = queue.qsize()
                if buffered_count > 0:
                    logger.info("Flushing %d buffered MQTT status message(s)", buffered_count)
                await self._drain_available(queue, reader_error)

                self._health_state.mark_status_synced()
                logger.info("Initial/reconnect status reconciliation complete; streaming live MQTT")

                # 3. Stream live MQTT messages until disconnect or shutdown.
                await self._stream_loop(queue, reader_error, shutdown_event)
            finally:
                reader_task.cancel()
                with suppress(asyncio.CancelledError):
                    await reader_task

    async def _sync_rest_status_snapshot(
        self,
        reader_task: asyncio.Task[None],
        shutdown_event: asyncio.Event,
    ) -> None:
        """Fetch /locations/statuses/all and apply it while monitoring MQTT reader health."""
        snapshot_task = asyncio.create_task(
            self._fetch_and_apply_snapshot(),
            name="rest-status-snapshot",
        )
        shutdown_waiter = asyncio.create_task(shutdown_event.wait(), name="snapshot-shutdown-wait")
        try:
            done, _pending = await asyncio.wait(
                {snapshot_task, reader_task, shutdown_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )

            if shutdown_waiter in done:
                snapshot_task.cancel()
                with suppress(asyncio.CancelledError):
                    await snapshot_task
                return

            if reader_task in done and snapshot_task not in done:
                snapshot_task.cancel()
                with suppress(asyncio.CancelledError):
                    await snapshot_task
                raise RuntimeError("MQTT connection closed while REST status snapshot was running")

            await snapshot_task
        finally:
            shutdown_waiter.cancel()
            with suppress(asyncio.CancelledError):
                await shutdown_waiter

    async def _fetch_and_apply_snapshot(self) -> None:
        result = await self._api_client.fetch_statuses()
        if result.data is None:
            raise ValueError("Empty response body from /locations/statuses/all")
        events = parse_rest_statuses(result.data)
        stats = await self._repository.apply_status_snapshot(events)
        logger.info(
            "REST status snapshot applied: incoming=%d upserted=%d history_inserted=%d ignored=%d",
            stats.total_incoming,
            stats.current_upserted,
            stats.history_inserted,
            stats.ignored,
        )

    async def _drain_available(
        self,
        queue: asyncio.Queue[tuple[str, bytes | str] | None],
        reader_error: list[BaseException],
    ) -> bool:
        """Drain all messages currently in the queue in batches. Returns False if EOF sentinel hit."""
        batch_limit = self._settings.mqtt_flush_batch_size
        while True:
            raw_items: list[tuple[str, bytes | str]] = []
            hit_eof = False

            while len(raw_items) < batch_limit:
                try:
                    item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if item is None:
                    hit_eof = True
                    break
                raw_items.append(item)

            if raw_items:
                await self._process_raw_batch(raw_items)

            if hit_eof:
                if reader_error:
                    raise reader_error[0]
                return False

            if len(raw_items) < batch_limit:
                return True

    async def _stream_loop(
        self,
        queue: asyncio.Queue[tuple[str, bytes | str] | None],
        reader_error: list[BaseException],
        shutdown_event: asyncio.Event,
    ) -> None:
        batch_limit = self._settings.mqtt_flush_batch_size

        while not shutdown_event.is_set():
            get_task = asyncio.create_task(queue.get())
            shutdown_task = asyncio.create_task(shutdown_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {get_task, shutdown_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if shutdown_task in done:
                    get_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await get_task
                    return
                first_item = get_task.result()
            finally:
                shutdown_task.cancel()
                with suppress(asyncio.CancelledError):
                    await shutdown_task

            if first_item is None:
                if reader_error:
                    raise reader_error[0]
                raise ConnectionError("MQTT message stream ended unexpectedly")

            raw_items = [first_item]
            hit_eof = False
            while len(raw_items) < batch_limit:
                try:
                    nxt = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if nxt is None:
                    hit_eof = True
                    break
                raw_items.append(nxt)

            await self._process_raw_batch(raw_items)

            if hit_eof:
                if reader_error:
                    raise reader_error[0]
                raise ConnectionError("MQTT message stream ended unexpectedly")

    async def _process_raw_batch(self, raw_items: list[tuple[str, bytes | str]]) -> None:
        events: list[EvseStatusEvent] = []
        for topic, payload in raw_items:
            try:
                events.append(parse_mqtt_status(topic, payload))
            except Exception as exc:
                self._health_state.record_mqtt_parse_error()
                logger.warning("Ignoring malformed MQTT message on topic %r: %s", topic, exc)

        if not events:
            return

        stats = await self._repository.apply_status_events(events)
        self._health_state.record_mqtt_messages(
            received=len(events),
            history_inserted=stats.history_inserted,
        )
        logger.debug(
            "Processed MQTT batch: events=%d upserted=%d history_inserted=%d ignored=%d",
            stats.total_incoming,
            stats.current_upserted,
            stats.history_inserted,
            stats.ignored,
        )
