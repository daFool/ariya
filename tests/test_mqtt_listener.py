"""Tests for MQTT buffering before REST snapshot, ordered flush, and reconnect."""

from __future__ import annotations

import asyncio
import unittest
from dataclasses import dataclass
from typing import Any

from ariya.api_client import FetchResult
from ariya.config import Settings
from ariya.health import HealthState
from ariya.models import EvseStatusEvent, StatusSyncStats
from ariya.mqtt_listener import MqttStatusListener


@dataclass
class _FakeMessage:
    topic: str
    payload: bytes


class _FakeMqttClient:
    def __init__(
        self,
        incoming: list[_FakeMessage | Exception],
        log: list[str],
        *,
        hold_open: asyncio.Event | None = None,
    ) -> None:
        self._incoming = list(incoming)
        self._log = log
        self._hold_open = hold_open
        self.subscribed_topics: list[str] = []

    async def __aenter__(self) -> _FakeMqttClient:
        self._log.append("mqtt:connect")
        return self

    async def __aexit__(self, *args: object) -> None:
        self._log.append("mqtt:disconnect")

    async def subscribe(self, topic: str) -> None:
        self.subscribed_topics.append(topic)
        self._log.append(f"mqtt:subscribe:{topic}")

    @property
    def messages(self) -> Any:
        async def _gen() -> Any:
            for item in self._incoming:
                await asyncio.sleep(0)
                if isinstance(item, Exception):
                    raise item
                yield item
            if self._hold_open is not None:
                await self._hold_open.wait()

        return _gen()


class _FakeApiClient:
    def __init__(self, log: list[str], snapshot_gate: asyncio.Event | None = None) -> None:
        self._log = log
        self._snapshot_gate = snapshot_gate
        self.snapshot_calls = 0

    async def fetch_statuses(self) -> FetchResult[dict[str, Any]]:
        self.snapshot_calls += 1
        self._log.append(f"rest:fetch_statuses:{self.snapshot_calls}")
        if self._snapshot_gate is not None:
            await self._snapshot_gate.wait()
        return FetchResult(
            not_modified=False,
            data={
                "statuses": [
                    {
                        "evseId": "FI*ABC*E1",
                        "status": "AVAILABLE",
                        "lastUpdatedAt": "2026-11-29T12:00:00Z",
                        "modifiedAt": "2026-11-29T12:00:01Z",
                    }
                ]
            },
        )


class _FakeRepository:
    def __init__(self, log: list[str], processed_event: asyncio.Event | None = None) -> None:
        self._log = log
        self._processed_event = processed_event
        self.snapshot_batches: list[list[EvseStatusEvent]] = []
        self.mqtt_events: list[EvseStatusEvent] = []

    async def apply_status_snapshot(self, events: list[EvseStatusEvent]) -> StatusSyncStats:
        self._log.append("db:apply_snapshot")
        self.snapshot_batches.append(list(events))
        return StatusSyncStats(total_incoming=len(events), history_inserted=len(events), current_upserted=len(events))

    async def apply_status_events(self, events: list[EvseStatusEvent]) -> StatusSyncStats:
        self._log.append(f"db:apply_mqtt:{[e.status for e in events]}")
        self.mqtt_events.extend(events)
        if self._processed_event is not None:
            self._processed_event.set()
        return StatusSyncStats(total_incoming=len(events), history_inserted=len(events), current_upserted=len(events))


