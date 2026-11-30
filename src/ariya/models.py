"""Typed domain records matching the PostgreSQL schema in docs/relations.md."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

StatusSource = Literal["REST", "MQTT"]


@dataclass(frozen=True, slots=True)
class OperatorRecord:
    country_code: str
    party_id: str
    operator_id: str
    name: str | None
    website: str | None
    content_hash: str
    raw_payload: dict[str, Any]

    @property
    def pk(self) -> tuple[str, str]:
        return (self.country_code, self.party_id)


@dataclass(frozen=True, slots=True)
class LocationRecord:
    country_code: str
    party_id: str
    location_id: str
    name: str | None
    street: str | None
    city: str | None
    postal_code: str | None
    address_country_code: str | None
    parking_type: str | None
    charging_when_closed: bool | None
    latitude: float | None
    longitude: float | None
    content_hash: str
    raw_payload: dict[str, Any]
    source_created_at: datetime | None
    source_updated_at: datetime | None

    @property
    def pk(self) -> tuple[str, str, str]:
        return (self.country_code, self.party_id, self.location_id)


@dataclass(frozen=True, slots=True)
class EvseRecord:
    evse_id: str
    country_code: str
    party_id: str
    location_id: str
    physical_reference: str | None
    floor_level: str | None
    max_power_kw: Decimal | None
    power_types: list[str]
    connector_standards: list[str]
    capabilities: list[str]
    tariff_ids: list[str]
    connectors: list[dict[str, Any]]
    content_hash: str
    raw_payload: dict[str, Any]
    source_created_at: datetime | None
    source_updated_at: datetime | None

    @property
    def pk(self) -> str:
        return self.evse_id


@dataclass(frozen=True, slots=True)
class TariffRecord:
    country_code: str
    party_id: str
    tariff_id: str
    currency: str | None
    tariff_type: str | None
    tax_included: str | None
    start_at: datetime | None
    end_at: datetime | None
    elements: list[dict[str, Any]]
    content_hash: str
    raw_payload: dict[str, Any]
    source_updated_at: datetime | None

    @property
    def pk(self) -> tuple[str, str, str]:
        return (self.country_code, self.party_id, self.tariff_id)


@dataclass(frozen=True, slots=True)
class EvseStatusEvent:
    evse_id: str
    status: str
    status_at: datetime
    api_modified_at: datetime | None
    source: StatusSource


@dataclass(frozen=True, slots=True)
class ReferenceSyncStats:
    total_incoming: int
    created: int = 0
    updated: int = 0
    restored: int = 0
    unchanged: int = 0
    removed: int = 0


@dataclass(frozen=True, slots=True)
class StatusSyncStats:
    total_incoming: int
    history_inserted: int = 0
    current_upserted: int = 0
    ignored: int = 0
