"""Tests for configuration loading and PostgreSQL DSN construction."""

from __future__ import annotations

import unittest

from ariya.config import DEFAULT_DIGITRAFFIC_USER, Settings, build_database_dsn


class ConfigTests(unittest.TestCase):
    def test_database_url_takes_precedence(self) -> None:
        dsn = build_database_dsn(
            {
                "DATABASE_URL": "postgresql://u:p@db.internal:5432/afir",
                "PGHOST": "ignored",
            }
        )
        self.assertEqual(dsn, "postgresql://u:p@db.internal:5432/afir")

    def test_pg_env_vars_build_encoded_dsn(self) -> None:
        dsn = build_database_dsn(
            {
                "PGHOST": "pg.local",
                "PGPORT": "5433",
                "PGDATABASE": "afir_db",
                "PGUSER": "app@host",
                "PGPASSWORD": "p@ss/word?",
                "PGSSLMODE": "require",
            }
        )
        self.assertEqual(
            dsn,
            "postgresql://app%40host:p%40ss%2Fword%3F@pg.local:5433/afir_db?sslmode=require",
        )

    def test_defaults_and_overrides(self) -> None:
        defaults = Settings.from_env({})
        self.assertEqual(defaults.digitraffic_user, DEFAULT_DIGITRAFFIC_USER)
        self.assertTrue(defaults.digitraffic_user_is_default)
        self.assertEqual(defaults.operators_sync_interval_seconds, 86_400)
        self.assertEqual(defaults.locations_sync_interval_seconds, 86_400)
        self.assertEqual(defaults.tariffs_sync_interval_seconds, 3_600)
        self.assertEqual(defaults.mqtt_host, "afir.digitraffic.fi")
        self.assertEqual(defaults.mqtt_port, 443)
        self.assertEqual(defaults.mqtt_ws_path, "/mqtt")
        self.assertEqual(defaults.mqtt_topic, "status-v1/#")

        custom = Settings.from_env(
            {
                "DIGITRAFFIC_USER": "MyOrg/Ariya",
                "TARIFFS_SYNC_INTERVAL_SECONDS": "1800",
                "AFIR_USE_ETAG": "false",
                "LOG_FORMAT": "json",
            }
        )
        self.assertEqual(custom.digitraffic_user, "MyOrg/Ariya")
        self.assertFalse(custom.digitraffic_user_is_default)
        self.assertEqual(custom.tariffs_sync_interval_seconds, 1800)
        self.assertFalse(custom.use_etag)
        self.assertEqual(custom.log_format, "json")

    def test_invalid_settings_raise(self) -> None:
        with self.assertRaises(ValueError):
            Settings.from_env({"DB_POOL_MIN_SIZE": "10", "DB_POOL_MAX_SIZE": "2"})
        with self.assertRaises(ValueError):
            Settings.from_env({"LOG_FORMAT": "xml"})
        with self.assertRaises(ValueError):
            Settings.from_env({"PARTITION_LOOKAHEAD_MONTHS": "1"})
        with self.assertRaises(ValueError):
            Settings.from_env({"AFIR_MQTT_USE_TLS": "maybe"})


if __name__ == "__main__":
    unittest.main()
