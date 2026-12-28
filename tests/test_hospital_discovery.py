"""Tests for location detection, geocoding, and OpenStreetMap hospital discovery."""

import ast
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import requests

from hospital_referral import (
    DiscoveryError,
    HospitalReferralRepository,
    OSM_SOURCE_ID,
    ValidationError,
    discover_nearby_hospitals,
    fetch_osm_hospitals,
    geocode_indian_location,
    haversine_km,
    init_db,
    parse_browser_geolocation,
    parse_manual_coordinates,
    save_discovered_hospitals,
)

ROOT = Path(__file__).resolve().parent.parent


def _mock_response(status_code=200, json_data=None, raise_exc=None):
    resp = MagicMock()
    resp.status_code = status_code
    if raise_exc is not None:
        resp.raise_for_status.side_effect = raise_exc
    elif status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
    else:
        resp.raise_for_status.return_value = None
    if isinstance(json_data, Exception):
        resp.json.side_effect = json_data
    else:
        resp.json.return_value = json_data
    return resp


class TestLocationAndGeolocation(unittest.TestCase):
    def test_haversine_distance(self):
        self.assertAlmostEqual(haversine_km(12.9716, 77.5946, 12.9716, 77.5946), 0.0, places=4)
        # Bengaluru to Mysuru ~128 km straight line
        dist = haversine_km(12.9716, 77.5946, 12.2958, 76.6394)
        self.assertTrue(120.0 < dist < 135.0, f"Unexpected distance: {dist}")

    def test_parse_manual_coordinates(self):
        loc = parse_manual_coordinates("12.9716", "77.5946")
        self.assertEqual(loc.source, "manual_coordinates")
        self.assertAlmostEqual(loc.latitude, 12.9716)
        self.assertAlmostEqual(loc.longitude, 77.5946)

        for lat, lon in (
            ("", "77.5"),
            ("abc", "77.5"),
            ("nan", "77.5"),
            ("inf", "77.5"),
            ("51.5074", "-0.1278"),  # outside India
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {(lat, lon)}"):
                parse_manual_coordinates(lat, lon)

    def test_parse_browser_geolocation_all_states(self):
        self.assertEqual(parse_browser_geolocation(None).status, "pending")
        self.assertEqual(
            parse_browser_geolocation({"error": {"code": 1, "message": "User denied"}}).status,
            "denied",
        )
        self.assertEqual(
            parse_browser_geolocation({"error": {"code": 2, "message": "No fix"}}).status,
            "unavailable",
        )
        self.assertEqual(
            parse_browser_geolocation({"error": {"code": 3, "message": "Timed out"}}).status,
            "timeout",
        )
        self.assertEqual(
            parse_browser_geolocation({"coords": {"latitude": 40.7, "longitude": -74.0}}).status,
            "invalid",
        )
        self.assertEqual(
            parse_browser_geolocation({"coords": {"latitude": "bad", "longitude": 77.0}}).status,
            "invalid",
        )
        self.assertEqual(parse_browser_geolocation("not-a-dict").status, "invalid")

        ok = parse_browser_geolocation(
            {"coords": {"latitude": 12.97, "longitude": 77.59, "accuracy": 25.5}}
        )
        self.assertEqual(ok.status, "granted")
        self.assertIsNotNone(ok.location)
        self.assertEqual(ok.location.source, "gps")
        self.assertAlmostEqual(ok.location.accuracy_meters, 25.5)


class TestGeocodingAndOverpass(unittest.TestCase):
    def test_geocode_pincode_and_city(self):
        session = MagicMock()
        session.get.return_value = _mock_response(
            200,
            [
                {
                    "lat": "12.9634",
                    "lon": "77.5855",
                    "display_name": "560002, Bengaluru, Karnataka, India",
                    "address": {
                        "postcode": "560002",
                        "city": "Bengaluru",
                        "state_district": "Bengaluru Urban",
                        "state": "Karnataka",
                    },
                }
            ],
        )
        loc = geocode_indian_location("560002", mode="pincode", session=session)
        self.assertEqual(loc.source, "manual_pincode")
        self.assertEqual(loc.state, "Karnataka")
        self.assertEqual(loc.pincode, "560002")

        with self.assertRaises(ValidationError):
            geocode_indian_location("1234", mode="pincode", session=session)

        loc_city = geocode_indian_location("Bengaluru", mode="city", session=session)
        self.assertEqual(loc_city.source, "manual_city")

    def test_geocode_handles_failures_empty_and_out_of_india(self):
        session = MagicMock()
        session.get.return_value = _mock_response(429)
        with self.assertRaises(DiscoveryError):
            geocode_indian_location("Bengaluru", session=session)

        session.get.return_value = _mock_response(200, [])
        with self.assertRaises(DiscoveryError):
            geocode_indian_location("NowhereTown", session=session)

        session.get.return_value = _mock_response(200, ValueError("bad json"))
        with self.assertRaises(DiscoveryError):
            geocode_indian_location("Bengaluru", session=session)

        session.get.side_effect = requests.Timeout("timed out")
        with self.assertRaises(DiscoveryError):
            geocode_indian_location("Bengaluru", session=session)

        session.get.side_effect = None
        session.get.return_value = _mock_response(200, [{"lat": "48.85", "lon": "2.35"}])
        with self.assertRaises(DiscoveryError):
            geocode_indian_location("Paris", session=session)

    def test_fetch_osm_hospitals_parses_nodes_ways_and_handles_missing_fields(self):
        session = MagicMock()
        session.post.return_value = _mock_response(
            200,
            {
                "elements": [
                    {
                        "type": "node",
                        "id": 101,
                        "lat": 12.9720,
                        "lon": 77.5950,
                        "tags": {
                            "name": "City Care Hospital",
                            "amenity": "hospital",
                            "addr:city": "Bengaluru",
                            "addr:state": "Karnataka",
                            "addr:postcode": "560001",
                            "phone": "+91-80-5555-0001",
                            "emergency": "yes",
                            "operator:type": "government",
                        },
                    },
                    # Duplicate OSM id should be ignored
                    {
                        "type": "node",
                        "id": 101,
                        "lat": 12.9720,
                        "lon": 77.5950,
                        "tags": {"name": "City Care Hospital"},
                    },
                    # Way uses center coords and lacks phone/emergency/state
                    {
                        "type": "way",
                        "id": 202,
                        "center": {"lat": 12.9800, "lon": 77.6000},
                        "tags": {"name": "Unnamed State Clinic", "amenity": "hospital"},
                    },
                    # Missing name should be skipped
                    {
                        "type": "node",
                        "id": 303,
                        "lat": 12.9750,
                        "lon": 77.5960,
                        "tags": {"amenity": "hospital"},
                    },
                ]
            },
        )
        items = fetch_osm_hospitals(12.9716, 77.5946, radius_km=10.0, session=session)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["external_id"], "osm:node/101")
        self.assertEqual(items[0]["ownership"], "government")
        self.assertTrue(items[0]["emergency_available"])
        self.assertEqual(items[1]["external_id"], "osm:way/202")
        self.assertEqual(items[1]["state"], "")
        self.assertEqual(items[1]["contacts"], [])
        self.assertIsNone(items[1]["emergency_available"])

        with self.assertRaises(ValidationError):
            fetch_osm_hospitals(12.9716, 77.5946, radius_km=250.0, session=session)

        session.post.return_value = _mock_response(502)
        with self.assertRaises(DiscoveryError):
            fetch_osm_hospitals(12.9716, 77.5946, radius_km=10.0, session=session)


