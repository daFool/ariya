"""Unit tests for web config, Basic Auth, query validation, repository, and Flask app."""

from __future__ import annotations

import base64
import importlib.util
import unittest
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from ariya.web.auth import verify_basic_auth_header
from ariya.web.config import WebSettings
from ariya.web.repository import find_available_chargers, ping_database
from ariya.web.validation import QueryValidationError, parse_chargers_query

HAS_FLASK = importlib.util.find_spec("flask") is not None
HELSINKI = ZoneInfo("Europe/Helsinki")


def _basic_header(user: str, password: str) -> str:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


class _FakeCursor:
    def __init__(self, responses: list[list[tuple[Any, ...]]]) -> None:
        self._responses = list(responses)
        self.executed: list[tuple[str, Any]] = []
        self._current: list[tuple[Any, ...]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        self._current = self._responses.pop(0) if self._responses else []

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._current)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._current[0] if self._current else None


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def cursor(self) -> _FakeCursor:
        return self._cursor


class _FakePool:
    def __init__(self, responses: list[list[tuple[Any, ...]]]) -> None:
        self.cursor = _FakeCursor(responses)

    def connection(self) -> _FakeConnection:
        return _FakeConnection(self.cursor)


class WebConfigAndAuthTests(unittest.TestCase):
    def test_web_settings_requires_basic_auth_credentials(self) -> None:
        with self.assertRaises(ValueError):
            WebSettings.from_env({"DATABASE_URL": "postgresql://u:p@localhost/db"})

    def test_web_settings_prefers_web_database_url(self) -> None:
        cfg = WebSettings.from_env(
            {
                "DATABASE_URL": "postgresql://rw:pw@localhost/afir",
                "WEB_DATABASE_URL": "postgresql://ro:pw@localhost/afir",
                "WEB_AUTH_USERNAME": "alice",
                "WEB_AUTH_PASSWORD": "secret",
                "WEB_PORT": "5050",
            }
        )
        self.assertEqual(cfg.database_dsn, "postgresql://ro:pw@localhost/afir")
        self.assertEqual(cfg.port, 5050)
        self.assertEqual(cfg.default_kwh, 63.0)
        self.assertEqual(cfg.default_duration_minutes, 60)

    def test_verify_basic_auth_header(self) -> None:
        self.assertTrue(verify_basic_auth_header(_basic_header("alice", "s3cr:et"), "alice", "s3cr:et"))
        self.assertFalse(verify_basic_auth_header(_basic_header("alice", "wrong"), "alice", "s3cr:et"))
        self.assertFalse(verify_basic_auth_header(_basic_header("bob", "s3cr:et"), "alice", "s3cr:et"))
        self.assertFalse(verify_basic_auth_header(None, "alice", "s3cr:et"))
        self.assertFalse(verify_basic_auth_header("Bearer abc", "alice", "s3cr:et"))
        self.assertFalse(verify_basic_auth_header("Basic not-valid-base64!!!", "alice", "s3cr:et"))

    def test_parse_chargers_query_validation(self) -> None:
        cfg = WebSettings.from_env(
            {
                "DATABASE_URL": "postgresql://ro:pw@localhost/afir",
                "WEB_AUTH_USERNAME": "alice",
                "WEB_AUTH_PASSWORD": "secret",
            }
        )
        query = parse_chargers_query(
            {"lat": "60,1699", "lon": "24.9384", "kwh": "50", "duration_min": "45"},
            cfg,
        )
        self.assertAlmostEqual(query.lat, 60.1699)
        self.assertAlmostEqual(query.lon, 24.9384)
        self.assertEqual(query.kwh, 50.0)
        self.assertEqual(query.duration_min, 45)
        self.assertEqual(query.radius_km, 20.0)
        self.assertEqual(query.min_kw, 100.0)

        with self.assertRaises(QueryValidationError):
            parse_chargers_query({"lon": "24.9"}, cfg)
        with self.assertRaises(QueryValidationError):
            parse_chargers_query({"lat": "95", "lon": "24.9"}, cfg)
        with self.assertRaises(QueryValidationError):
            parse_chargers_query({"lat": "60.1", "lon": "24.9", "kwh": "0"}, cfg)


