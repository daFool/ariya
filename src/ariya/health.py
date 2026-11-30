"""Health state tracking and lightweight asyncio HTTP healthcheck server."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class HealthState:
    """Thread-safe (single event loop) mutable runtime status for health probes."""

    started_at_monotonic: float = field(default_factory=time.monotonic)
    migrations_done: bool = False
    mqtt_connected: bool = False
    mqtt_disconnected_since: float | None = None
    mqtt_last_error: str | None = None
    status_synced: bool = False
    last_status_sync_at: datetime | None = None
    last_operators_sync_at: datetime | None = None
    last_locations_sync_at: datetime | None = None
    last_tariffs_sync_at: datetime | None = None
    mqtt_messages_received: int = 0
    mqtt_history_inserted: int = 0
    mqtt_parse_errors: int = 0

    def mark_migrations_done(self) -> None:
        self.migrations_done = True

    def mark_mqtt_connected(self) -> None:
        self.mqtt_connected = True
        self.mqtt_disconnected_since = None
        self.mqtt_last_error = None

    def mark_mqtt_disconnected(self, reason: str | None = None) -> None:
        if self.mqtt_connected or self.mqtt_disconnected_since is None:
            self.mqtt_disconnected_since = time.monotonic()
        self.mqtt_connected = False
        self.mqtt_last_error = reason

    def mark_status_synced(self) -> None:
        self.status_synced = True
        self.last_status_sync_at = datetime.now(UTC)

    def mark_operators_synced(self) -> None:
        self.last_operators_sync_at = datetime.now(UTC)

    def mark_locations_synced(self) -> None:
        self.last_locations_sync_at = datetime.now(UTC)

    def mark_tariffs_synced(self) -> None:
        self.last_tariffs_sync_at = datetime.now(UTC)

    def record_mqtt_messages(self, *, received: int, history_inserted: int) -> None:
        self.mqtt_messages_received += received
        self.mqtt_history_inserted += history_inserted

    def record_mqtt_parse_error(self) -> None:
        self.mqtt_parse_errors += 1

    def is_mqtt_healthy(self, grace_seconds: float, *, now: float | None = None) -> bool:
        if self.mqtt_connected:
            return True
        current = time.monotonic() if now is None else now
        reference = (
            self.mqtt_disconnected_since
            if self.mqtt_disconnected_since is not None
            else self.started_at_monotonic
        )
        return (current - reference) <= grace_seconds

    def snapshot(self, *, db_ok: bool, grace_seconds: float) -> dict[str, Any]:
        return {
            "database_ok": db_ok,
            "migrations_done": self.migrations_done,
            "mqtt_connected": self.mqtt_connected,
            "mqtt_healthy": self.is_mqtt_healthy(grace_seconds),
            "mqtt_last_error": self.mqtt_last_error,
            "status_synced": self.status_synced,
            "last_status_sync_at": (
                self.last_status_sync_at.isoformat() if self.last_status_sync_at else None
            ),
            "last_operators_sync_at": (
                self.last_operators_sync_at.isoformat() if self.last_operators_sync_at else None
            ),
            "last_locations_sync_at": (
                self.last_locations_sync_at.isoformat() if self.last_locations_sync_at else None
            ),
            "last_tariffs_sync_at": (
                self.last_tariffs_sync_at.isoformat() if self.last_tariffs_sync_at else None
            ),
            "mqtt_messages_received": self.mqtt_messages_received,
            "mqtt_history_inserted": self.mqtt_history_inserted,
            "mqtt_parse_errors": self.mqtt_parse_errors,
        }


class HealthServer:
    """Minimal asyncio HTTP server exposing /healthz and /readyz JSON endpoints."""

    def __init__(
        self,
        host: str,
        port: int,
        state: HealthState,
        db_check: Callable[[], Awaitable[bool]],
        *,
        mqtt_grace_seconds: float = 120.0,
    ) -> None:
        self._host = host
        self._port = port
        self._state = state
        self._db_check = db_check
        self._mqtt_grace_seconds = mqtt_grace_seconds
        self._server: asyncio.AbstractServer | None = None

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            return self._port
        return int(self._server.sockets[0].getsockname()[1])

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, self._host, self._port)
        logger.info("Healthcheck HTTP server listening on %s:%d", self._host, self.bound_port)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            logger.info("Healthcheck HTTP server stopped")

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not raw_line:
                return

            # Drain remaining request headers cleanly.
            while True:
                header_line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                if not header_line or header_line in (b"\r\n", b"\n"):
                    break

            parts = raw_line.decode("latin-1", errors="replace").strip().split()
            method = parts[0].upper() if len(parts) >= 1 else ""
            path = parts[1].split("?", 1)[0] if len(parts) >= 2 else "/"

            if method not in {"GET", "HEAD"}:
                await self._send_json(writer, 405, "Method Not Allowed", {"error": "method not allowed"}, head_only=False)
                return

            head_only = method == "HEAD"

            if path in {"/healthz", "/health"}:
                db_ok = await self._db_check()
                payload = self._state.snapshot(db_ok=db_ok, grace_seconds=self._mqtt_grace_seconds)
                healthy = db_ok and payload["mqtt_healthy"]
                payload["status"] = "ok" if healthy else "unhealthy"
                await self._send_json(
                    writer,
                    200 if healthy else 503,
                    "OK" if healthy else "Service Unavailable",
                    payload,
                    head_only=head_only,
                )
            elif path == "/readyz":
                db_ok = await self._db_check()
                payload = self._state.snapshot(db_ok=db_ok, grace_seconds=self._mqtt_grace_seconds)
                ready = (
                    db_ok
                    and self._state.migrations_done
                    and self._state.mqtt_connected
                    and self._state.status_synced
                )
                payload["status"] = "ready" if ready else "not_ready"
                await self._send_json(
                    writer,
                    200 if ready else 503,
                    "OK" if ready else "Service Unavailable",
                    payload,
                    head_only=head_only,
                )
            else:
                await self._send_json(
                    writer,
                    404,
                    "Not Found",
                    {"error": "not found"},
                    head_only=head_only,
                )
        except Exception:
            logger.debug("Error handling healthcheck HTTP connection", exc_info=True)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _send_json(
        writer: asyncio.StreamWriter,
        status_code: int,
        reason: str,
        payload: dict[str, Any],
        *,
        head_only: bool,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            f"Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(headers)
        if not head_only:
            writer.write(body)
        await writer.drain()
