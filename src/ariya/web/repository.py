"""Read-only PostgreSQL + PostGIS queries for available fast charging stations."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ariya.web.config import WebSettings
from ariya.web.tariff_calc import PriceEstimate, TariffRecord, select_best_tariff_estimate

logger = logging.getLogger(__name__)

_AVAILABLE_EVSES_SQL = """
SELECT
    l.country_code,
    l.party_id,
    l.location_id,
    l.name AS location_name,
    l.street,
    l.city,
    l.postal_code,
    l.latitude,
    l.longitude,
    ST_Distance(
        l.geog,
        ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography
    ) AS distance_m,
    o.name AS operator_name,
    e.evse_id,
    e.max_power_kw,
    e.tariff_ids,
    s.status_at
FROM locations l
JOIN evses e
  ON e.country_code = l.country_code
 AND e.party_id = l.party_id
 AND e.location_id = l.location_id
 AND e.is_active
JOIN evse_current_status s
  ON s.evse_id = e.evse_id
LEFT JOIN operators o
  ON o.country_code = l.country_code
 AND o.party_id = l.party_id
WHERE l.is_active
  AND l.geog IS NOT NULL
  AND ST_DWithin(
      l.geog,
      ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography,
      %s
  )
  AND e.max_power_kw >= %s
  AND %s = ANY(e.connector_standards)
  AND s.status = 'AVAILABLE'
  AND cardinality(e.tariff_ids) > 0
ORDER BY distance_m ASC, e.max_power_kw DESC
"""

_TARIFFS_BY_KEYS_SQL = """
SELECT
    t.country_code,
    t.party_id,
    t.tariff_id,
    t.currency,
    t.tariff_type,
    t.tax_included,
    t.start_at,
    t.end_at,
    t.elements
FROM tariffs t
JOIN unnest(%s::text[], %s::text[], %s::text[])
  AS req(country_code, party_id, tariff_id)
  ON t.country_code = req.country_code
 AND t.party_id = req.party_id
 AND t.tariff_id = req.tariff_id