class WebRepositoryTests(unittest.TestCase):
    def test_find_available_chargers_groups_and_ranks_by_price_then_distance(self) -> None:
        status_ts = datetime(2026, 12, 10, 11, 55, tzinfo=UTC)
        evse_rows = [
            # Station A: closer (1200 m), more expensive (0.35 EUR/kWh ex VAT), 2 available EVSEs
            (
                "FI",
                "ABC",
                "LOC-A",
                "ABC Kehä I",
                "Kehätie 1",
                "Helsinki",
                "00100",
                60.20,
                24.95,
                1200.0,
                "ABC-lataus",
                "FI*ABC*E1",
                150.0,
                ["T-EXPENSIVE"],
                status_ts,
            ),
            (
                "FI",
                "ABC",
                "LOC-A",
                "ABC Kehä I",
                "Kehätie 1",
                "Helsinki",
                "00100",
                60.20,
                24.95,
                1200.0,
                "ABC-lataus",
                "FI*ABC*E2",
                200.0,
                ["T-EXPENSIVE"],
                status_ts,
            ),
            # Station B: farther (4500 m), cheapest (0.239 EUR/kWh ex VAT)
            (
                "FI",
                "KLT",
                "LOC-B",
                "K-Lataus Pasila",
                "Pasilankatu 2",
                "Helsinki",
                "00240",
                60.19,
                24.93,
                4500.0,
                "K-Lataus",
                "FI*KLT*E1",
                150.0,
                ["T-CHEAP"],
                status_ts,
            ),
            # Station C: same cheapest price as B, but closer (2500 m) -> MUST beat B!
            (
                "FI",
                "KLT",
                "LOC-C",
                "K-Lataus Vallila",
                "Mäkelänkatu 10",
                "Helsinki",
                "00510",
                60.195,
                24.955,
                2500.0,
                "K-Lataus",
                "FI*KLT*E9",
                150.0,
                ["T-CHEAP"],
                status_ts,
            ),
        ]
        tariff_rows = [
            (
                "FI",
                "ABC",
                "T-EXPENSIVE",
                "EUR",
                "REGULAR",
                "NO",
                None,
                None,
                [{"priceComponents": [{"type": "ENERGY", "price": 0.35, "vat": 25.5}]}],
            ),
            (
                "FI",
                "KLT",
                "T-CHEAP",
                "EUR",
                "REGULAR",
                "NO",
                None,
                None,
                [{"priceComponents": [{"type": "ENERGY", "price": 0.239, "vat": 25.5}]}],
            ),
        ]

        pool = _FakePool([evse_rows, tariff_rows])
        quotes = find_available_chargers(
            pool,
            lat=60.17,
            lon=24.94,
            radius_km=20.0,
            min_power_kw=100.0,
            connector_standard="IEC_62196_T2_COMBO",
            kwh=63.0,
            duration_minutes=60,
            reference_time=datetime(2026, 12, 10, 12, 0, tzinfo=HELSINKI),
        )

        self.assertEqual([q.location_id for q in quotes], ["LOC-C", "LOC-B", "LOC-A"])
        self.assertEqual(quotes[0].available_evses, 1)
        self.assertAlmostEqual(quotes[0].estimate.total_incl_vat, 18.90, places=2)

        # Station A grouped both EVSEs and kept max power 200 kW.
        self.assertEqual(quotes[2].available_evses, 2)
        self.assertEqual(quotes[2].max_power_kw, 200.0)

    def test_ping_database(self) -> None:
        ok_pool = _FakePool([[(1,)]])
        self.assertTrue(ping_database(ok_pool))

        empty_pool = _FakePool([[]])
        self.assertFalse(ping_database(empty_pool))


@unittest.skipUnless(HAS_FLASK, "Flask is not installed in this environment")
class FlaskEndpointsTests(unittest.TestCase):
    def test_auth_health_and_api_routes(self) -> None:
        from ariya.web.app import create_app

        cfg = WebSettings.from_env(
            {
                "DATABASE_URL": "postgresql://ro:pw@localhost/afir",
                "WEB_AUTH_USERNAME": "alice",
                "WEB_AUTH_PASSWORD": "secret",
            }
        )
        pool = _FakePool([[(1,)], []])
        app = create_app(settings=cfg, db_pool=pool)
        client = app.test_client()

        # /health is accessible without Basic Auth.
        health_resp = client.get("/health")
        self.assertEqual(health_resp.status_code, 200)

        # / and /api/chargers require Basic Auth.
        self.assertEqual(client.get("/").status_code, 401)
        self.assertEqual(client.get("/api/chargers?lat=60.17&lon=24.94").status_code, 401)

        headers = {"Authorization": _basic_header("alice", "secret")}
        index_resp = client.get("/", headers=headers)
        self.assertEqual(index_resp.status_code, 200)
        self.assertEqual(
            index_resp.headers.get("Referrer-Policy"),
            "strict-origin-when-cross-origin",
        )
        self.assertIn(b"Ariya Lataushaku", index_resp.data)

        bad_resp = client.get("/api/chargers", headers=headers)
        self.assertEqual(bad_resp.status_code, 400)

        api_resp = client.get("/api/chargers?lat=60.17&lon=24.94", headers=headers)
        self.assertEqual(api_resp.status_code, 200)
        body = api_resp.get_json()
        self.assertEqual(body["count"], 0)
        self.assertIsNone(body["best"])


if __name__ == "__main__":
    unittest.main()
