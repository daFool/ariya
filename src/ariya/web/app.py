"""Flask application factory for the Ariya fast-charger finder web app."""

from __future__ import annotations

import atexit
import logging
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from flask import Flask, Response, jsonify, render_template, request

from ariya.logging_config import configure_logging
from ariya.web.auth import verify_basic_auth_header
from ariya.web.config import WebSettings
from ariya.web.repository import create_web_db_pool, find_available_chargers, ping_database
from ariya.web.validation import QueryValidationError, parse_chargers_query

logger = logging.getLogger(__name__)


def _unauthorized_response() -> Response:
    return Response(
        "Kirjautuminen vaaditaan.\n",
        status=401,
        headers={
            "WWW-Authenticate": 'Basic realm="Ariya Latausasemahaku", charset="UTF-8"',
            "Cache-Control": "no-store",
        },
        mimetype="text/plain",
    )


def create_app(
    settings: WebSettings | None = None,
    *,
    db_pool: Any | None = None,
) -> Flask:
    """Create and configure the Flask web application."""
    cfg = settings or WebSettings.from_env()
    configure_logging(cfg.log_level, cfg.log_format)

    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.json.sort_keys = False

    owns_pool = db_pool is None
    pool = create_web_db_pool(cfg) if db_pool is None else db_pool

    if owns_pool:
        atexit.register(pool.close)

    @app.before_request
    def enforce_basic_auth() -> Response | None:
        if request.path == "/health":
            return None
        auth_header = request.headers.get("Authorization")
        if not verify_basic_auth_header(
            auth_header,
            cfg.basic_auth_username,
            cfg.basic_auth_password,
        ):
            return _unauthorized_response()
        return None

    @app.after_request
    def add_security_headers(response: Response) -> Response:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        # OpenStreetMap's Tile Usage Policy requires a Referer header on tile requests.
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response

    @app.get("/health")
    def health() -> tuple[Response, int]:
        if ping_database(pool):
            return jsonify({"status": "ok", "database": "ok"}), 200
        return jsonify({"status": "error", "database": "unreachable"}), 503

    @app.get("/")
    def index() -> str:
        return render_template(
            "index.html",
            defaults={
                "kwh": cfg.default_kwh,
                "duration_min": cfg.default_duration_minutes,
                "radius_km": cfg.default_radius_km,
                "min_kw": cfg.default_min_power_kw,
            },
        )

    @app.get("/api/chargers")
    def api_chargers() -> tuple[Response, int]:
        try:
            query = parse_chargers_query(request.args, cfg)
        except QueryValidationError as exc:
            return jsonify({"error": str(exc)}), 400

        now_utc = datetime.now(UTC)
        try:
            quotes = find_available_chargers(
                pool,
                lat=query.lat,
                lon=query.lon,
                radius_km=query.radius_km,
                min_power_kw=query.min_kw,
                connector_standard=query.connector_standard,
                kwh=query.kwh,
                duration_minutes=query.duration_min,
                reference_time=now_utc,
                timezone_name=cfg.timezone,
                max_results=cfg.max_results,
            )
        except Exception:
            logger.exception("Failed to query available chargers")
            return jsonify({"error": "Tietokantahaku epäonnistui."}), 500

        local_now = now_utc.astimezone(ZoneInfo(cfg.timezone))
        stations_payload = [q.to_dict() for q in quotes]
        return (
            jsonify(
                {
                    "query": query.to_dict(),
                    "generated_at": local_now.isoformat(),
                    "timezone": cfg.timezone,
                    "count": len(stations_payload),
                    "best": stations_payload[0] if stations_payload else None,
                    "stations": stations_payload,
                }
            ),
            200,
        )

    return app
