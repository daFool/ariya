"""Environment-based configuration for the Ariya web application."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import quote_plus

from ariya.config import _parse_float, _parse_int, build_database_dsn


def build_web_database_dsn(env: Mapping[str, str]) -> str:
    """Build PostgreSQL DSN for the web app, preferring WEB_DATABASE_URL / WEB_PG* overrides."""
    web_url = env.get("WEB_DATABASE_URL", "").strip()
    if web_url:
        return web_url

    has_web_pg = any(
        env.get(key, "").strip()
        for key in ("WEB_PGHOST", "WEB_PGPORT", "WEB_PGDATABASE", "WEB_PGUSER", "WEB_PGPASSWORD")
    )
    if has_web_pg:
        host = (env.get("WEB_PGHOST") or env.get("PGHOST") or "localhost").strip() or "localhost"
        port = (env.get("WEB_PGPORT") or env.get("PGPORT") or "5432").strip() or "5432"
        database = (env.get("WEB_PGDATABASE") or env.get("PGDATABASE") or "ariya").strip() or "ariya"
        user = (env.get("WEB_PGUSER") or env.get("PGUSER") or "ariya_web_ro").strip() or "ariya_web_ro"
        password = env.get("WEB_PGPASSWORD")
        if password is None:
            password = env.get("PGPASSWORD", "")
        sslmode = (env.get("WEB_PGSSLMODE") or env.get("PGSSLMODE") or "").strip()

        auth = quote_plus(user)
        if password:
            auth = f"{auth}:{quote_plus(password)}"

        dsn = f"postgresql://{auth}@{host}:{port}/{quote_plus(database)}"
        if sslmode:
            dsn = f"{dsn}?sslmode={quote_plus(sslmode)}"
        return dsn

    return build_database_dsn(env)


@dataclass(frozen=True, slots=True)
class WebSettings:
    """Runtime settings for the Flask web application."""

    database_dsn: str
    basic_auth_username: str
    basic_auth_password: str

    host: str
    port: int
    timezone: str

    default_kwh: float
    default_duration_minutes: int
    default_radius_km: float
    default_min_power_kw: float
    default_connector_standard: str
    max_results: int

    db_pool_min_size: int
    db_pool_max_size: int
    db_connect_timeout_seconds: int

    log_level: str
    log_format: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> WebSettings:
        source = os.environ if env is None else env

        username = source.get("WEB_AUTH_USERNAME", "").strip()
        password = source.get("WEB_AUTH_PASSWORD", "")
        if not username or not password:
            raise ValueError(
                "WEB_AUTH_USERNAME and WEB_AUTH_PASSWORD must be set for HTTP Basic Auth"
            )

        pool_min = _parse_int(source.get("WEB_DB_POOL_MIN_SIZE"), 1, minimum=1)
        pool_max = _parse_int(source.get("WEB_DB_POOL_MAX_SIZE"), 5, minimum=pool_min)

        log_format = (source.get("LOG_FORMAT", "text").strip() or "text").lower()
        if log_format not in {"text", "json"}:
            raise ValueError(f"LOG_FORMAT must be 'text' or 'json', got {log_format!r}")

        return cls(
            database_dsn=build_web_database_dsn(source),
            basic_auth_username=username,
            basic_auth_password=password,
            host=source.get("WEB_HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=_parse_int(source.get("WEB_PORT"), 5000, minimum=1),
            timezone=source.get("WEB_TIMEZONE", "Europe/Helsinki").strip() or "Europe/Helsinki",
            default_kwh=_parse_float(source.get("WEB_DEFAULT_KWH"), 63.0, minimum=1.0),
            default_duration_minutes=_parse_int(
                source.get("WEB_DEFAULT_DURATION_MINUTES"), 60, minimum=1
            ),
            default_radius_km=_parse_float(source.get("WEB_DEFAULT_RADIUS_KM"), 20.0, minimum=0.5),
            default_min_power_kw=_parse_float(
                source.get("WEB_DEFAULT_MIN_POWER_KW"), 100.0, minimum=0.0
            ),
            default_connector_standard=(
                source.get("WEB_DEFAULT_CONNECTOR_STANDARD", "IEC_62196_T2_COMBO").strip()
                or "IEC_62196_T2_COMBO"
            ),
            max_results=_parse_int(source.get("WEB_MAX_RESULTS"), 50, minimum=1),
            db_pool_min_size=pool_min,
            db_pool_max_size=pool_max,
            db_connect_timeout_seconds=_parse_int(
                source.get("DB_CONNECT_TIMEOUT_SECONDS"), 10, minimum=1
            ),
            log_level=(source.get("LOG_LEVEL", "INFO").strip() or "INFO").upper(),
            log_format=log_format,
        )
