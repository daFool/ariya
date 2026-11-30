"""Pure transformation functions from Digitraffic AFIR REST/MQTT payloads to domain models."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from ariya.models import (
    EvseRecord,
    EvseStatusEvent,
    LocationRecord,
    OperatorRecord,
    TariffRecord,
)

logger = logging.getLogger(__name__)

_WATTS_PER_KW = Decimal("1000")
_KW_QUANT = Decimal("0.01")


def compute_content_hash(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest from canonically serialized JSON."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        logger.warning("Failed to parse ISO-8601 timestamp: %r", value)
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _clean_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _parse_optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def _parse_coordinates(geometry: Any) -> tuple[float | None, float | None]:
    """Extract (longitude, latitude) from a GeoJSON Point geometry."""
    if not isinstance(geometry, dict):
        return None, None
    coords = geometry.get("coordinates")
    if not isinstance(coords, (list, tuple)) or len(coords) < 2:
        return None, None
    try:
        lon = float(coords[0])
        lat = float(coords[1])
    except (TypeError, ValueError):
        return None, None
    return lon, lat


def _compute_max_power_kw(connectors: list[dict[str, Any]]) -> Decimal | None:
    """Return MAX(maxElectricPower) converted from Watts (W) to kilowatts (kW)."""
    max_watts: Decimal | None = None
    for conn in connectors:
        if not isinstance(conn, dict):
            continue
        raw_power = conn.get("maxElectricPower")
        if raw_power is None or isinstance(raw_power, bool):
            continue
        try:
            watts = Decimal(str(raw_power))
        except InvalidOperation:
            continue
        if watts < 0:
            continue
        if max_watts is None or watts > max_watts:
            max_watts = watts

    if max_watts is None:
        return None
    return (max_watts / _WATTS_PER_KW).quantize(_KW_QUANT, rounding=ROUND_HALF_UP)


def parse_operators(payload: Any) -> list[OperatorRecord]:
    """Parse GET /operators root JSON array into deduplicated OperatorRecord items."""
    if not isinstance(payload, list):
        raise ValueError(f"Expected JSON list from /operators, got {type(payload).__name__}")

    records_by_pk: dict[tuple[str, str], OperatorRecord] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        country_code = _clean_optional_str(item.get("countryCode"))
        party_id = _clean_optional_str(item.get("partyId"))
        if not country_code or not party_id:
            logger.warning("Skipping operator missing countryCode or partyId: %r", item)
            continue

        operator_id = _clean_optional_str(item.get("id")) or f"{country_code}*{party_id}"
        details = item.get("details") if isinstance(item.get("details"), dict) else {}

        record = OperatorRecord(
            country_code=country_code,
            party_id=party_id,
            operator_id=operator_id,
            name=_clean_optional_str(details.get("name")),
            website=_clean_optional_str(details.get("website")),
            content_hash=compute_content_hash(item),
            raw_payload=item,
        )
        if record.pk in records_by_pk:
            logger.warning("Duplicate operator key in /operators snapshot: %s", record.pk)
        records_by_pk[record.pk] = record

    return list(records_by_pk.values())


def parse_locations_and_evses(payload: Any) -> tuple[list[LocationRecord], list[EvseRecord]]:
    """Parse GET /locations/all GeoJSON FeatureCollection into locations and EVSEs."""
    if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
        raise ValueError("Expected GeoJSON FeatureCollection with 'features' list from /locations/all")

    locations_by_pk: dict[tuple[str, str, str], LocationRecord] = {}
    evses_by_pk: dict[str, EvseRecord] = {}

    for feature in payload["features"]:
        if not isinstance(feature, dict):
            continue
        props = feature.get("properties")
        if not isinstance(props, dict):
            continue

        operator = props.get("operator") if isinstance(props.get("operator"), dict) else {}
        country_code = _clean_optional_str(operator.get("countryCode"))
        party_id = _clean_optional_str(operator.get("partyId"))
        location_id = _clean_optional_str(props.get("id"))
        if not country_code or not party_id or not location_id:
            logger.warning(
                "Skipping location missing composite key (countryCode/partyId/id): %r",
                location_id,
            )
            continue

        address = props.get("address") if isinstance(props.get("address"), dict) else {}
        longitude, latitude = _parse_coordinates(feature.get("geometry"))

        # Strip nested properties.evses before computing content_hash and raw_payload so
        # EVSE-only edits do not generate spurious locations_history entries (docs/relations.md).
        location_props = {k: v for k, v in props.items() if k != "evses"}
        location_payload = {**feature, "properties": location_props}

        loc_record = LocationRecord(
            country_code=country_code,
            party_id=party_id,
            location_id=location_id,
            name=_clean_optional_str(props.get("name")),
            street=_clean_optional_str(address.get("street")),
            city=_clean_optional_str(address.get("city")),
            postal_code=_clean_optional_str(address.get("postalCode")),
            address_country_code=_clean_optional_str(address.get("countryCode")),
            parking_type=_clean_optional_str(props.get("parkingType")),
            charging_when_closed=_parse_optional_bool(props.get("chargingWhenClosed")),
            latitude=latitude,
            longitude=longitude,
            content_hash=compute_content_hash(location_payload),
            raw_payload=location_payload,
            source_created_at=parse_timestamp(props.get("createdAt")),
            source_updated_at=parse_timestamp(props.get("modifiedAt")),
        )

        if loc_record.pk in locations_by_pk:
            logger.warning("Duplicate location key in /locations/all snapshot: %s", loc_record.pk)
        locations_by_pk[loc_record.pk] = loc_record

        raw_evses = props.get("evses")
        if not isinstance(raw_evses, list):
            continue

        for evse in raw_evses:
            if not isinstance(evse, dict):
                continue
            evse_id = _clean_optional_str(evse.get("id"))
            if not evse_id:
                logger.warning("Skipping EVSE missing id under location %s", loc_record.pk)
                continue

            raw_connectors = evse.get("connectors")
            connectors = (
                [c for c in raw_connectors if isinstance(c, dict)]
                if isinstance(raw_connectors, list)
                else []
            )

            power_types = sorted(
                {
                    pt
                    for c in connectors
                    if (pt := _clean_optional_str(c.get("powerType"))) is not None
                }
            )
            connector_standards = sorted(
                {
                    std
                    for c in connectors
                    if (std := _clean_optional_str(c.get("standard"))) is not None
                }
            )
            raw_capabilities = evse.get("capabilities")
            capabilities = sorted(
                {
                    cap
                    for item in (raw_capabilities if isinstance(raw_capabilities, list) else [])
                    if (cap := _clean_optional_str(item)) is not None
                }
            )
            tariff_ids = sorted(
                {
                    tid
                    for c in connectors
                    for raw_tid in (
                        c.get("tariffIds") if isinstance(c.get("tariffIds"), list) else []
                    )
                    if (tid := _clean_optional_str(raw_tid)) is not None
                }
            )

            evse_record = EvseRecord(
                evse_id=evse_id,
                country_code=country_code,
                party_id=party_id,
                location_id=location_id,
                physical_reference=_clean_optional_str(evse.get("physicalReference")),
                floor_level=_clean_optional_str(evse.get("floorLevel")),
                max_power_kw=_compute_max_power_kw(connectors),
                power_types=power_types,
                connector_standards=connector_standards,
                capabilities=capabilities,
                tariff_ids=tariff_ids,
                connectors=connectors,
                content_hash=compute_content_hash(evse),
                raw_payload=evse,
                source_created_at=parse_timestamp(evse.get("createdAt")),
                source_updated_at=parse_timestamp(evse.get("modifiedAt")),
            )

            existing_evse = evses_by_pk.get(evse_id)
            if existing_evse is not None:
                logger.warning("Duplicate evse_id in /locations/all snapshot: %s", evse_id)
                if (
                    existing_evse.source_updated_at is not None
                    and evse_record.source_updated_at is not None
                    and evse_record.source_updated_at < existing_evse.source_updated_at
                ):
                    continue
            evses_by_pk[evse_id] = evse_record

    return list(locations_by_pk.values()), list(evses_by_pk.values())


def parse_tariffs(payload: Any) -> list[TariffRecord]:
    """Parse GET /tariffs/all response into deduplicated TariffRecord items."""
    if isinstance(payload, dict) and isinstance(payload.get("tariffs"), list):
        items = payload["tariffs"]
    elif isinstance(payload, list):
        items = payload
    else:
        raise ValueError("Expected object with 'tariffs' list from /tariffs/all")

    records_by_pk: dict[tuple[str, str, str], TariffRecord] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        country_code = _clean_optional_str(item.get("countryCode"))
        party_id = _clean_optional_str(item.get("partyId"))
        tariff_id = _clean_optional_str(item.get("id"))
        if not country_code or not party_id or not tariff_id:
            logger.warning("Skipping tariff missing composite key: %r", item.get("id"))
            continue

        raw_elements = item.get("elements")
        elements = raw_elements if isinstance(raw_elements, list) else []

        record = TariffRecord(
            country_code=country_code,
            party_id=party_id,
            tariff_id=tariff_id,
            currency=_clean_optional_str(item.get("currency")),
            tariff_type=_clean_optional_str(item.get("type")),
            tax_included=_clean_optional_str(item.get("taxIncluded")),
            start_at=parse_timestamp(item.get("startDateTime")),
            end_at=parse_timestamp(item.get("endDateTime")),
            elements=elements,
            content_hash=compute_content_hash(item),
            raw_payload=item,
            source_updated_at=parse_timestamp(item.get("lastUpdated")),
        )
        if record.pk in records_by_pk:
            logger.warning("Duplicate tariff key in /tariffs/all snapshot: %s", record.pk)
        records_by_pk[record.pk] = record

    return list(records_by_pk.values())


def parse_rest_statuses(payload: Any) -> list[EvseStatusEvent]:
    """Parse GET /locations/statuses/all into deduplicated EvseStatusEvent items."""
    if isinstance(payload, dict) and isinstance(payload.get("statuses"), list):
        items = payload["statuses"]
    elif isinstance(payload, list):
        items = payload
    else:
        raise ValueError("Expected object with 'statuses' list from /locations/statuses/all")

    events_by_evse: dict[str, EvseStatusEvent] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        evse_id = _clean_optional_str(item.get("evseId"))
        status = _clean_optional_str(item.get("status"))
        api_modified_at = parse_timestamp(item.get("modifiedAt"))
        status_at = parse_timestamp(item.get("lastUpdatedAt")) or api_modified_at
        if not evse_id or not status or status_at is None:
            logger.warning("Skipping invalid REST status entry: %r", item)
            continue

        event = EvseStatusEvent(
            evse_id=evse_id,
            status=status,
            status_at=status_at,
            api_modified_at=api_modified_at,
            source="REST",
        )
        existing = events_by_evse.get(evse_id)
        if existing is not None and event.status_at < existing.status_at:
            continue
        events_by_evse[evse_id] = event

    return list(events_by_evse.values())


def parse_mqtt_status(topic: str, payload: bytes | str) -> EvseStatusEvent:
    """Parse a Digitraffic AFIR MQTT status message into an EvseStatusEvent.

    Expected topic: status-v1/<operatorCountryCode>/<operatorPartyId>/<locationId>/<evseId>
    Expected payload: {"status": "CHARGING", "time": "2026-11-29T12:00:00.000Z"}
    """
    parts = topic.split("/")
    if len(parts) < 5 or parts[0] != "status-v1":
        raise ValueError(f"Unexpected MQTT topic format: {topic!r}")

    evse_id = "/".join(parts[4:]).strip()
    if not evse_id:
        raise ValueError(f"Empty evse_id in MQTT topic: {topic!r}")

    if isinstance(payload, bytes):
        text = payload.decode("utf-8")
    elif isinstance(payload, str):
        text = payload
    else:
        raise ValueError(f"Unsupported MQTT payload type: {type(payload).__name__}")

    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in MQTT payload, got {type(data).__name__}")

    status = _clean_optional_str(data.get("status"))
    status_at = parse_timestamp(data.get("time"))
    if not status or status_at is None:
        raise ValueError(f"Missing required 'status' or valid 'time' in MQTT payload: {data!r}")

    return EvseStatusEvent(
        evse_id=evse_id,
        status=status,
        status_at=status_at,
        api_modified_at=None,
        source="MQTT",
    )
