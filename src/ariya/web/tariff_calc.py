"""OCPI 2.2.1 tariff evaluator for estimating EV charging session costs."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

_WEEKDAY_NAMES = (
    "MONDAY",
    "TUESDAY",
    "WEDNESDAY",
    "THURSDAY",
    "FRIDAY",
    "SATURDAY",
    "SUNDAY",
)

_STANDARD_TARIFF_TYPES = {None, "", "AD_HOC_PAYMENT", "REGULAR"}


@dataclass(frozen=True, slots=True)
class TariffRecord:
    """Tariff row loaded from the PostgreSQL tariffs table."""

    country_code: str
    party_id: str
    tariff_id: str
    currency: str | None
    tariff_type: str | None
    tax_included: str | None
    start_at: datetime | None
    end_at: datetime | None
    elements: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class ComponentBreakdown:
    """Single billed line item in a charging cost estimate."""

    component_type: str
    quantity: float
    unit: str
    unit_price_excl_vat: float
    unit_price_incl_vat: float
    vat_percent: float
    cost_excl_vat: float
    cost_incl_vat: float


@dataclass(frozen=True, slots=True)
class PriceEstimate:
    """Calculated cost estimate for a single tariff and charging session."""

    tariff_id: str
    tariff_type: str | None
    currency: str
    tax_included_flag: str | None
    total_excl_vat: float
    total_incl_vat: float
    energy_incl_vat: float
    time_incl_vat: float
    flat_incl_vat: float
    effective_eur_per_kwh: float
    breakdown: tuple[ComponentBreakdown, ...]


def _parse_hhmm(value: Any) -> int | None:
    """Parse an OCPI HH:MM (or HH:MM:SS) string into seconds from midnight."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(parts[2]) if len(parts) == 3 else 0
    except ValueError:
        return None
    if hours == 24 and minutes == 0 and seconds == 0:
        return 86400
    if not (0 <= hours <= 23 and 0 <= minutes <= 59 and 0 <= seconds <= 59):
        return None
    return hours * 3600 + minutes * 60 + seconds


def _parse_iso_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _as_int(value: Any) -> int | None:
    parsed = _as_float(value)
    if parsed is None:
        return None
    return int(parsed)


def _get_restriction(restrictions: dict[str, Any], camel_key: str, snake_key: str) -> Any:
    if camel_key in restrictions:
        return restrictions[camel_key]
    return restrictions.get(snake_key)


def _matches_time_of_day(local_dt: datetime, start_sec: int | None, end_sec: int | None) -> bool:
    if start_sec is None and end_sec is None:
        return True
    current_sec = local_dt.hour * 3600 + local_dt.minute * 60 + local_dt.second
    if start_sec is not None and end_sec is not None:
        if start_sec == end_sec:
            return True
        if start_sec < end_sec:
            return start_sec <= current_sec < end_sec
        # Overnight window, e.g. 20:00 -> 07:00
        return current_sec >= start_sec or current_sec < end_sec
    if start_sec is not None:
        return current_sec >= start_sec
    assert end_sec is not None
    return current_sec < end_sec