WHERE t.is_active
"""


@dataclass(frozen=True, slots=True)
class StationQuote:
    """Aggregated available station with its best calculated charging price."""

    country_code: str
    party_id: str
    location_id: str
    name: str
    operator_name: str
    street: str
    city: str
    postal_code: str
    latitude: float
    longitude: float
    distance_m: float
    available_evses: int
    max_power_kw: float
    cheapest_evse_id: str
    status_at: datetime | None
    estimate: PriceEstimate

    def to_dict(self) -> dict[str, Any]:
        return {
            "country_code": self.country_code,
            "party_id": self.party_id,
            "location_id": self.location_id,
            "name": self.name,
            "operator_name": self.operator_name,
            "street": self.street,
            "city": self.city,
            "postal_code": self.postal_code,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "distance_m": round(self.distance_m, 1),
            "distance_km": round(self.distance_m / 1000.0, 2),
            "available_evses": self.available_evses,
            "max_power_kw": self.max_power_kw,
            "cheapest_evse_id": self.cheapest_evse_id,
            "status_at": self.status_at.isoformat() if self.status_at else None,
            "total_incl_vat": self.estimate.total_incl_vat,
            "total_excl_vat": self.estimate.total_excl_vat,
            "energy_incl_vat": self.estimate.energy_incl_vat,
            "time_incl_vat": self.estimate.time_incl_vat,
            "flat_incl_vat": self.estimate.flat_incl_vat,
            "effective_eur_per_kwh": self.estimate.effective_eur_per_kwh,
            "currency": self.estimate.currency,
            "tariff_id": self.estimate.tariff_id,
            "tariff_type": self.estimate.tariff_type,
            "breakdown": [
                {
                    "type": item.component_type,
                    "quantity": item.quantity,
                    "unit": item.unit,
                    "unit_price_excl_vat": item.unit_price_excl_vat,
                    "unit_price_incl_vat": item.unit_price_incl_vat,
                    "vat_percent": item.vat_percent,
                    "cost_excl_vat": item.cost_excl_vat,
                    "cost_incl_vat": item.cost_incl_vat,
                }
                for item in self.estimate.breakdown
            ],
        }


def create_web_db_pool(settings: WebSettings) -> Any:
    """Create a synchronous read-only psycopg ConnectionPool for Flask/Gunicorn."""
    from psycopg_pool import ConnectionPool

    pool = ConnectionPool(
        conninfo=settings.database_dsn,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        open=True,
        kwargs={
            "connect_timeout": settings.db_connect_timeout_seconds,
            "application_name": "ariya-web",
            "options": "-c default_transaction_read_only=on",
        },
    )
    logger.info(
        "Web database pool opened (min_size=%d, max_size=%d)",
        settings.db_pool_min_size,
        settings.db_pool_max_size,
    )
    return pool


def ping_database(pool: Any) -> bool:
    """Return True if PostgreSQL answers SELECT 1."""
    try:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                row = cur.fetchone()
                return row is not None and row[0] == 1
    except Exception:
        logger.warning("Web database health check failed", exc_info=True)
        return False


def find_available_chargers(
    pool: Any,
    *,
    lat: float,
    lon: float,
    radius_km: float,
    min_power_kw: float,
    connector_standard: str,
    kwh: float,
    duration_minutes: int,
    reference_time: datetime | None = None,
    timezone_name: str = "Europe/Helsinki",
    max_results: int = 50,
) -> list[StationQuote]:
    """Query available fast chargers within radius_km and rank them by cheapest total price."""
    radius_m = radius_km * 1000.0
    duration_seconds = duration_minutes * 60
    now_utc = (reference_time or datetime.now(UTC)).astimezone(UTC)

    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                _AVAILABLE_EVSES_SQL,
                (lon, lat, lon, lat, radius_m, min_power_kw, connector_standard),
            )
            evse_rows = cur.fetchall()

            if not evse_rows:
                return []

            # Collect unique composite tariff keys to load in a single PK-indexed lookup.
            tariff_keys: set[tuple[str, str, str]] = set()
            for row in evse_rows:
                country_code, party_id = row[0], row[1]
                for tariff_id in row[13] or ():
                    tariff_keys.add((country_code, party_id, tariff_id))

            tariffs_by_key: dict[tuple[str, str, str], TariffRecord] = {}
            if tariff_keys:
                sorted_keys = sorted(tariff_keys)
                cur.execute(
                    _TARIFFS_BY_KEYS_SQL,
                    (
                        [k[0] for k in sorted_keys],
                        [k[1] for k in sorted_keys],
                        [k[2] for k in sorted_keys],
                    ),
                )
                for trow in cur.fetchall():
                    elements = trow[8] if isinstance(trow[8], list) else []
                    record = TariffRecord(
                        country_code=trow[0],
                        party_id=trow[1],
                        tariff_id=trow[2],
                        currency=trow[3],
                        tariff_type=trow[4],
                        tax_included=trow[5],
                        start_at=trow[6],
                        end_at=trow[7],
                        elements=elements,
                    )
                    tariffs_by_key[(record.country_code, record.party_id, record.tariff_id)] = (
                        record
                    )

    # Group available EVSEs by station and pick the best priced available point per station.
    stations: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in evse_rows:
        country_code = str(row[0])
        party_id = str(row[1])
        location_id = str(row[2])
        location_name = (row[3] or "").strip()
        street = (row[4] or "").strip()
        city = (row[5] or "").strip()
        postal_code = (row[6] or "").strip()
        latitude = float(row[7])
        longitude = float(row[8])
        distance_m = float(row[9])
        operator_name = (row[10] or party_id).strip()
        evse_id = str(row[11])
        max_power = float(row[12]) if row[12] is not None else 0.0
        evse_tariff_ids = list(row[13] or ())
        status_at = row[14]

        evse_tariffs = [
            tariffs_by_key[(country_code, party_id, tid)]
            for tid in evse_tariff_ids
            if (country_code, party_id, tid) in tariffs_by_key
        ]
        estimate = select_best_tariff_estimate(
            evse_tariffs,
            kwh=kwh,
            duration_seconds=duration_seconds,
            start_time=now_utc,
            timezone_name=timezone_name,
            evse_max_power_kw=max_power,
        )
        if estimate is None:
            continue

        station_key = (country_code, party_id, location_id)
        entry = stations.get(station_key)
        if entry is None:
            display_name = location_name or street or f"{operator_name} {city}".strip()
            stations[station_key] = {
                "country_code": country_code,
                "party_id": party_id,
                "location_id": location_id,
                "name": display_name,
                "operator_name": operator_name,
                "street": street,
                "city": city,
                "postal_code": postal_code,
                "latitude": latitude,
                "longitude": longitude,
                "distance_m": distance_m,
                "available_evses": 1,
                "max_power_kw": max_power,
                "cheapest_evse_id": evse_id,
                "cheapest_evse_power_kw": max_power,
                "status_at": status_at,
                "estimate": estimate,
            }
        else:
            entry["available_evses"] += 1
            if max_power > entry["max_power_kw"]:
                entry["max_power_kw"] = max_power
            if status_at is not None and (
                entry["status_at"] is None or status_at > entry["status_at"]
            ):
                entry["status_at"] = status_at
            prev: PriceEstimate = entry["estimate"]
            if (estimate.total_incl_vat, -max_power) < (
                prev.total_incl_vat,
                -entry["cheapest_evse_power_kw"],
            ):
                entry["estimate"] = estimate
                entry["cheapest_evse_id"] = evse_id
                entry["cheapest_evse_power_kw"] = max_power

    quotes = [
        StationQuote(
            country_code=s["country_code"],
            party_id=s["party_id"],
            location_id=s["location_id"],
            name=s["name"],
            operator_name=s["operator_name"],
            street=s["street"],
            city=s["city"],
            postal_code=s["postal_code"],
            latitude=s["latitude"],
            longitude=s["longitude"],
            distance_m=s["distance_m"],
            available_evses=s["available_evses"],
            max_power_kw=s["max_power_kw"],
            cheapest_evse_id=s["cheapest_evse_id"],
            status_at=s["status_at"],
            estimate=s["estimate"],
        )
        for s in stations.values()
    ]

    # Cheapest VAT-inclusive price first; break ties by closest distance, then highest power.
    quotes.sort(
        key=lambda q: (
            q.estimate.total_incl_vat,
            q.distance_m,
            -q.max_power_kw,
            q.name.lower(),
        )
    )
    return quotes[:max_results]