class MqttListenerTests(unittest.IsolatedAsyncioTestCase):
    async def test_buffers_mqtt_before_rest_snapshot_and_flushes_after(self) -> None:
        log: list[str] = []
        snapshot_gate = asyncio.Event()
        hold_open = asyncio.Event()
        processed = asyncio.Event()
        shutdown = asyncio.Event()

        messages = [
            _FakeMessage(
                "status-v1/FI/ABC/LOC1/FI*ABC*E1",
                b'{"status":"CHARGING","time":"2026-11-29T12:00:05Z"}',
            ),
            # Malformed message should be counted and ignored cleanly.
            _FakeMessage("status-v1/FI/ABC/LOC1/FI*ABC*E1", b"not-json"),
            _FakeMessage(
                "status-v1/FI/ABC/LOC1/FI*ABC*E1",
                b'{"status":"AVAILABLE","time":"2026-11-29T12:00:10Z"}',
            ),
        ]

        settings = Settings.from_env({"AFIR_MQTT_RECONNECT_MIN_SECONDS": "0.1"})
        api = _FakeApiClient(log, snapshot_gate=snapshot_gate)
        repo = _FakeRepository(log, processed_event=processed)
        health = HealthState()

        listener = MqttStatusListener(
            settings,
            api,  # type: ignore[arg-type]
            repo,  # type: ignore[arg-type]
            health,
            client_factory=lambda _s: _FakeMqttClient(messages, log, hold_open=hold_open),
        )

        task = asyncio.create_task(listener.run(shutdown))

        # Let MQTT subscribe and buffer all messages while REST snapshot is paused.
        await asyncio.sleep(0.05)
        self.assertEqual(repo.mqtt_events, [])
        self.assertIn("mqtt:subscribe:status-v1/#", log)
        self.assertIn("rest:fetch_statuses:1", log)

        # Release REST snapshot and wait for buffered MQTT messages to be flushed.
        snapshot_gate.set()
        await asyncio.wait_for(processed.wait(), timeout=2.0)

        shutdown.set()
        hold_open.set()
        await asyncio.wait_for(task, timeout=2.0)

        # Verify strict order: subscribe -> REST fetch -> apply snapshot -> apply buffered MQTT.
        self.assertLess(log.index("mqtt:subscribe:status-v1/#"), log.index("rest:fetch_statuses:1"))
        self.assertLess(log.index("db:apply_snapshot"), log.index("db:apply_mqtt:['CHARGING', 'AVAILABLE']"))
        self.assertEqual([e.status for e in repo.mqtt_events], ["CHARGING", "AVAILABLE"])
        self.assertEqual(health.mqtt_parse_errors, 1)
        self.assertEqual(health.mqtt_messages_received, 2)
        self.assertTrue(health.status_synced)

    async def test_reconnect_re_runs_rest_snapshot(self) -> None:
        log: list[str] = []
        second_processed = asyncio.Event()
        hold_open = asyncio.Event()
        shutdown = asyncio.Event()
        session_num = 0

        def client_factory(_s: Settings) -> _FakeMqttClient:
            nonlocal session_num
            session_num += 1
            if session_num == 1:
                return _FakeMqttClient([ConnectionError("broker dropped")], log)
            return _FakeMqttClient(
                [
                    _FakeMessage(
                        "status-v1/FI/ABC/LOC1/FI*ABC*E1",
                        b'{"status":"CHARGING","time":"2026-11-29T12:05:00Z"}',
                    )
                ],
                log,
                hold_open=hold_open,
            )

        settings = Settings.from_env(
            {"AFIR_MQTT_RECONNECT_MIN_SECONDS": "0.1", "AFIR_MQTT_RECONNECT_MAX_SECONDS": "0.2"}
        )
        api = _FakeApiClient(log)
        repo = _FakeRepository(log, processed_event=second_processed)
        health = HealthState()

        listener = MqttStatusListener(
            settings,
            api,  # type: ignore[arg-type]
            repo,  # type: ignore[arg-type]
            health,
            client_factory=client_factory,
        )

        task = asyncio.create_task(listener.run(shutdown))
        await asyncio.wait_for(second_processed.wait(), timeout=3.0)
        shutdown.set()
        hold_open.set()
        await asyncio.wait_for(task, timeout=2.0)

        self.assertGreaterEqual(api.snapshot_calls, 2)
        self.assertEqual([e.status for e in repo.mqtt_events], ["CHARGING"])


if __name__ == "__main__":
    unittest.main()