def _element_matches(
    restrictions: dict[str, Any] | None,
    *,
    local_dt: datetime,
    elapsed_seconds: float,
    cumulative_kwh: float,
    evse_max_power_kw: float | None,
) -> bool:
    """Return True if an OCPI TariffElement's restrictions match the given session instant."""
    if not restrictions:
        return True

    reservation = restrictions.get("reservation")
    if isinstance(reservation, str) and reservation.strip().upper() in {
        "RESERVATION",
        "RESERVATION_EXPIRES",
    }:
        return False

    start_date = _parse_iso_date(_get_restriction(restrictions, "startDate", "start_date"))
    if start_date is not None and local_dt.date() < start_date:
        return False

    end_date = _parse_iso_date(_get_restriction(restrictions, "endDate", "end_date"))
    if end_date is not None and local_dt.date() >= end_date:
        return False

    day_of_week = _get_restriction(restrictions, "dayOfWeek", "day_of_week")
    if isinstance(day_of_week, list) and day_of_week:
        allowed_days = {str(d).strip().upper() for d in day_of_week}
        if _WEEKDAY_NAMES[local_dt.weekday()] not in allowed_days:
            return False

    start_time_sec = _parse_hhmm(_get_restriction(restrictions, "startTime", "start_time"))
    end_time_sec = _parse_hhmm(_get_restriction(restrictions, "endTime", "end_time"))
    if not _matches_time_of_day(local_dt, start_time_sec, end_time_sec):
        return False

    min_duration = _as_float(_get_restriction(restrictions, "minDuration", "min_duration"))
    if min_duration is not None and elapsed_seconds < min_duration:
        return False

    max_duration = _as_float(_get_restriction(restrictions, "maxDuration", "max_duration"))
    if max_duration is not None and elapsed_seconds >= max_duration:
        return False

    min_kwh = _as_float(_get_restriction(restrictions, "minKwh", "min_kwh"))
    if min_kwh is not None and cumulative_kwh < min_kwh:
        return False

    max_kwh = _as_float(_get_restriction(restrictions, "maxKwh", "max_kwh"))
    if max_kwh is not None and cumulative_kwh >= max_kwh:
        return False

    if evse_max_power_kw is not None:
        min_power = _as_float(_get_restriction(restrictions, "minPower", "min_power"))
        max_power = _as_float(_get_restriction(restrictions, "maxPower", "max_power"))
        if min_power is not None and evse_max_power_kw < min_power:
            return False
        if max_power is not None:
            if min_power is not None and math.isclose(min_power, max_power):
                if not math.isclose(evse_max_power_kw, max_power):
                    return False
            elif evse_max_power_kw >= max_power:
                return False

    return True


def _collect_breakpoints(
    elements: list[dict[str, Any]],
    *,
    local_start: datetime,
    duration_seconds: int,
    kwh: float,
    tz: ZoneInfo,
) -> list[float]:
    """Collect sorted session offset breakpoints (seconds) where active rules may change."""
    points: set[float] = {0.0, float(duration_seconds)}
    local_end = local_start + timedelta(seconds=duration_seconds)

    clock_seconds_to_check: set[int] = {0}  # Always include midnight for dayOfWeek/date boundaries

    for element in elements:
        restrictions = element.get("restrictions")
        if not isinstance(restrictions, dict):
            continue

        for key_pair in (("minDuration", "min_duration"), ("maxDuration", "max_duration")):
            val = _as_float(_get_restriction(restrictions, *key_pair))
            if val is not None and 0.0 < val < duration_seconds:
                points.add(val)

        if kwh > 0:
            for key_pair in (("minKwh", "min_kwh"), ("maxKwh", "max_kwh")):
                val = _as_float(_get_restriction(restrictions, *key_pair))
                if val is not None and 0.0 < val < kwh:
                    points.add((val / kwh) * duration_seconds)

        for key_pair in (("startTime", "start_time"), ("endTime", "end_time")):
            sec = _parse_hhmm(_get_restriction(restrictions, *key_pair))
            if sec is not None:
                clock_seconds_to_check.add(sec % 86400)

    # Project each relevant wall-clock boundary onto calendar days covered by the session.
    day_cursor = local_start.date()
    end_day = local_end.date()
    while day_cursor <= end_day:
        for sec in clock_seconds_to_check:
            hours, rem = divmod(sec, 3600)
            minutes, seconds = divmod(rem, 60)
            candidate_dt = datetime.combine(
                day_cursor,
                time(hour=hours, minute=minutes, second=seconds),
                tzinfo=tz,
            )
            offset = (candidate_dt - local_start).total_seconds()
            if 0.0 < offset < duration_seconds:
                points.add(offset)
        day_cursor += timedelta(days=1)

    return sorted(points)


def _get_price_components(element: dict[str, Any]) -> list[dict[str, Any]]:
    raw = element.get("priceComponents")
    if not isinstance(raw, list):
        raw = element.get("price_components")
    if not isinstance(raw, list):
        return []
    return [c for c in raw if isinstance(c, dict)]


def _vat_split(raw_cost: float, vat_percent: float, tax_included: str | None) -> tuple[float, float]:
    """Return (cost_excl_vat, cost_incl_vat) based on OCPI tax_included and component VAT."""
    flag = (tax_included or "").strip().upper()
    factor = 1.0 + (vat_percent / 100.0) if vat_percent > 0 else 1.0
    if flag == "YES":
        return raw_cost / factor, raw_cost
    return raw_cost, raw_cost * factor


