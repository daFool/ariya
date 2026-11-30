"""Environment-based application configuration."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

DEFAULT_DIGITRAFFIC_USER = "ariya-afir-collector/0.1"


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _parse_int(value: str | None, default: int, *, minimum: int | None = None) -> int:
    if value is None or value.strip() == "":
        parsed = default
    else:
        parsed = int(value.strip())
    if minimum is not None and parsed < minimum:
        raise ValueError(f"Value {parsed} must be >= {minimum}")
    return parsed


def _parse_float(value: str | None, default: float, *, minimum: float | None = None) -> float:
    if value is None or value.strip() == "":
        parsed = default
    else:
        parsed = float(value.strip())
    if minimum is not None and parsed < minimum:
        raise ValueError(f"Value {parsed} must be >= {minimum}")
    return parsed


def _default_migrations_dir() -> Path:
    """Locate the SQL migrations directory relative to the installed package or project root."""
    candidates = [
        Path.cwd() / "migrations",
        Path(__file__).resolve().parents[2] / "migrations",
        Path("/app/migrations"),
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[1]


def build_database_dsn(env: Mapping[str, str]) -> str:
    """Build a PostgreSQL connection URI from DATABASE_URL or standard PG* variables."""
    database_url = env.get("DATABASE_URL", "").strip()
    if database_url:
        return database_url

    host = env.get("PGHOST", "localhost").strip() or "localhost"
    port = env.get("PGPORT", "5432").strip() or "5432"
    database = env.get("PGDATABASE", "ariya").strip() or "ariya"
    user = env.get("PGUSER", "ariya").strip() or "ariya"
    password = env.get("PGPASSWORD", "")
    sslmode = env.get("PGSSLMODE", "").strip()

    auth = quote_plus(user)
    if password:
        auth = f"{auth}:{quote_plus(password)}"

    dsn = f"postgresql://{auth}@{host}:{port}/{quote_plus(database)}"
    if sslmode:
        dsn = f"{dsn}?sslmode={quote_plus(sslmode)}"
    return dsn


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings loaded from environment variables."""

    database_dsn: str
    digitraffic_user: str
    digitraffic_user_is_default: bool

    # REST API
    api_base_url: str
    http_timeout_seconds: float
    http_max_retries: int
    use_etag: bool

    # MQTT WebSocket
    mqtt_host: str
    mqtt_port: int
    mqtt_ws_path: str
    mqtt_topic: str
    mqtt_use_tls: bool
    mqtt_keepalive: int
    mqtt_reconnect_min_seconds: float
    mqtt_reconnect_max_seconds: float
    mqtt_max_buffer_size: int
    mqtt_flush_batch_size: int

    # Sync schedules
    operators_sync_interval_seconds: int
    locations_sync_interval_seconds: int
    tariffs_sync_interval_seconds: int
    partition_maintenance_interval_seconds: int
    partition_lookahead_months: int

    # Database pool
    db_pool_min_size: int
    db_pool_max_size: int
    db_connect_timeout_seconds: int

    # Health & observability
    health_host: str
    health_port: int
    health_mqtt_grace_seconds: float
    log_level: str
    log_format: str
    migrations_dir: Path

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        source = os.environ if env is None else env

        raw_user = source.get("DIGITRAFFIC_USER", "").strip()
        digitraffic_user = raw_user or DEFAULT_DIGITRAFFIC_USER
        digitraffic_user_is_default = not bool(raw_user)

        pool_min = _parse_int(source.get("DB_POOL_MIN_SIZE"), 2, minimum=1)
        pool_max = _parse_int(source.get("DB_POOL_MAX_SIZE"), 10, minimum=pool_min)

        reconnect_min = _parse_float(
            source.get("AFIR_MQTT_RECONNECT_MIN_SECONDS"), 2.0, minimum=0.1
        )
        reconnect_max = _parse_float(
            source.get("AFIR_MQTT_RECONNECT_MAX_SECONDS"), 60.0, minimum=reconnect_min
        )

        raw_migrations = source.get("MIGRATIONS_DIR", "").strip()
        migrations_dir = Path(raw_migrations) if raw_migrations else _default_migrations_dir()

        log_format = (source.get("LOG_FORMAT", "text").strip() or "text").lower()
        if log_format not in {"text", "json"}:
            raise ValueError(f"LOG_FORMAT must be 'text' or 'json', got {log_format!r}")

        return cls(
            database_dsn=build_database_dsn(source),
            digitraffic_user=digitraffic_user,
            digitraffic_user_is_default=digitraffic_user_is_default,
            api_base_url=(
                source.get(
                    "AFIR_API_BASE_URL",
                    "https://afir.digitraffic.fi/api/charging-network/v1",
                ).strip()
                or "https://afir.digitraffic.fi/api/charging-network/v1"
            ).rstrip("/"),
            http_timeout_seconds=_parse_float(
                source.get("AFIR_HTTP_TIMEOUT_SECONDS"), 60.0, minimum=1.0
            ),
            http_max_retries=_parse_int(source.get("AFIR_HTTP_MAX_RETRIES"), 4, minimum=0),
            use_etag=_parse_bool(source.get("AFIR_USE_ETAG"), True),
            mqtt_host=(
                source.get("AFIR_MQTT_HOST", "afir.digitraffic.fi").strip()
                or "afir.digitraffic.fi"
            ),
            mqtt_port=_parse_int(source.get("AFIR_MQTT_PORT"), 443, minimum=1),
            mqtt_ws_path=source.get("AFIR_MQTT_WS_PATH", "/mqtt").strip() or "/mqtt",
            mqtt_topic=source.get("AFIR_MQTT_TOPIC", "status-v1/#").strip() or "status-v1/#",
            mqtt_use_tls=_parse_bool(source.get("AFIR_MQTT_USE_TLS"), True),
            mqtt_keepalive=_parse_int(source.get("AFIR_MQTT_KEEPALIVE"), 60, minimum=5),
            mqtt_reconnect_min_seconds=reconnect_min,
            mqtt_reconnect_max_seconds=reconnect_max,
            mqtt_max_buffer_size=_parse_int(
                source.get("AFIR_MQTT_MAX_BUFFER_SIZE"), 250_000, minimum=100
            ),
            mqtt_flush_batch_size=_parse_int(
                source.get("AFIR_MQTT_FLUSH_BATCH_SIZE"), 1000, minimum=1
            ),
            operators_sync_interval_seconds=_parse_int(
                source.get("OPERATORS_SYNC_INTERVAL_SECONDS"), 86_400, minimum=10
            ),
            locations_sync_interval_seconds=_parse_int(
                source.get("LOCATIONS_SYNC_INTERVAL_SECONDS"), 86_400, minimum=10
            ),
            tariffs_sync_interval_seconds=_parse_int(
                source.get("TARIFFS_SYNC_INTERVAL_SECONDS"), 3_600, minimum=10
            ),
            partition_maintenance_interval_seconds=_parse_int(
                source.get("PARTITION_MAINTENANCE_INTERVAL_SECONDS"), 86_400, minimum=60
            ),
            partition_lookahead_months=_parse_int(
                source.get("PARTITION_LOOKAHEAD_MONTHS"), 3, minimum=2
            ),
            db_pool_min_size=pool_min,
            db_pool_max_size=pool_max,
            db_connect_timeout_seconds=_parse_int(
                source.get("DB_CONNECT_TIMEOUT_SECONDS"), 10, minimum=1
            ),
            health_host=source.get("HEALTH_HOST", "0.0.0.0").strip() or "0.0.0.0",
            health_port=_parse_int(source.get("HEALTH_PORT"), 8080, minimum=0),
            health_mqtt_grace_seconds=_parse_float(
                source.get("HEALTH_MQTT_GRACE_SECONDS"), 120.0, minimum=5.0
            ),
            log_level=(source.get("LOG_LEVEL", "INFO").strip() or "INFO").upper(),
            log_format=log_format,
            migrations_dir=migrations_dir,
        )
