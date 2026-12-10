"""Unit tests for OCPI 2.2.1 tariff calculation."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from ariya.web.tariff_calc import (
    TariffRecord,
    estimate_tariff_cost,
    select_best_tariff_estimate,
)

HELSINKI = ZoneInfo("Europe/Helsinki")


def _make_tariff(
    elements: list[dict],
    *,
    tariff_id: str = "t-1",
    tariff_type: str | None = "REGULAR",
    tax_included: str | None = "NO",
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> TariffRecord:
    return TariffRecord(
        country_code="FI",
        party_id="CPO",
        tariff_id=tariff_id,
        currency="EUR",
        tariff_type=tariff_type,
        tax_included=tax_included,
        start_at=start_at,
        end_at=end_at,
        elements=elements,
    )


class TariffCalculatorTests(unittest.TestCase):
    def test_example_1_under_and_over_duration_threshold(self) -> None:
        """Matches Example 1 in docs/frontend_architecture.md."""
        tariff = _make_tariff(
            [
                {
                    "restrictions": {"maxDuration": 2700},
                    "priceComponents": [
                        {"vat": 25.5, "type": "ENERGY", "price": 0.3107, "stepSize": 1}
                    ],
                },
                {
                    "restrictions": {"minDuration": 2700},
                    "priceComponents": [
                        {"vat": 25.5, "type": "ENERGY", "price": 0.3107, "stepSize": 1},
                        {"vat": 25.5, "type": "TIME", "price": 9.5617, "stepSize": 60},
                        {"vat": 25.5, "type": "PARKING_TIME", "price": 9.5617, "stepSize": 60},
                    ],
                },
            ],
            tariff_id="tariff-station-CS7SbZ62rVq",
        )
        now = datetime(2026, 12, 10, 12, 0, tzinfo=HELSINKI)

        # 45 min (2700 s): energy only, no overtime fee.
        under = estimate_tariff_cost(tariff, kwh=63.0, duration_seconds=2700, start_time=now)
        assert under is not None
        self.assertAlmostEqual(under.total_excl_vat, 19.57, places=2)
        self.assertAlmostEqual(under.total_incl_vat, 24.57, places=2)
        self.assertEqual(under.time_incl_vat, 0.0)

        # 60 min (3600 s): energy + 15 min (0.25 h) overtime fee at 9.5617 EUR/h ex-VAT.
        over = estimate_tariff_cost(tariff, kwh=63.0, duration_seconds=3600, start_time=now)
        assert over is not None
        self.assertAlmostEqual(over.total_excl_vat, 21.96, places=2)
        self.assertAlmostEqual(over.total_incl_vat, 27.57, places=2)
        self.assertAlmostEqual(over.energy_incl_vat, 24.57, places=2)
        self.assertAlmostEqual(over.time_incl_vat, 3.00, places=2)

        # 45 min + 1 s (2701 s): stepSize=60 rounds 1 s up to 1 full minute (0.20 EUR incl VAT).
        just_over = estimate_tariff_cost(tariff, kwh=63.0, duration_seconds=2701, start_time=now)
        assert just_over is not None
        self.assertAlmostEqual(just_over.time_incl_vat, 0.20, places=2)

    def test_example_2_day_night_and_boundary_crossing(self) -> None:
        """Matches Example 2 in docs/frontend_architecture.md including 20:00 crossing."""
        tariff = _make_tariff(
            [
                {
                    "restrictions": {"startTime": "07:00", "endTime": "20:00"},
                    "priceComponents": [
                        {"vat": 25.5, "type": "ENERGY", "price": 0.2789, "stepSize": 1}
                    ],
                },
                {
                    "restrictions": {"startTime": "20:00", "endTime": "07:00"},
                    "priceComponents": [
                        {"vat": 25.5, "type": "ENERGY", "price": 0.239, "stepSize": 1}
                    ],
                },
                {
                    "restrictions": {"minDuration": 5400},
                    "priceComponents": [
                        {"vat": 25.5, "type": "TIME", "price": 9.5618, "stepSize": 1},
                        {"vat": 25.5, "type": "PARKING_TIME", "price": 9.5618, "stepSize": 1},
                    ],
                },
            ]
        )

        # Daytime 12:00-13:00 (no overtime fee because 3600 <= 5400)
        day = estimate_tariff_cost(
            tariff,
            kwh=63.0,
            duration_seconds=3600,
            start_time=datetime(2026, 12, 10, 12, 0, tzinfo=HELSINKI),
        )
        assert day is not None
        self.assertAlmostEqual(day.total_excl_vat, 17.57, places=2)
        self.assertAlmostEqual(day.total_incl_vat, 22.05, places=2)
        self.assertEqual(day.time_incl_vat, 0.0)

        # Nighttime 22:00-23:00
        night = estimate_tariff_cost(
            tariff,
            kwh=63.0,
            duration_seconds=3600,
            start_time=datetime(2026, 12, 10, 22, 0, tzinfo=HELSINKI),
        )
        assert night is not None
        self.assertAlmostEqual(night.total_excl_vat, 15.06, places=2)
        self.assertAlmostEqual(night.total_incl_vat, 18.90, places=2)

        # Crossing 20:00 boundary: 19:30-20:30 -> 50% day + 50% night
        crossing = estimate_tariff_cost(
            tariff,
            kwh=63.0,
            duration_seconds=3600,
            start_time=datetime(2026, 12, 10, 19, 30, tzinfo=HELSINKI),
        )
        assert crossing is not None
        expected_incl = round((22.0512 + 18.8965) / 2.0, 2)
        self.assertAlmostEqual(crossing.total_incl_vat, expected_incl, places=2)

        # 100 min (6000 s) -> 10 min (600 s = 1/6 h) overtime at 12.00 EUR/h incl VAT = 2.00 EUR
        long_charge = estimate_tariff_cost(
            tariff,
            kwh=63.0,
            duration_seconds=6000,
            start_time=datetime(2026, 12, 10, 12, 0, tzinfo=HELSINKI),
        )
        assert long_charge is not None
        self.assertAlmostEqual(long_charge.time_incl_vat, 2.00, places=2)
        self.assertAlmostEqual(long_charge.total_incl_vat, 24.05, places=2)

    def test_flat_fee_and_tax_included_yes(self) -> None:
        tariff = _make_tariff(
            [
                {
                    "priceComponents": [
                        {"vat": 25.5, "type": "FLAT", "price": 1.00},
                        {"vat": 25.5, "type": "ENERGY", "price": 0.35, "stepSize": 1},
                    ]
                }
            ],
            tax_included="YES",
        )
        est = estimate_tariff_cost(
            tariff,
            kwh=50.0,
            duration_seconds=1800,
            start_time=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        )
        assert est is not None
        # Price already includes VAT -> 1.00 + 50 * 0.35 = 18.50 EUR incl VAT.
        self.assertAlmostEqual(est.total_incl_vat, 18.50, places=2)
        self.assertAlmostEqual(est.flat_incl_vat, 1.00, places=2)
        self.assertAlmostEqual(est.energy_incl_vat, 17.50, places=2)
        self.assertAlmostEqual(est.total_excl_vat, round(18.50 / 1.255, 2), places=2)

    def test_inactive_empty_or_reservation_tariffs_return_none(self) -> None:
        now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

        empty_tariff = _make_tariff([])
        self.assertIsNone(
            estimate_tariff_cost(empty_tariff, kwh=63.0, duration_seconds=3600, start_time=now)
        )

        expired = _make_tariff(
            [{"priceComponents": [{"type": "ENERGY", "price": 0.25, "vat": 25.5}]}],
            end_at=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
        )
        self.assertIsNone(
            estimate_tariff_cost(expired, kwh=63.0, duration_seconds=3600, start_time=now)
        )

        reservation_only = _make_tariff(
            [
                {
                    "restrictions": {"reservation": "RESERVATION"},
                    "priceComponents": [{"type": "FLAT", "price": 2.0, "vat": 25.5}],
                }
            ]
        )
        self.assertIsNone(
            estimate_tariff_cost(reservation_only, kwh=63.0, duration_seconds=3600, start_time=now)
        )

    def test_explicit_free_tariff_is_valid(self) -> None:
        free_tariff = _make_tariff(
            [{"priceComponents": [{"type": "ENERGY", "price": 0.0, "vat": 25.5, "stepSize": 1}]}]
        )
        est = estimate_tariff_cost(
            free_tariff,
            kwh=63.0,
            duration_seconds=3600,
            start_time=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        )
        assert est is not None
        self.assertEqual(est.total_incl_vat, 0.0)

    def test_select_best_tariff_prefers_standard_over_profile(self) -> None:
        now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        profile_cheap = _make_tariff(
            [{"priceComponents": [{"type": "ENERGY", "price": 0.15, "vat": 25.5}]}],
            tariff_id="profile-cheap",
            tariff_type="PROFILE_CHEAP",
        )
        ad_hoc = _make_tariff(
            [{"priceComponents": [{"type": "ENERGY", "price": 0.30, "vat": 25.5}]}],
            tariff_id="ad-hoc",
            tariff_type="AD_HOC_PAYMENT",
        )
        regular = _make_tariff(
            [{"priceComponents": [{"type": "ENERGY", "price": 0.28, "vat": 25.5}]}],
            tariff_id="regular",
            tariff_type="REGULAR",
        )

        best = select_best_tariff_estimate(
            [profile_cheap, ad_hoc, regular],
            kwh=50.0,
            duration_seconds=1800,
            start_time=now,
        )
        assert best is not None
        self.assertEqual(best.tariff_id, "regular")


if __name__ == "__main__":
    unittest.main()
