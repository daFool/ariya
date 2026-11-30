"""Tests for HealthServer HTTP probes and periodic job scheduler."""

from __future__ import annotations

import asyncio
import json
import time
import unittest
import urllib.error
import urllib.request

from ariya.health import HealthServer, HealthState
from ariya.scheduler import run_periodic_job


def _http_get(port: int, path: str) -> tuple[int, dict[str, object]]:
    url = f"http://127.0.0.1:{port}{path}"
    try:
        with urllib.request.urlopen(url, timeout=2.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        with err:
            return err.code, json.loads(err.read().decode("utf-8"))


class HealthAndSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_and_readiness_endpoints(self) -> None:
        state = HealthState()
        db_ok = True

        async def db_check() -> bool:
            return db_ok

        server = HealthServer(
            "127.0.0.1",
            0,
            state,
            db_check,
            mqtt_grace_seconds=60.0,
        )
        await server.start()
        try:
            port = server.bound_port

            # Initially within startup grace period: /healthz -> 200, /readyz -> 503.
            code, body = await asyncio.to_thread(_http_get, port, "/healthz")
            self.assertEqual(code, 200)
            self.assertEqual(body["status"], "ok")

            code, body = await asyncio.to_thread(_http_get, port, "/readyz")
            self.assertEqual(code, 503)
            self.assertEqual(body["status"], "not_ready")

            # After migrations + MQTT + initial status sync: /readyz -> 200.
            state.mark_migrations_done()
            state.mark_mqtt_connected()
            state.mark_status_synced()
            code, body = await asyncio.to_thread(_http_get, port, "/readyz")
            self.assertEqual(code, 200)
            self.assertEqual(body["status"], "ready")

            # If DB fails: both /healthz and /readyz -> 503.
            db_ok = False
            code, _ = await asyncio.to_thread(_http_get, port, "/healthz")
            self.assertEqual(code, 503)
            db_ok = True

            # If MQTT disconnected beyond grace period: /healthz -> 503.
            state.mark_mqtt_disconnected("timeout")
            state.mqtt_disconnected_since = time.monotonic() - 120.0
            code, _ = await asyncio.to_thread(_http_get, port, "/healthz")
            self.assertEqual(code, 503)

            # Unknown path -> 404.
            code, _ = await asyncio.to_thread(_http_get, port, "/does-not-exist")
            self.assertEqual(code, 404)
        finally:
            await server.close()

    async def test_periodic_job_retries_on_failure_and_stops_on_shutdown(self) -> None:
        shutdown = asyncio.Event()
        calls = 0

        async def flaky_job() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient")
            shutdown.set()

        await asyncio.wait_for(
            run_periodic_job(
                name="test-job",
                interval_seconds=60,
                job=flaky_job,
                shutdown_event=shutdown,
                run_immediately=True,
                initial_retry_seconds=0.02,
                max_retry_seconds=0.05,
            ),
            timeout=2.0,
        )
        self.assertEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()
