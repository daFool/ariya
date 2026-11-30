"""Tests for Digitraffic AFIR REST/MQTT payload parsing and hashing."""

from __future__ import annotations

import copy
import unittest
from datetime import UTC, datetime
from decimal import Decimal

from ariya.transform import (
    compute_content_hash,
    parse_locations_and_evses,
    parse_mqtt_status,
    parse_operators,
    parse_rest_statuses,
    parse_tariffs,
    parse_timestamp,
)


class TransformTests(unittest.TestCase):
    def test_content_hash_is_key_order_independent(self) -> None:
        h1 = compute_content_hash({"b": 1, "a": {"y": True, "x": "äöå"}})
        h2 = compute_content_hash({"a": {"x": "äöå", "y": True}, "b": 1})
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 64)

    def test_parse_timestamp_normalizes_to_utc(self) -> None:
        dt_z = parse_timestamp("2026-11-29T12:00:00.500Z")
        self.assertEqual(dt_z, datetime(2026, 11, 29, 12, 0, 0, 500_000, tzinfo=UTC))

        dt_offset = parse_timestamp("2026-11-29T14:00:00+02:00")
        self.assertEqual(dt_offset, datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC))

        self.assertIsNone(parse_timestamp(None))
        self.assertIsNone(parse_timestamp(""))
        self.assertIsNone(parse_timestamp("not-a-timestamp"))

    def test_parse_operators(self) -> None:
        payload = [
            {
                "id": "FI*ABC",
                "countryCode": "FI",
                "partyId": "ABC",
                "details": {"name": "ABC Lataus", "website": "https://abcasemat.fi"},
            },
            {
                "countryCode": "NO",
                "partyId": "MER",
                "details": {"name": "Mer"},
            },
            {"id": "BAD"},
        ]
        records = parse_operators(payload)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0].pk, ("FI", "ABC"))
        self.assertEqual(records[0].operator_id, "FI*ABC")
        self.assertEqual(records[0].name, "ABC Lataus")
        self.assertEqual(records[1].operator_id, "NO*MER")

    def test_parse_locations_strips_evses_from_location_hash_and_maps_evse_fields(self) -> None:
        feature_collection = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [24.9384, 60.1699]},
                    "properties": {
                        "id": "LOC-1",
                        "name": "Kamppi",
                        "operator": {"countryCode": "FI", "partyId": "ABC"},
                        "address": {
                            "street": "Urho Kekkosen katu 1",
                            "city": "Helsinki",
                            "postalCode": "00100",
                            "countryCode": "FIN",
                        },
                        "parkingType": "UNDERGROUND_GARAGE",
                        "chargingWhenClosed": True,
                        "createdAt": "2025-01-01T00:00:00Z",
                        "modifiedAt": "2026-11-28T10:00:00Z",
                        "evses": [
                            {
                                "id": "FI*ABC*E001",
                                "physicalReference": "",
                                "floorLevel": "-1",
                                "capabilities": ["RFID_READER", "CONTACTLESS_CARD_SUPPORT"],
                                "createdAt": "2025-01-01T00:00:00Z",
                                "modifiedAt": "2026-11-28T10:05:00Z",
                                "connectors": [
                                    {
                                        "standard": "IEC_62196_T2",
                                        "powerType": "AC_3_PHASE",
                                        "maxElectricPower": 22170,
                                        "tariffIds": ["T2", "T1"],
                                    },
                                    {
                                        "standard": "IEC_62196_T2_COMBO",
                                        "powerType": "DC",
                                        "maxElectricPower": 400000,
                                        "tariffIds": ["T1"],
                                    },
                                ],
                            }
                        ],
                    },
                }
            ],
        }

        locations, evses = parse_locations_and_evses(feature_collection)
        self.assertEqual(len(locations), 1)
        self.assertEqual(len(evses), 1)

        loc = locations[0]
        self.assertEqual(loc.pk, ("FI", "ABC", "LOC-1"))
        self.assertAlmostEqual(loc.longitude or 0.0, 24.9384)
        self.assertAlmostEqual(loc.latitude or 0.0, 60.1699)
        self.assertNotIn("evses", loc.raw_payload["properties"])

        # Modifying an EVSE must NOT alter the parent location's content_hash.
        mutated = copy.deepcopy(feature_collection)
        mutated["features"][0]["properties"]["evses"][0]["floorLevel"] = "-2"
        locations_mutated, _ = parse_locations_and_evses(mutated)
        self.assertEqual(loc.content_hash, locations_mutated[0].content_hash)

        evse = evses[0]
        self.assertEqual(evse.evse_id, "FI*ABC*E001")
        self.assertIsNone(evse.physical_reference)
        self.assertEqual(evse.floor_level, "-1")
        self.assertEqual(evse.max_power_kw, Decimal("400.00"))
        self.assertEqual(evse.power_types, ["AC_3_PHASE", "DC"])
        self.assertEqual(evse.connector_standards, ["IEC_62196_T2", "IEC_62196_T2_COMBO"])
        self.assertEqual(evse.capabilities, ["CONTACTLESS_CARD_SUPPORT", "RFID_READER"])
        self.assertEqual(evse.tariff_ids, ["T1", "T2"])

    def test_parse_tariffs(self) -> None:
        payload = {
            "pagination": {},
            "modifiedAt": "2026-11-29T00:00:00Z",
            "tariffs": [
                {
                    "countryCode": "FI",
                    "partyId": "ABC",
                    "id": "T1",
                    "currency": "EUR",
                    "type": "AD_HOC_PAYMENT",
                    "taxIncluded": "YES",
                    "startDateTime": "2026-01-01T00:00:00Z",
                    "endDateTime": None,
                    "elements": [{"priceComponents": [{"type": "ENERGY", "price": 0.35}]}],
                    "lastUpdated": "2026-11-29T08:00:00Z",
                }
            ],
        }
        records = parse_tariffs(payload)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].pk, ("FI", "ABC", "T1"))
        self.assertEqual(records[0].currency, "EUR")
        self.assertEqual(records[0].tax_included, "YES")
        self.assertEqual(records[0].source_updated_at, datetime(2026, 11, 29, 8, 0, tzinfo=UTC))

    def test_parse_rest_statuses_deduplicates_keeping_latest(self) -> None:
        payload = {
            "statuses": [
                {
                    "evseId": "FI*ABC*E1",
                    "status": "AVAILABLE",
                    "lastUpdatedAt": "2026-11-29T10:00:00Z",
                    "modifiedAt": "2026-11-29T10:00:05Z",
                },
                {
                    "evseId": "FI*ABC*E1",
                    "status": "CHARGING",
                    "lastUpdatedAt": "2026-11-29T10:05:00Z",
                    "modifiedAt": "2026-11-29T10:05:02Z",
                },
            ]
        }
        events = parse_rest_statuses(payload)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].status, "CHARGING")
        self.assertEqual(events[0].source, "REST")
        self.assertEqual(events[0].api_modified_at, datetime(2026, 11, 29, 10, 5, 2, tzinfo=UTC))

    def test_parse_mqtt_status_valid_and_invalid(self) -> None:
        ev = parse_mqtt_status(
            "status-v1/FI/ABC/LOC1/FI*ABC*E001",
            b'{"status": "CHARGING", "time": "2026-11-29T12:00:00.000Z"}',
        )
        self.assertEqual(ev.evse_id, "FI*ABC*E001")
        self.assertEqual(ev.status, "CHARGING")
        self.assertEqual(ev.status_at, datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC))
        self.assertIsNone(ev.api_modified_at)
        self.assertEqual(ev.source, "MQTT")

        with self.assertRaises(ValueError):
            parse_mqtt_status("wrong-prefix/FI/ABC/LOC1/E1", '{"status":"AVAILABLE","time":"2026-11-29T12:00:00Z"}')
        with self.assertRaises(ValueError):
            parse_mqtt_status("status-v1/FI/ABC/LOC1", '{"status":"AVAILABLE","time":"2026-11-29T12:00:00Z"}')
        with self.assertRaises(ValueError):
            parse_mqtt_status("status-v1/FI/ABC/LOC1/E1", '{"status":"AVAILABLE"}')


if __name__ == "__main__":
    unittest.main()
