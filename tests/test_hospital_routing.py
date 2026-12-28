"""Mocked unit and integration tests for OSRM routing, caching, and multi-destination support."""

import ast
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import requests

from hospital_referral import (
    LocationResult,
    format_eta_estimate,
    init_db,
    purge_expired_routes,
    route_hospitals,
    route_to_hospital,
)

ROOT = Path(__file__).resolve().parent.parent


def _mock_response(status_code=200, json_data=None):
    resp = MagicMock()
    resp.status_code = status_code
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
    else:
        resp.raise_for_status.return_value = None
    if isinstance(json_data, Exception):
        resp.json.side_effect = json_data
    else:
        resp.json.return_value = json_data
    return resp


def _sample_route_payload(distance=5420.5, duration=840.0, with_geometry=True):
    route = {"distance": distance, "duration": duration}
    if with_geometry:
        route["geometry"] = {
            "type": "LineString",
            "coordinates": [[77.5946, 12.9716], [77.6000, 12.9750], [77.6100, 12.9800]],
        }
    return {"code": "Ok", "routes": [route]}


class TestSingleRouteAndValidation(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.origin = LocationResult(latitude=12.9716, longitude=77.5946, source="gps")
        self.hospital = {"hospital_id": "HOSP-IN-KA-001", "latitude": 12.9800, "longitude": 77.6100}

    def tearDown(self):
        self.conn.close()

    def test_format_eta_estimate_labels_estimate(self):
        self.assertEqual(format_eta_estimate(None), "Unavailable")
        self.assertEqual(format_eta_estimate(-5), "Unavailable")
        self.assertIn("estimated", format_eta_estimate(840).lower())
        self.assertIn("not guaranteed", format_eta_estimate(840).lower())
        self.assertIn("1 hr", format_eta_estimate(3600))
        self.assertIn("1 hr 15 min", format_eta_estimate(4500))

    def test_successful_route_returns_distance_eta_and_geometry(self):
        session = MagicMock()
        session.get.return_value = _mock_response(200, _sample_route_payload())

        res = route_to_hospital(
            self.origin, self.hospital, conn=self.conn, include_geometry=True, session=session
        )
        self.assertEqual(res.status, "ok")
        self.assertAlmostEqual(res.driving_distance_km, 5.42)
        self.assertAlmostEqual(res.eta_minutes, 14.0)
        self.assertTrue(res.eta_is_estimate)
        self.assertIn("estimated", res.eta_label.lower())
        self.assertIsNotNone(res.geometry)
        self.assertEqual(res.geometry["type"], "LineString")
        self.assertEqual(len(res.geometry["coordinates"]), 3)
        self.assertFalse(res.from_cache)

        # JSON-serializable payload ready for mapping / ranking
        as_dict = res.to_dict()
        self.assertEqual(as_dict["hospital_id"], "HOSP-IN-KA-001")
        self.assertEqual(as_dict["geometry"]["type"], "LineString")

    def test_accepts_hospital_detail_wrapper_and_tuple_origin(self):
        session = MagicMock()
        session.get.return_value = _mock_response(200, _sample_route_payload(distance=2500.0, duration=300.0))
        detail = {"hospital": self.hospital, "contacts": [], "asv_stock": []}

        res = route_to_hospital((12.9716, 77.5946), detail, session=session)
        self.assertEqual(res.status, "ok")
        self.assertAlmostEqual(res.driving_distance_km, 2.5)
        self.assertAlmostEqual(res.eta_minutes, 5.0)

    def test_invalid_origin_and_destination_coordinates_never_call_api(self):
        session = MagicMock()
        bad_origin = route_to_hospital((51.5, -0.1), self.hospital, session=session)
        self.assertEqual(bad_origin.status, "invalid_coordinates")
        self.assertIsNone(bad_origin.driving_distance_km)
        self.assertIsNone(bad_origin.eta_minutes)

        bad_dest = route_to_hospital(
            self.origin, {"hospital_id": "H-BAD", "latitude": None, "longitude": 77.6}, session=session
        )
        self.assertEqual(bad_dest.status, "invalid_coordinates")
        self.assertIsNone(bad_dest.driving_distance_km)
        self.assertIsNone(bad_dest.eta_minutes)

        nan_dest = route_to_hospital(
            self.origin, {"hospital_id": "H-NAN", "latitude": "nan", "longitude": 77.6}, session=session
        )
        self.assertEqual(nan_dest.status, "invalid_coordinates")
        session.get.assert_not_called()

    def test_partial_nan_infinite_and_global_range_destinations_never_call_api(self):
        session = MagicMock()
        hospitals = [
            {"hospital_id": "H-LAT", "latitude": 12.975, "longitude": None},
            {"hospital_id": "H-LON", "latitude": None, "longitude": 77.600},
            {"hospital_id": "H-NAN", "latitude": float("nan"), "longitude": 77.600},
            {"hospital_id": "H-INF", "latitude": 12.975, "longitude": float("inf")},
            {"hospital_id": "H-LAT-RANGE", "latitude": 91.0, "longitude": 77.600},
            {"hospital_id": "H-LON-RANGE", "latitude": 12.975, "longitude": 181.0},
        ]

        results = route_hospitals(self.origin, hospitals, conn=None, session=session)

        session.get.assert_not_called()
        self.assertEqual(len(results), len(hospitals))
        for result in results:
            self.assertEqual(result.status, "invalid_coordinates")
            self.assertIsNone(result.driving_distance_km)
            self.assertIsNone(result.driving_distance_meters)
            self.assertIsNone(result.eta_minutes)

    def test_unreachable_timeout_http_and_malformed_never_invent_values(self):
        session = MagicMock()

        # Unreachable
        session.get.return_value = _mock_response(200, {"code": "NoRoute", "routes": []})
        r = route_to_hospital(self.origin, self.hospital, conn=self.conn, session=session)
        self.assertEqual(r.status, "unreachable")
        self.assertIsNone(r.driving_distance_km)
        self.assertIsNone(r.eta_minutes)
        self.assertEqual(r.eta_label, "Unavailable")

        # Timeout (use uncached conn=None or fresh hospital coords)
        h2 = {"hospital_id": "H2", "latitude": 12.99, "longitude": 77.62}
        session.get.side_effect = requests.Timeout("boom")
        r = route_to_hospital(self.origin, h2, conn=self.conn, session=session)
        self.assertEqual(r.status, "timeout")
        self.assertIsNone(r.driving_distance_km)
        self.assertIsNone(r.eta_minutes)

        # HTTP 503
        session.get.side_effect = None
        session.get.return_value = _mock_response(503)
        r = route_to_hospital(self.origin, h2, conn=self.conn, session=session)
        self.assertEqual(r.status, "error")
        self.assertIsNone(r.eta_minutes)

        # HTTP 429 rate limit
        session.get.return_value = _mock_response(429)
        r = route_to_hospital(self.origin, h2, conn=self.conn, session=session)
        self.assertEqual(r.status, "error")

        # Malformed JSON / missing routes / negative distance
        for bad_json in (
            ValueError("not json"),
            ["unexpected-list"],
            {"code": "Ok", "routes": []},
            {"code": "Ok", "routes": [{"distance": -10, "duration": 100}]},
            {"code": "Ok", "routes": [{"distance": "bad", "duration": 100}]},
        ):
            session.get.return_value = _mock_response(200, bad_json)
            r = route_to_hospital(self.origin, h2, conn=self.conn, session=session)
            self.assertEqual(r.status, "error")
            self.assertIsNone(r.driving_distance_km)
            self.assertIsNone(r.eta_minutes)
            self.assertIsNone(r.geometry)

        # Transient failures must NOT be cached
        count = self.conn.execute(
            "SELECT COUNT(*) FROM route_cache WHERE hospital_id = 'H2'"
        ).fetchone()[0]
        self.assertEqual(count, 0)


class TestRouteCaching(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.origin = (12.9716, 77.5946)
        self.hospital = {"hospital_id": "H-CACHE", "latitude": 12.98, "longitude": 77.61}

    def tearDown(self):
        self.conn.close()

    def test_cache_hit_reuse_expiry_and_purge(self):
        t0 = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
        session = MagicMock()
        session.get.return_value = _mock_response(200, _sample_route_payload())

        # First call hits API and stores with geometry
        r1 = route_to_hospital(
            self.origin, self.hospital, conn=self.conn, include_geometry=True,
            ttl_seconds=600, session=session, now=t0,
        )
        self.assertFalse(r1.from_cache)
        self.assertEqual(session.get.call_count, 1)

        # Second call before expiry hits cache (no API call)
        r2 = route_to_hospital(
            self.origin, self.hospital, conn=self.conn, include_geometry=True,
            ttl_seconds=600, session=session, now=t0 + timedelta(seconds=300),
        )
        self.assertTrue(r2.from_cache)
        self.assertEqual(r2.driving_distance_km, r1.driving_distance_km)
        self.assertIsNotNone(r2.geometry)
        self.assertEqual(session.get.call_count, 1)

        # include_geometry=False reuses cached geometry-bearing route
        r3 = route_to_hospital(
            self.origin, self.hospital, conn=self.conn, include_geometry=False,
            ttl_seconds=600, session=session, now=t0 + timedelta(seconds=301),
        )
        self.assertTrue(r3.from_cache)
        self.assertEqual(session.get.call_count, 1)

        # After expiry, fetches fresh route
        r4 = route_to_hospital(
            self.origin, self.hospital, conn=self.conn, include_geometry=True,
            ttl_seconds=600, session=session, now=t0 + timedelta(seconds=601),
        )
        self.assertFalse(r4.from_cache)
        self.assertEqual(session.get.call_count, 2)

        # Purge removes expired rows
        removed = purge_expired_routes(self.conn, now=t0 + timedelta(hours=2))
        self.assertEqual(removed, 1)

    def test_unreachable_route_is_cached_briefly(self):
        t0 = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
        session = MagicMock()
        session.get.return_value = _mock_response(200, {"code": "NoRoute", "routes": []})

        r1 = route_to_hospital(
            self.origin, self.hospital, conn=self.conn, unreachable_ttl_seconds=120,
            session=session, now=t0,
        )
        self.assertEqual(r1.status, "unreachable")
        self.assertFalse(r1.from_cache)

        r2 = route_to_hospital(
            self.origin, self.hospital, conn=self.conn, unreachable_ttl_seconds=120,
            session=session, now=t0 + timedelta(seconds=60),
        )
        self.assertEqual(r2.status, "unreachable")
        self.assertTrue(r2.from_cache)
        self.assertEqual(session.get.call_count, 1)


class TestMultiHospitalTableRouting(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.origin = LocationResult(latitude=12.9716, longitude=77.5946, source="gps")

    def tearDown(self):
        self.conn.close()

    def test_table_routing_batches_multiple_destinations_and_handles_partial_unreachable(self):
        hospitals = [
            {"hospital_id": "H1", "latitude": 12.975, "longitude": 77.600},
            {"hospital_id": "H2", "latitude": 12.990, "longitude": 77.620},
            {"hospital_id": "H_INVALID", "latitude": None, "longitude": 77.600},
            {"hospital_id": "H3", "latitude": 12.960, "longitude": 77.580},
        ]
        session = MagicMock()
        session.get.return_value = _mock_response(
            200,
            {
                "code": "Ok",
                "distances": [[2100.0, None, 1200.0]],
                "durations": [[420.0, None, 240.0]],
            },
        )

        results = route_hospitals(self.origin, hospitals, conn=self.conn, session=session)
        # Single OSRM table call for all 3 valid destinations!
        self.assertEqual(session.get.call_count, 1)
        self.assertIn("/table/v1/driving/", session.get.call_args.args[0])
        self.assertEqual([r.hospital_id for r in results], ["H1", "H2", "H_INVALID", "H3"])

        self.assertEqual(results[0].status, "ok")
        self.assertAlmostEqual(results[0].driving_distance_km, 2.1)
        self.assertAlmostEqual(results[0].eta_minutes, 7.0)

        self.assertEqual(results[1].status, "unreachable")
        self.assertIsNone(results[1].driving_distance_km)
        self.assertIsNone(results[1].eta_minutes)

        self.assertEqual(results[2].status, "invalid_coordinates")
        self.assertIsNone(results[2].eta_minutes)

        self.assertEqual(results[3].status, "ok")
        self.assertAlmostEqual(results[3].driving_distance_km, 1.2)
        self.assertAlmostEqual(results[3].eta_minutes, 4.0)

        # Calling again uses cache (zero new HTTP calls)
        results_cached = route_hospitals(self.origin, hospitals, conn=self.conn, session=session)
        self.assertEqual(session.get.call_count, 1)
        self.assertTrue(results_cached[0].from_cache)
        self.assertTrue(results_cached[1].from_cache)
        self.assertTrue(results_cached[3].from_cache)

    def test_include_geometry_limits_detailed_route_calls(self):
        hospitals = [
            {"hospital_id": "H_SLOW", "latitude": 12.990, "longitude": 77.620},
            {"hospital_id": "H_FAST", "latitude": 12.975, "longitude": 77.600},
        ]
        session = MagicMock()

        def side_effect(url, params=None, headers=None, timeout=None):
            if "/table/v1/driving/" in url:
                return _mock_response(
                    200,
                    {"code": "Ok", "distances": [[6000.0, 1500.0]], "durations": [[900.0, 240.0]]},
                )
            return _mock_response(200, _sample_route_payload(distance=1500.0, duration=240.0))

        session.get.side_effect = side_effect
        results = route_hospitals(
            self.origin,
            hospitals,
            conn=self.conn,
            include_geometry=True,
            max_geometry_routes=1,
            session=session,
        )
        # 1 table call + 1 route geometry call for fastest hospital only
        self.assertEqual(session.get.call_count, 2)
        self.assertIsNone(results[0].geometry)
        self.assertEqual(results[0].status, "ok")
        self.assertIsNotNone(results[1].geometry)
        self.assertEqual(results[1].geometry["type"], "LineString")

    def test_routing_table_failure_never_invents_values(self):
        hospitals = [
            {"hospital_id": "H1", "latitude": 12.975, "longitude": 77.600},
            {"hospital_id": "H2", "latitude": 12.990, "longitude": 77.620},
        ]
        session = MagicMock()
        session.get.return_value = _mock_response(200, {"code": "Ok", "distances": [[100.0]], "durations": [[10.0]]})
        results = route_hospitals(self.origin, hospitals, conn=self.conn, session=session)
        for r in results:
            self.assertEqual(r.status, "error")
            self.assertIsNone(r.driving_distance_km)
            self.assertIsNone(r.eta_minutes)

    def test_routing_module_is_independent_of_streamlit(self):
        src = (ROOT / "hospital_referral" / "routing.py").read_text(encoding="utf-8")
        tree = ast.parse(src, filename="routing.py")
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
        self.assertFalse(any("streamlit" in m for m in imports))


if __name__ == "__main__":
    unittest.main()
