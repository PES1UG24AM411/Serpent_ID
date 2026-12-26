"""Comprehensive unit tests for the Hospital Referral Recommendation Engine."""

import ast
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock
import requests

from hospital_referral import (
    DEMONSTRATION_DATA_LABEL,
    EMERGENCY_SAFETY_NOTICE,
    HospitalReferralRepository,
    LocationResult,
    RouteResult,
    init_db,
    recommend_from_repository,
    recommend_hospitals,
)

ROOT = Path(__file__).resolve().parent.parent


def _route(hid, status="ok", dist_km=None, eta_min=None):
    return RouteResult(
        hospital_id=hid,
        origin_lat=12.9716,
        origin_lon=77.5946,
        dest_lat=12.98,
        dest_lon=77.60,
        status=status,
        driving_distance_meters=dist_km * 1000 if dist_km is not None else None,
        driving_distance_km=dist_km,
        duration_seconds=eta_min * 60 if eta_min is not None else None,
        eta_minutes=eta_min,
        eta_label=(
            f"~{int(round(eta_min))} min (estimated, not guaranteed)"
            if status == "ok" and eta_min is not None
            else "Unavailable"
        ),
    )


class TestHospitalRecommender(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 24, 14, 0, tzinfo=timezone.utc)
        self.fresh_ts = (self.now - timedelta(hours=6)).isoformat()
        self.stale_ts = (self.now - timedelta(days=10)).isoformat()
        self.origin = LocationResult(latitude=12.9716, longitude=77.5946, source="gps")
        self.conn = init_db(":memory:")
        self.repo = HospitalReferralRepository(self.conn)
        self.official = self.repo.create_data_source(
            "Official Registry", source_type="government", reliability_level="official"
        )
        self.demo = self.repo.create_data_source(
            "Demo Seed", source_type="synthetic_demo", reliability_level="synthetic"
        )

    def tearDown(self):
        self.conn.close()

    def _make_hospital(self, name, lat, lon, verification_status="unavailable", source_id=None, pin="560001"):
        return self.repo.create_hospital(
            name,
            "Karnataka",
            city="Bengaluru",
            district="Bengaluru Urban",
            pincode=pin,
            latitude=lat,
            longitude=lon,
            verification_status=verification_status,
            source_id=source_id,
            last_verified_at=self.fresh_ts if verification_status == "verified" else None,
        )

    def test_not_ranked_solely_by_distance_verified_beats_closer_unverified(self):
        near_unknown = self._make_hospital("Nearest Clinic", 12.9720, 77.5950, pin="560001")
        farther_verified = self._make_hospital(
            "Verified Tertiary Hospital", 12.9900, 77.6500,
            verification_status="verified", source_id=self.official["source_id"], pin="560002",
        )
        hid_v = farther_verified["hospital_id"]
        self.repo.add_contact(hid_v, "emergency", "108", verification_status="verified", last_verified_at=self.fresh_ts)
        self.repo.upsert_emergency_service(
            hid_v, "emergency_department", "Emergency Department",
            is_available=True, is_24x7=True, verification_status="verified", last_verified_at=self.fresh_ts,
        )
        self.repo.upsert_facility(
            hid_v, has_icu=True, icu_beds_total=10, icu_beds_available=4,
            has_ventilator=True, has_20wbct_lab=True,
            verification_status="verified", last_verified_at=self.fresh_ts,
        )
        self.repo.add_asv_stock(
            hid_v, "polyvalent", quantity_vials=20, min_threshold_vials=5,
            verification_status="verified", last_verified_at=self.fresh_ts, source_id=self.official["source_id"],
        )

        details = [
            self.repo.get_hospital_detail(near_unknown["hospital_id"], now=self.now),
            self.repo.get_hospital_detail(hid_v, now=self.now),
        ]
        routes = [
            _route(near_unknown["hospital_id"], dist_km=1.0, eta_min=4.0),
            _route(hid_v, dist_km=8.0, eta_min=18.0),
        ]
        res = recommend_hospitals(self.origin, details, routes=routes, now=self.now)

        self.assertTrue(res.has_confirmed_suitable_hospital)
        self.assertEqual(res.confirmation_status, "confirmed_suitable")
        self.assertEqual(res.recommendations[0].hospital_id, hid_v)
        self.assertTrue(res.recommendations[0].is_confirmed_suitable)
        self.assertEqual(res.recommendations[0].asv_status_category, "verified_in_stock")
        self.assertTrue(res.recommendations[0].reasons)
        self.assertGreater(res.recommendations[0].score.total, res.recommendations[1].score.total)
        # Nearest clinic is NOT dropped and its missing data is explicitly flagged
        self.assertEqual(len(res.recommendations), 2)
        self.assertIn("ASV stock availability", res.recommendations[1].data_gaps)
        self.assertEqual(res.emergency_notice, EMERGENCY_SAFETY_NOTICE)

    def test_simulated_asv_stock_never_treated_as_real(self):
        h_sim = self._make_hospital("Demo ASV Hospital", 12.975, 77.598, pin="560003")
        h_real = self._make_hospital("Real Out-of-Stock vs Real In-Stock", 12.980, 77.605, pin="560004")

        self.repo.upsert_emergency_service(
            h_sim["hospital_id"], "emergency_department", "Emergency Department",
            is_available=True, is_24x7=True, verification_status="verified", last_verified_at=self.fresh_ts,
        )
        self.repo.add_asv_stock(
            h_sim["hospital_id"], "polyvalent", quantity_vials=100,
            is_synthetic=True, verification_status="simulated", source_id=self.demo["source_id"],
        )

        self.repo.upsert_emergency_service(
            h_real["hospital_id"], "emergency_department", "Emergency Department",
            is_available=True, is_24x7=True, verification_status="verified", last_verified_at=self.fresh_ts,
        )
        self.repo.add_asv_stock(
            h_real["hospital_id"], "polyvalent", quantity_vials=3, min_threshold_vials=5,
            verification_status="verified", last_verified_at=self.fresh_ts, source_id=self.official["source_id"],
        )

        details = [
            self.repo.get_hospital_detail(h_sim["hospital_id"], now=self.now),
            self.repo.get_hospital_detail(h_real["hospital_id"], now=self.now),
        ]
        routes = [
            _route(h_sim["hospital_id"], dist_km=2.0, eta_min=6.0),
            _route(h_real["hospital_id"], dist_km=4.0, eta_min=10.0),
        ]
        res = recommend_hospitals(self.origin, details, routes=routes, now=self.now)

        sim_rec = next(r for r in res.recommendations if r.hospital_id == h_sim["hospital_id"])
        real_rec = next(r for r in res.recommendations if r.hospital_id == h_real["hospital_id"])

        self.assertEqual(sim_rec.asv_status_category, "simulated")
        self.assertTrue(sim_rec.has_demonstration_asv)
        self.assertFalse(sim_rec.is_confirmed_suitable)
        self.assertEqual(sim_rec.score.asv_stock, 0.0)
        self.assertEqual(sim_rec.score.asv_verification, 0.0)
        self.assertTrue(any(DEMONSTRATION_DATA_LABEL in w for w in sim_rec.warnings))

        self.assertEqual(real_rec.asv_status_category, "verified_low_stock")
        self.assertTrue(real_rec.is_confirmed_suitable)
        self.assertEqual(res.recommendations[0].hospital_id, h_real["hospital_id"])

    def test_outdated_verified_stock_penalized_and_not_confirmed_suitable(self):
        h = self._make_hospital("Stale Record Hospital", 12.975, 77.600)
        hid = h["hospital_id"]
        self.repo.upsert_emergency_service(
            hid, "emergency_department", "Emergency Department",
            is_available=True, is_24x7=True, verification_status="verified", last_verified_at=self.fresh_ts,
        )
        self.repo.add_asv_stock(
            hid, "polyvalent", quantity_vials=15, verification_status="verified",
            last_verified_at=self.stale_ts, source_id=self.official["source_id"],
        )

        res = recommend_hospitals(
            self.origin,
            [self.repo.get_hospital_detail(hid, now=self.now)],
            routes=[_route(hid, dist_km=2.0, eta_min=7.0)],
            now=self.now,
        )
        rec = res.recommendations[0]
        self.assertEqual(rec.asv_status_category, "outdated")
        self.assertFalse(rec.is_confirmed_suitable)
        self.assertFalse(res.has_confirmed_suitable_hospital)
        self.assertEqual(res.confirmation_status, "fallback_unconfirmed")
        self.assertTrue(any("outdated" in w.lower() for w in rec.warnings))

    def test_failed_osrm_route_uses_straight_line_fallback_without_inventing_eta(self):
        h_near = self._make_hospital("Near Hospital", 12.9730, 77.5960, pin="560010")
        h_far = self._make_hospital("Far Hospital", 13.0500, 77.7000, pin="560011")

        details = [
            self.repo.get_hospital_detail(h_far["hospital_id"], now=self.now),
            self.repo.get_hospital_detail(h_near["hospital_id"], now=self.now),
        ]
        routes = [
            _route(h_far["hospital_id"], status="timeout"),
            _route(h_near["hospital_id"], status="error"),
        ]
        res = recommend_hospitals(self.origin, details, routes=routes, now=self.now)

        self.assertTrue(res.used_straight_line_fallback)
        self.assertEqual(res.recommendations[0].hospital_id, h_near["hospital_id"])
        for rec in res.recommendations:
            self.assertIsNone(rec.route.driving_distance_km)
            self.assertIsNone(rec.route.eta_minutes)
            self.assertIsNotNone(rec.straight_line_distance_km)
            self.assertTrue(any("straight-line" in w.lower() for w in rec.warnings))

    def test_unreachable_hospital_not_dropped_and_fallback_prefers_reachable(self):
        h_unreach = self._make_hospital("Unreachable Island Clinic", 12.9720, 77.5950, pin="560020")
        h_reach = self._make_hospital("Reachable Emergency Hospital", 12.9800, 77.6100, pin="560021")
        self.repo.upsert_emergency_service(
            h_reach["hospital_id"], "emergency_department", "Emergency Department",
            is_available=True, verification_status="unavailable",
        )

        details = [
            self.repo.get_hospital_detail(h_unreach["hospital_id"], now=self.now),
            self.repo.get_hospital_detail(h_reach["hospital_id"], now=self.now),
        ]
        routes = [
            _route(h_unreach["hospital_id"], status="unreachable"),
            _route(h_reach["hospital_id"], dist_km=3.0, eta_min=10.0),
        ]
        res = recommend_hospitals(self.origin, details, routes=routes, now=self.now)

        self.assertEqual(len(res.recommendations), 2)
        self.assertEqual(res.confirmation_status, "fallback_unconfirmed")
        self.assertEqual(res.nearest_emergency_fallback.hospital_id, h_reach["hospital_id"])
        unreach_rec = next(r for r in res.recommendations if r.hospital_id == h_unreach["hospital_id"])
        self.assertEqual(unreach_rec.score.travel, 0.0)
        self.assertTrue(any("unreachable" in w.lower() for w in unreach_rec.warnings))

    def test_ties_break_deterministically(self):
        h_b = self._make_hospital("Beta Hospital", 12.9800, 77.6000, pin="560030")
        h_a = self._make_hospital("Alpha Hospital", 12.9800, 77.6000, pin="560031")
        details = [
            self.repo.get_hospital_detail(h_b["hospital_id"], now=self.now),
            self.repo.get_hospital_detail(h_a["hospital_id"], now=self.now),
        ]
        routes = [
            _route(h_b["hospital_id"], dist_km=3.0, eta_min=10.0),
            _route(h_a["hospital_id"], dist_km=3.0, eta_min=10.0),
        ]
        res = recommend_hospitals(self.origin, details, routes=routes, now=self.now)
        self.assertEqual([r.hospital_name for r in res.recommendations], ["Alpha Hospital", "Beta Hospital"])
        self.assertEqual([r.rank for r in res.recommendations], [1, 2])

    def test_empty_hospital_list_reports_none_available(self):
        res = recommend_hospitals(self.origin, [], now=self.now)
        self.assertEqual(res.confirmation_status, "none_available")
        self.assertFalse(res.has_confirmed_suitable_hospital)
        self.assertIsNone(res.nearest_emergency_fallback)
        self.assertEqual(res.recommendations, [])
        self.assertIn("108", res.summary)

    def test_verified_out_of_stock_vs_unknown_and_missing_data_fallback(self):
        h_oos = self._make_hospital("Out of Stock Hospital", 12.975, 77.600, pin="560040")
        h_unk = self._make_hospital("Unknown Stock Hospital", 12.975, 77.600, pin="560041")
        self.repo.add_asv_stock(
            h_oos["hospital_id"], "polyvalent", quantity_vials=0,
            verification_status="verified", last_verified_at=self.fresh_ts, source_id=self.official["source_id"],
        )
        res = recommend_hospitals(
            self.origin,
            [
                self.repo.get_hospital_detail(h_oos["hospital_id"], now=self.now),
                self.repo.get_hospital_detail(h_unk["hospital_id"], now=self.now),
            ],
            routes=[
                _route(h_oos["hospital_id"], dist_km=2.0, eta_min=6.0),
                _route(h_unk["hospital_id"], dist_km=2.0, eta_min=6.0),
            ],
            now=self.now,
        )
        oos_rec = next(r for r in res.recommendations if r.hospital_id == h_oos["hospital_id"])
        unk_rec = next(r for r in res.recommendations if r.hospital_id == h_unk["hospital_id"])
        self.assertEqual(oos_rec.asv_status_category, "verified_out_of_stock")
        self.assertEqual(unk_rec.asv_status_category, "unavailable")
        self.assertFalse(oos_rec.is_confirmed_suitable)
        self.assertFalse(unk_rec.is_confirmed_suitable)
        self.assertEqual(unk_rec.score.asv_stock, 0.0)
        self.assertTrue(any("OUT OF STOCK" in w for w in oos_rec.warnings))

    def test_recommend_from_repository_uses_mocked_osrm(self):
        h = self._make_hospital("Repo Hospital", 12.9780, 77.6020)
        self.repo.upsert_emergency_service(
            h["hospital_id"], "emergency_department", "Emergency Department",
            is_available=True, is_24x7=True, verification_status="verified", last_verified_at=self.fresh_ts,
        )
        self.repo.add_asv_stock(
            h["hospital_id"], "polyvalent", quantity_vials=12,
            verification_status="verified", last_verified_at=self.fresh_ts, source_id=self.official["source_id"],
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "code": "Ok",
            "distances": [[1800.0]],
            "durations": [[360.0]],
        }
        session = MagicMock()
        session.get.return_value = mock_resp

        res = recommend_from_repository(
            self.repo, self.origin, radius_km=15.0, fetch_routes=True, session=session, now=self.now
        )
        self.assertTrue(res.has_confirmed_suitable_hospital)
        self.assertEqual(len(res.recommendations), 1)
        self.assertAlmostEqual(res.recommendations[0].route.driving_distance_km, 1.8)
        self.assertEqual(res.recommendations[0].to_dict()["is_confirmed_suitable"], True)

    def test_recommend_from_repository_osrm_failure_has_no_invented_eta(self):
        h = self._make_hospital("Unrouted Repo Hospital", 12.9780, 77.6020)

        mock_resp = MagicMock()
        mock_resp.status_code = 503
        mock_resp.raise_for_status.side_effect = requests.HTTPError("HTTP 503")
        session = MagicMock()
        session.get.return_value = mock_resp

        res = recommend_from_repository(
            self.repo,
            self.origin,
            radius_km=15.0,
            fetch_routes=True,
            session=session,
            now=self.now,
        )

        self.assertEqual(len(res.recommendations), 1)
        route = res.recommendations[0].route
        self.assertEqual(route.status, "error")
        self.assertIsNone(route.driving_distance_km)
        self.assertIsNone(route.eta_minutes)
        self.assertEqual(route.eta_label, "Unavailable")
        self.assertTrue(res.used_straight_line_fallback)

    def test_recommender_is_independent_of_streamlit_and_ml(self):
        src = (ROOT / "hospital_referral" / "recommender.py").read_text(encoding="utf-8")
        tree = ast.parse(src, filename="recommender.py")
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
        for forbidden in ("streamlit", "torch", "timm", "sklearn"):
            self.assertFalse(any(forbidden in m for m in imports))


if __name__ == "__main__":
    unittest.main()