class TestDiscoveryPersistenceAndDedup(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.repo = HospitalReferralRepository(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_save_refresh_dedup_and_no_fabrication(self):
        session = MagicMock()
        # Reverse geocode response supplies Karnataka for search origin
        session.get.return_value = _mock_response(
            200,
            {
                "display_name": "Bengaluru, Karnataka, India",
                "address": {"state": "Karnataka", "state_district": "Bengaluru Urban"},
            },
        )
        session.post.return_value = _mock_response(
            200,
            {
                "elements": [
                    {
                        "type": "node",
                        "id": 501,
                        "lat": 12.9720,
                        "lon": 77.5950,
                        "tags": {
                            "name": "District Hospital Alpha",
                            "amenity": "hospital",
                            "addr:city": "Bengaluru",
                            "addr:state": "Karnataka",
                            "addr:postcode": "560002",
                            "phone": "+91-80-1111-2222",
                            "emergency": "yes",
                        },
                    },
                    {
                        "type": "way",
                        "id": 502,
                        "center": {"lat": 12.9810, "lon": 77.6010},
                        "tags": {"name": "Minimal Info Hospital", "amenity": "hospital"},
                    },
                ]
            },
        )
        origin = parse_manual_coordinates("12.9716", "77.5946")
        res1 = discover_nearby_hospitals(self.repo, origin, radius_km=10.0, session=session)
        self.assertEqual(res1.created_count, 2)
        self.assertEqual(res1.updated_count, 0)
        self.assertEqual(len(res1.hospitals), 2)

        # Verify provenance and NO fabricated ICU/ASV/verified status
        first = res1.hospitals[0]
        self.assertEqual(first["hospital"]["source_id"], OSM_SOURCE_ID)
        self.assertEqual(first["hospital"]["external_id"], "osm:node/501")
        self.assertEqual(first["hospital"]["verification_status"], "unavailable")
        self.assertIsNone(first["facility"])
        self.assertEqual(first["asv_stock"], [])
        self.assertEqual(len(first["contacts"]), 1)
        self.assertEqual(first["contacts"][0]["verification_status"], "unavailable")
        self.assertEqual(len(first["emergency_services"]), 1)
        self.assertEqual(first["emergency_services"][0]["verification_status"], "unavailable")

        # Refreshing the exact same response creates ZERO duplicates
        res2 = discover_nearby_hospitals(self.repo, origin, radius_km=10.0, session=session)
        self.assertEqual(res2.created_count, 0)
        self.assertEqual(res2.unchanged_count, 2)
        self.assertEqual(len(self.repo.list_hospitals()), 2)

    def test_missing_state_without_fallback_skips_with_warning(self):
        raw = [
            {
                "external_id": "osm:node/999",
                "name": "Mystery State Hospital",
                "facility_type": "other",
                "ownership": "unknown",
                "address_line": "",
                "city": "",
                "district": "",
                "state": "",
                "pincode": "",
                "latitude": 12.97,
                "longitude": 77.59,
                "contacts": [],
                "emergency_available": None,
                "distance_km": 1.0,
            }
        ]
        saved, created, updated, unchanged, warnings = save_discovered_hospitals(
            self.repo, raw, fallback_state=""
        )
        self.assertEqual(saved, [])
        self.assertEqual((created, updated, unchanged), (0, 0, 0))
        self.assertEqual(len(warnings), 1)
        self.assertIn("state/UT unavailable", warnings[0])

    def test_does_not_overwrite_verified_curated_hospital(self):
        admin_actor = {"identity": "test-admin", "role": "admin"}
        official = self.repo.create_data_source(
            "Official Dept",
            source_type="government",
            reliability_level="official",
            admin_actor=admin_actor,
        )
        curated = self.repo.create_hospital(
            "Verified General Hospital",
            "Karnataka",
            district="Bengaluru Urban",
            pincode="560002",
            address_line="Verified Official Address",
            verification_status="verified",
            source_id=official["source_id"],
            admin_actor=admin_actor,
        )
        raw = [
            {
                "external_id": "osm:node/777",
                "name": "Verified General Hospital",
                "facility_type": "other",
                "ownership": "unknown",
                "address_line": "Crowdsourced Address",
                "city": "Bengaluru",
                "district": "Bengaluru Urban",
                "state": "Karnataka",
                "pincode": "560002",
                "latitude": 12.97,
                "longitude": 77.59,
                "contacts": [("reception", "+91-80-9999-0000")],
                "emergency_available": None,
                "distance_km": 0.5,
            }
        ]
        saved, created, _, _, _ = save_discovered_hospitals(self.repo, raw)
        self.assertEqual(created, 0)
        self.assertEqual(len(self.repo.list_hospitals()), 1)
        after = self.repo.get_hospital(curated["hospital_id"])
        self.assertEqual(after["verification_status"], "verified")
        self.assertEqual(after["address_line"], "Verified Official Address")
        self.assertEqual(after["source_id"], official["source_id"])
        # Still fills missing coordinates and attaches unverified OSM contact
        self.assertAlmostEqual(after["latitude"], 12.97)
        self.assertEqual(len(saved[0]["contacts"]), 1)
        self.assertEqual(saved[0]["contacts"][0]["verification_status"], "unavailable")


class TestAppIntegrationContracts(unittest.TestCase):
    def test_app_integrates_nearby_hospitals_with_explicit_gps_opt_in(self):
        src = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn('"Nearby Hospitals"', src)
        self.assertIn('if st.session_state.get("gps_requested"):', src)
        self.assertIn("discover_nearby_hospitals", src)
        self.assertIn("parse_browser_geolocation", src)
        self.assertIn("geocode_indian_location", src)
        self.assertIn("parse_manual_coordinates", src)
        self.assertIn("DEMONSTRATION_DATA_LABEL", src)
        self.assertIn("recommend_from_repository", src)
        self.assertIn("hospital_recommendation_results", src)
        self.assertIn("hospital_search_signature", src)
        self.assertIn("Estimated ETA", src)
        self.assertIn("Driving distance", src)
        self.assertIn("st.map", src)
        self.assertIn('page_labels["Admin Management"]', src)
        self.assertIn('admin_actor = st.session_state.get("hospital_admin_actor")', src)
        self.assertIn('Synthetic / demonstration data', src)
        self.assertIn('DEMONSTRATION DATA: synthetic ASV stock is never real stock.', src)
        # Ensure app.py still parses cleanly
        ast.parse(src, filename="app.py")


if __name__ == "__main__":
    unittest.main()
