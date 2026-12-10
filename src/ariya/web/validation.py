"""Query parameter parsing and validation for /api/chargers."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from ariya.web.config import WebSettings


class QueryValidationError(ValueError):
    """Raised when an API query parameter is missing or out of bounds."""


@dataclass(frozen=True, slots=True)
class ChargerQuery:
    """Validated query parameters for finding available fast chargers."""

    lat: float
    lon: float
    kwh: float
    duration_min: int
    radius_km: float
    min_kw: float
    connector_standard: str

    def to_dict(self) -> dict[str, object]:
        return {
            "lat": self.lat,
            "lon": self.lon,
            "kwh": self.kwh,
            "duration_min": self.duration_min,
            "radius_km": self.radius_km,
            "min_kw": self.min_kw,
            "connector_standard": self.connector_standard,
        }


def _parse_float_param(
    args: Mapping[str, str],
    name: str,
    *,
    default: float | None = None,
    minimum: float | None = None,
    maximum: float | None = None,
    exclusive_min: bool = False,
) -> float:
    raw = args.get(name)
    if raw is None or raw.strip() == "":
        if default is None:
            raise QueryValidationError(f"Parametri '{name}' on pakollinen.")
        value = default
    else:
        try:
            value = float(raw.strip().replace(",", "."))
        except ValueError as exc:
            raise QueryValidationError(f"Parametrin '{name}' arvo '{raw}' ei ole numero.") from exc

    if not math.isfinite(value):
        raise QueryValidationError(f"Parametrin '{name}' arvo ei ole kelvollinen.")
    if minimum is not None:
        if exclusive_min and value <= minimum:
            raise QueryValidationError(f"Parametrin '{name}' on oltava suurempi kuin {minimum}.")
        if not exclusive_min and value < minimum:
            raise QueryValidationError(f"Parametrin '{name}' on oltava vähintään {minimum}.")
    if maximum is not None and value > maximum:
        raise QueryValidationError(f"Parametrin '{name}' on oltava enintään {maximum}.")
    return value


def _parse_int_param(
    args: Mapping[str, str],
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = args.get(name)
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = int(round(float(raw.strip().replace(",", "."))))
        except ValueError as exc:
            raise QueryValidationError(
                f"Parametrin '{name}' arvo '{raw}' ei ole kokonaisluku."
            ) from exc
    if value < minimum or value > maximum:
        raise QueryValidationError(
            f"Parametrin '{name}' on oltava välillä {minimum}–{maximum}."
        )
    return value


def parse_chargers_query(args: Mapping[str, str], settings: WebSettings) -> ChargerQuery:
    """Parse and validate /api/chargers query parameters."""
    lat = _parse_float_param(args, "lat", minimum=-90.0, maximum=90.0)
    lon = _parse_float_param(args, "lon", minimum=-180.0, maximum=180.0)
    kwh = _parse_float_param(
        args,
        "kwh",
        default=settings.default_kwh,
        minimum=0.0,
        maximum=500.0,
        exclusive_min=True,
    )
    duration_min = _parse_int_param(
        args,
        "duration_min",
        default=settings.default_duration_minutes,
        minimum=1,
        maximum=1440,
    )
    radius_km = _parse_float_param(
        args,
        "radius_km",
        default=settings.default_radius_km,
        minimum=0.5,
        maximum=200.0,
    )
    min_kw = _parse_float_param(
        args,
        "min_kw",
        default=settings.default_min_power_kw,
        minimum=0.0,
        maximum=1000.0,
    )
    return ChargerQuery(
        lat=lat,
        lon=lon,
        kwh=kwh,
        duration_min=duration_min,
        radius_km=radius_km,
        min_kw=min_kw,
        connector_standard=settings.default_connector_standard,
    )