def _is_tariff_active_at(tariff: TariffRecord, when: datetime) -> bool:
    when_utc = when.astimezone(UTC)
    if tariff.start_at is not None and when_utc < tariff.start_at.astimezone(UTC):
        return False
    if tariff.end_at is not None and when_utc >= tariff.end_at.astimezone(UTC):
        return False
    return True


def estimate_tariff_cost(
    tariff: TariffRecord,
    *,
    kwh: float,
    duration_seconds: int,
    start_time: datetime | None = None,
    timezone_name: str = "Europe/Helsinki",
    evse_max_power_kw: float | None = None,
) -> PriceEstimate | None:
    """Estimate total charging cost for a single OCPI tariff.

    Returns None when the tariff is not currently active or has no applicable price components.
    """
    if kwh <= 0 or duration_seconds <= 0:
        raise ValueError("kwh and duration_seconds must be positive")
    if not tariff.elements:
        return None

    tz = ZoneInfo(timezone_name)
    now_utc = (start_time or datetime.now(UTC)).astimezone(UTC)
    if not _is_tariff_active_at(tariff, now_utc):
        return None

    local_start = now_utc.astimezone(tz)
    breakpoints = _collect_breakpoints(
        tariff.elements,
        local_start=local_start,
        duration_seconds=duration_seconds,
        kwh=kwh,
        tz=tz,
    )

    # Accumulate raw quantities per (element_index, component_index) bucket so stepSize
    # rounding is applied cleanly once per component rule rather than per sub-slice.
    energy_buckets: dict[tuple[int, int], float] = {}
    time_buckets: dict[tuple[int, int], float] = {}
    flat_bucket: tuple[int, int] | None = None
    component_meta: dict[tuple[int, int], dict[str, Any]] = {}

    for idx in range(len(breakpoints) - 1):
        seg_start = breakpoints[idx]
        seg_end = breakpoints[idx + 1]
        seg_duration = seg_end - seg_start
        if seg_duration <= 1e-9:
            continue

        mid_offset = (seg_start + seg_end) / 2.0
        local_mid = local_start + timedelta(seconds=mid_offset)
        cumulative_kwh = kwh * (mid_offset / duration_seconds)
        seg_kwh = kwh * (seg_duration / duration_seconds)

        matched_energy = False
        matched_time = False

        for el_idx, element in enumerate(tariff.elements):
            if not isinstance(element, dict):
                continue
            restrictions = element.get("restrictions")
            if restrictions is not None and not isinstance(restrictions, dict):
                continue
            if not _element_matches(
                restrictions,
                local_dt=local_mid,
                elapsed_seconds=mid_offset,
                cumulative_kwh=cumulative_kwh,
                evse_max_power_kw=evse_max_power_kw,
            ):
                continue

            for comp_idx, comp in enumerate(_get_price_components(element)):
                comp_type = str(comp.get("type", "")).strip().upper()
                price = _as_float(comp.get("price"))
                if price is None or price < 0:
                    continue

                key = (el_idx, comp_idx)
                if comp_type == "ENERGY" and not matched_energy:
                    energy_buckets[key] = energy_buckets.get(key, 0.0) + seg_kwh
                    component_meta[key] = comp
                    matched_energy = True
                elif comp_type == "TIME" and not matched_time:
                    time_buckets[key] = time_buckets.get(key, 0.0) + seg_duration
                    component_meta[key] = comp
                    matched_time = True
                elif comp_type == "FLAT" and flat_bucket is None:
                    flat_bucket = key
                    component_meta[key] = comp

    if not energy_buckets and not time_buckets and flat_bucket is None:
        return None

    breakdown: list[ComponentBreakdown] = []
    total_excl = 0.0
    total_incl = 0.0
    energy_incl = 0.0
    time_incl = 0.0
    flat_incl = 0.0

    for key, raw_kwh in energy_buckets.items():
        comp = component_meta[key]
        price = float(_as_float(comp.get("price")) or 0.0)
        vat = float(_as_float(comp.get("vat")) or 0.0)
        step_wh = max(1, _as_int(comp.get("stepSize") or comp.get("step_size")) or 1)
        billed_wh = math.ceil((raw_kwh * 1000.0) / step_wh - 1e-9) * step_wh
        billed_kwh = billed_wh / 1000.0

        unit_excl, unit_incl = _vat_split(price, vat, tariff.tax_included)
        cost_excl, cost_incl = _vat_split(billed_kwh * price, vat, tariff.tax_included)
        total_excl += cost_excl
        total_incl += cost_incl
        energy_incl += cost_incl
        breakdown.append(
            ComponentBreakdown(
                component_type="ENERGY",
                quantity=round(billed_kwh, 3),
                unit="kWh",
                unit_price_excl_vat=round(unit_excl, 4),
                unit_price_incl_vat=round(unit_incl, 4),
                vat_percent=vat,
                cost_excl_vat=round(cost_excl, 4),
                cost_incl_vat=round(cost_incl, 4),
            )
        )

    for key, raw_seconds in time_buckets.items():
        comp = component_meta[key]
        price = float(_as_float(comp.get("price")) or 0.0)
        vat = float(_as_float(comp.get("vat")) or 0.0)
        step_sec = max(1, _as_int(comp.get("stepSize") or comp.get("step_size")) or 1)
        billed_seconds = math.ceil(raw_seconds / step_sec - 1e-9) * step_sec
        billed_hours = billed_seconds / 3600.0

        unit_excl, unit_incl = _vat_split(price, vat, tariff.tax_included)
        cost_excl, cost_incl = _vat_split(billed_hours * price, vat, tariff.tax_included)
        total_excl += cost_excl
        total_incl += cost_incl
        time_incl += cost_incl
        breakdown.append(
            ComponentBreakdown(
                component_type="TIME",
                quantity=round(billed_seconds / 60.0, 2),
                unit="min",
                unit_price_excl_vat=round(unit_excl, 4),
                unit_price_incl_vat=round(unit_incl, 4),
                vat_percent=vat,
                cost_excl_vat=round(cost_excl, 4),
                cost_incl_vat=round(cost_incl, 4),
            )
        )

    if flat_bucket is not None:
        comp = component_meta[flat_bucket]
        price = float(_as_float(comp.get("price")) or 0.0)
        vat = float(_as_float(comp.get("vat")) or 0.0)
        unit_excl, unit_incl = _vat_split(price, vat, tariff.tax_included)
        cost_excl, cost_incl = _vat_split(price, vat, tariff.tax_included)
        total_excl += cost_excl
        total_incl += cost_incl
        flat_incl += cost_incl
        breakdown.append(
            ComponentBreakdown(
                component_type="FLAT",
                quantity=1.0,
                unit="kerta",
                unit_price_excl_vat=round(unit_excl, 4),
                unit_price_incl_vat=round(unit_incl, 4),
                vat_percent=vat,
                cost_excl_vat=round(cost_excl, 4),
                cost_incl_vat=round(cost_incl, 4),
            )
        )

    return PriceEstimate(
        tariff_id=tariff.tariff_id,
        tariff_type=tariff.tariff_type,
        currency=(tariff.currency or "EUR").upper(),
        tax_included_flag=tariff.tax_included,
        total_excl_vat=round(total_excl, 2),
        total_incl_vat=round(total_incl, 2),
        energy_incl_vat=round(energy_incl, 2),
        time_incl_vat=round(time_incl, 2),
        flat_incl_vat=round(flat_incl, 2),
        effective_eur_per_kwh=round(total_incl / kwh, 4),
        breakdown=tuple(breakdown),
    )


def select_best_tariff_estimate(
    tariffs: list[TariffRecord],
    *,
    kwh: float,
    duration_seconds: int,
    start_time: datetime | None = None,
    timezone_name: str = "Europe/Helsinki",
    evse_max_power_kw: float | None = None,
) -> PriceEstimate | None:
    """Evaluate all tariffs attached to an EVSE and select the best applicable estimate.

    Standard public tariffs (AD_HOC_PAYMENT, REGULAR, or unspecified) take precedence over
    specialized profile tariffs. Among equal-priority candidates, the lowest VAT-inclusive
    total wins.
    """
    candidates: list[tuple[int, float, PriceEstimate]] = []
    for tariff in tariffs:
        estimate = estimate_tariff_cost(
            tariff,
            kwh=kwh,
            duration_seconds=duration_seconds,
            start_time=start_time,
            timezone_name=timezone_name,
            evse_max_power_kw=evse_max_power_kw,
        )
        if estimate is None:
            continue
        norm_type = (tariff.tariff_type or "").strip().upper() or None
        priority = 0 if norm_type in _STANDARD_TARIFF_TYPES else 1
        candidates.append((priority, estimate.total_incl_vat, estimate))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2].tariff_id))
    return candidates[0][2]
