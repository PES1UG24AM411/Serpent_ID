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


def _trusted_ids(*hospitals):
    return {
        h["hospital_id"] if isinstance(h, dict) else str(h)
        for h in hospitals
    }


class TestHospitalRecommender(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 24, 14, 0, tzinfo=timezone.utc)
        self.fresh_ts = (self.now - timedelta(hours=6)).isoformat()
        self.stale_ts = (self.now - timedelta(days=10)).isoformat()
        self.origin = LocationResult(latitude=12.9716, longitude=77.5946, source="gps")
        self.conn = init_db(":memory:")
        self.repo = HospitalReferralRepository(self.conn)
        self.admin_actor = {"identity": "test-admin", "role": "admin"}
        self.official = self.repo.create_data_source(
            "Official Registry",
            source_type="government",
            reliability_level="official",
            admin_actor=self.admin_actor,
        )
        self.demo = self.repo.create_data_source(
            "Demo Seed",
            source_type="synthetic_demo",
            reliability_level="synthetic",
            admin_actor=self.admin_actor,
        )

    def tearDown(self):
        self.conn.close()

    def _make_hospital(self, name, lat, lon, verification_status="unavailable", source_id=None, pin="560001"):
        hospital = self.repo.create_hospital(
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
            admin_actor=self.admin_actor,
        )
        identity = self.repo.create_hospital_identity(
            hospital["hospital_id"],
            identity_status="APPROVED",
            coordinate_status=("VALID" if lat is not None and lon is not None else "UNKNOWN"),
            identity_evidence="Test fixture explicit approval",
            admin_actor=self.admin_actor,
        )
        alias_source = source_id or self.official["source_id"]
        self.repo.add_hospital_alias(
            identity["canonical_hospital_id"],
            alias_source,
            f"test:node/{hospital['hospital_id']}",
            is_primary=True,
            alias_status="APPROVED",
            evidence="Test fixture explicit alias approval",
            admin_actor=self.admin_actor,
        )
        return hospital

    def test_not_ranked_solely_by_distance_verified_beats_closer_unverified(self):
        near_unknown = self._make_hospital("Nearest Clinic", 12.9720, 77.5950, pin="560001")
        farther_verified = self._make_hospital(
            "Verified Tertiary Hospital", 12.9900, 77.6500,
            verification_status="verified", source_id=self.official["source_id"], pin="560002",
        )
        hid_v = farther_verified["hospital_id"]
        self.repo.add_contact(hid_v, "emergency", "108", verification_status="verified", last_verified_at=self.fresh_ts, admin_actor=self.admin_actor)
        self.repo.upsert_emergency_service(
            hid_v, "emergency_department", "Emergency Department",
            is_available=True, is_24x7=True, verification_status="verified", last_verified_at=self.fresh_ts,
            admin_actor=self.admin_actor,
        )
        self.repo.upsert_facility(
            hid_v, has_icu=True, icu_beds_total=10, icu_beds_available=4,
            has_ventilator=True, has_20wbct_lab=True,
            verification_status="verified", last_verified_at=self.fresh_ts,
            admin_actor=self.admin_actor,
        )
        self.repo.add_asv_stock(
            hid_v, "polyvalent", quantity_vials=20, min_threshold_vials=5,
            verification_status="verified", last_verified_at=self.fresh_ts, source_id=self.official["source_id"],
            admin_actor=self.admin_actor,
        )

        details = [
            self.repo.get_hospital_detail(near_unknown["hospital_id"], now=self.now),
            self.repo.get_hospital_detail(hid_v, now=self.now),
        ]
        routes = [
            _route(near_unknown["hospital_id"], dist_km=1.0, eta_min=4.0),
            _route(hid_v, dist_km=8.0, eta_min=18.0),
        ]
        res = recommend_hospitals(
            self.origin, details, routes=routes, now=self.now,
            trusted_hospital_ids=_trusted_ids(near_unknown, farther_verified),
        )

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
            admin_actor=self.admin_actor,
        )
        self.repo.add_asv_stock(
            h_sim["hospital_id"], "polyvalent", quantity_vials=100,
            is_synthetic=True, verification_status="simulated", source_id=self.demo["source_id"],
            admin_actor=self.admin_actor,
        )

        self.repo.upsert_emergency_service(
            h_real["hospital_id"], "emergency_department", "Emergency Department",
            is_available=True, is_24x7=True, verification_status="verified", last_verified_at=self.fresh_ts,
            admin_actor=self.admin_actor,
        )
        self.repo.add_asv_stock(
            h_real["hospital_id"], "polyvalent", quantity_vials=3, min_threshold_vials=5,
            verification_status="verified", last_verified_at=self.fresh_ts, source_id=self.official["source_id"],
            admin_actor=self.admin_actor,
        )

        details = [
            self.repo.get_hospital_detail(h_sim["hospital_id"], now=self.now),
            self.repo.get_hospital_detail(h_real["hospital_id"], now=self.now),
        ]
        routes = [
            _route(h_sim["hospital_id"], dist_km=2.0, eta_min=6.0),
            _route(h_real["hospital_id"], dist_km=4.0, eta_min=10.0),
        ]
        res = recommend_hospitals(
            self.origin, details, routes=routes, now=self.now,
            trusted_hospital_ids=_trusted_ids(h_sim, h_real),
        )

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
            admin_actor=self.admin_actor,
        )
        self.repo.add_asv_stock(
            hid, "polyvalent", quantity_vials=15, verification_status="verified",
            last_verified_at=self.stale_ts, source_id=self.official["source_id"],
            admin_actor=self.admin_actor,
        )

        res = recommend_hospitals(
            self.origin,
            [self.repo.get_hospital_detail(hid, now=self.now)],
            routes=[_route(hid, dist_km=2.0, eta_min=7.0)],
            now=self.now,
            trusted_hospital_ids=_trusted_ids(h),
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
        res = recommend_hospitals(
            self.origin, details, routes=routes, now=self.now,
            trusted_hospital_ids=_trusted_ids(h_near, h_far),
        )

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
            admin_actor=self.admin_actor,
        )

        details = [
            self.repo.get_hospital_detail(h_unreach["hospital_id"], now=self.now),
            self.repo.get_hospital_detail(h_reach["hospital_id"], now=self.now),
        ]
        routes = [
            _route(h_unreach["hospital_id"], status="unreachable"),
            _route(h_reach["hospital_id"], dist_km=3.0, eta_min=10.0),
        ]
        res = recommend_hospitals(
            self.origin, details, routes=routes, now=self.now,
            trusted_hospital_ids=_trusted_ids(h_unreach, h_reach),
        )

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
        res = recommend_hospitals(
            self.origin, details, routes=routes, now=self.now,
            trusted_hospital_ids=_trusted_ids(h_b, h_a),
        )
        self.assertEqual([r.hospital_name for r in res.recommendations], ["Alpha Hospital", "Beta Hospital"])
        self.assertEqual([r.rank for r in res.recommendations], [1, 2])

    def test_empty_hospital_list_reports_none_available(self):
        res = recommend_hospitals(self.origin, [], now=self.now, trusted_hospital_ids=set())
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
            admin_actor=self.admin_actor,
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
            trusted_hospital_ids=_trusted_ids(h_oos, h_unk),
        )
        oos_rec = next(r for r in res.recommendations if r.hospital_id == h_oos["hospital_id"])
        unk_rec = next(r for r in res.recommendations if r.hospital_id == h_unk["hospital_id"])
        self.assertEqual(oos_rec.asv_status_category, "verified_out_of_stock")
        self.assertEqual(unk_rec.asv_status_category, "unavailable")
        self.assertFalse(oos_rec.is_confirmed_suitable)
        self.assertFalse(unk_rec.is_confirmed_suitable)
        self.assertEqual(unk_rec.score.asv_stock, 0.0)
        self.assertTrue(any("OUT OF STOCK" in w for w in oos_rec.warnings))

    def test_osm_discovered_hospital_remains_excluded_until_identity_approval(self):
        osm_source = self.repo.create_data_source(
            "OSM Test Source", source_type="community_verified", reliability_level="community",
            admin_actor=self.admin_actor,
        )
        discovered = self.repo.create_hospital(
            "OSM Discovered Pending Hospital", "Karnataka",
            district="Bengaluru Urban", pincode="560072",
            latitude=12.978, longitude=77.602,
            verification_status="unavailable",
            source_id=osm_source["source_id"], external_id="osm:node/99999",
            admin_actor=self.admin_actor,
        )
        res = recommend_from_repository(
            self.repo, self.origin, radius_km=15.0,
            fetch_routes=False, now=self.now,
        )
        self.assertNotIn(discovered["hospital_id"], [r.hospital_id for r in res.recommendations])

    def test_pending_or_unmatched_identity_is_excluded_from_repository_recommendations(self):
        pending = self.repo.create_hospital(
            "Pending Identity Hospital", "Karnataka",
            district="Bengaluru Urban", pincode="560070",
            latitude=12.978, longitude=77.602,
            admin_actor=self.admin_actor,
        )
        approved = self._make_hospital("Approved Identity Hospital", 12.979, 77.603, pin="560071")

        res = recommend_from_repository(
            self.repo, self.origin, radius_km=15.0,
            fetch_routes=False, now=self.now,
        )
        ids = [rec.hospital_id for rec in res.recommendations]
        self.assertNotIn(pending["hospital_id"], ids)
        self.assertIn(approved["hospital_id"], ids)

    def test_coordinate_less_and_invalid_hospitals_are_excluded_from_recommendations(self):
        missing = self._make_hospital("Missing Both", None, None, pin="560050")
        valid = self._make_hospital("Valid Hospital", 12.9780, 77.6020, pin="560055")

        details = [
            self.repo.get_hospital_detail(missing["hospital_id"], now=self.now),
            {"hospital": {"hospital_id": "LAT-ONLY", "name": "Latitude Only", "latitude": 12.975, "longitude": None}},
            {"hospital": {"hospital_id": "LON-ONLY", "name": "Longitude Only", "latitude": None, "longitude": 77.600}},
            {"hospital": {"hospital_id": "NAN-LAT", "name": "NaN Latitude", "latitude": float("nan"), "longitude": 77.600}},
            {"hospital": {"hospital_id": "INF-LON", "name": "Infinite Longitude", "latitude": 12.975, "longitude": float("inf")}},
            {"hospital": {"hospital_id": "LAT-RANGE", "name": "Latitude Range", "latitude": 91.0, "longitude": 77.600}},
            {"hospital": {"hospital_id": "LON-RANGE", "name": "Longitude Range", "latitude": 12.975, "longitude": 181.0}},
            self.repo.get_hospital_detail(valid["hospital_id"], now=self.now),
        ]

        session = MagicMock()
        res = recommend_from_repository(
            self.repo,
            self.origin,
            radius_km=15.0,
            fetch_routes=False,
            session=session,
            now=self.now,
        )

        ids = [rec.hospital_id for rec in res.recommendations]
        self.assertIn(valid["hospital_id"], ids)
        self.assertNotIn(missing["hospital_id"], ids)
        for invalid_id in ("LAT-ONLY", "LON-ONLY", "NAN-LAT", "INF-LON", "LAT-RANGE", "LON-RANGE"):
            self.assertNotIn(invalid_id, ids)
        for rec in res.recommendations:
            lat, lon = rec.hospital.get("latitude"), rec.hospital.get("longitude")
            self.assertIsNotNone(lat)
            self.assertIsNotNone(lon)
            self.assertIsNone(rec.route)
            self.assertGreaterEqual(rec.straight_line_distance_km, 0.0)
        session.get.assert_not_called()

    def test_pending_rejected_and_unmatched_direct_ids_fail_closed(self):
        pending = self._make_hospital("Pending Direct", 12.978, 77.602, pin="560056")
        rejected = self._make_hospital("Rejected Direct", 12.979, 77.603, pin="560057")
        unmatched = self.repo.create_hospital(
            "Unmatched Direct", "Karnataka", district="Bengaluru Urban", pincode="560058",
            latitude=12.980, longitude=77.604, admin_actor=self.admin_actor,
        )

        pending_identity = self.conn.execute(
            "SELECT * FROM hospital_identity_records WHERE primary_hospital_id = ?",
            (pending["hospital_id"],),
        ).fetchone()
        pending_identity = dict(pending_identity)
        rejected_identity = self.conn.execute(
            "SELECT * FROM hospital_identity_records WHERE primary_hospital_id = ?",
            (rejected["hospital_id"],),
        ).fetchone()
        rejected_identity = dict(rejected_identity)
        self.repo.decide_hospital_identity(
            pending_identity["canonical_hospital_id"], "PENDING",
            evidence="Explicit test pending", admin_actor=self.admin_actor,
        )
        self.repo.decide_hospital_identity(
            rejected_identity["canonical_hospital_id"], "REJECTED",
            evidence="Explicit test rejection", admin_actor=self.admin_actor,
        )

        details = [
            self.repo.get_hospital_detail(pending["hospital_id"], now=self.now),
            self.repo.get_hospital_detail(rejected["hospital_id"], now=self.now),
            self.repo.get_hospital_detail(unmatched["hospital_id"], now=self.now),
        ]
        res = recommend_hospitals(
            self.origin,
            details,
            routes=[
                _route(pending["hospital_id"], dist_km=1.0, eta_min=4.0),
                _route(rejected["hospital_id"], dist_km=1.0, eta_min=4.0),
                _route(unmatched["hospital_id"], dist_km=1.0, eta_min=4.0),
            ],
            now=self.now,
            trusted_hospital_ids=set(),
        )
        self.assertEqual(res.recommendations, [])
        pending_after = dict(self.conn.execute(
            "SELECT * FROM hospital_identity_records WHERE primary_hospital_id = ?",
            (pending["hospital_id"],),
        ).fetchone())
        self.assertEqual(pending_after["identity_status"], "PENDING")

    def test_direct_recommendation_without_trusted_ids_fails_closed(self):
        hospital = self._make_hospital("Untrusted Direct Hospital", 12.978, 77.602, pin="560059")
        detail = self.repo.get_hospital_detail(hospital["hospital_id"], now=self.now)

        res = recommend_hospitals(
            self.origin,
            [detail],
            routes=[_route(hospital["hospital_id"], dist_km=1.8, eta_min=6.0)],
            now=self.now,
        )

        self.assertEqual(res.recommendations, [])
        self.assertEqual(res.confirmation_status, "none_available")
        self.assertFalse(res.has_confirmed_suitable_hospital)

    def test_direct_recommendation_rejects_mixture_and_never_fabricates_route_values(self):
        valid = self._make_hospital("Valid Direct", 12.9780, 77.6020, pin="560060")
        details = [
            self.repo.get_hospital_detail(valid["hospital_id"], now=self.now),
            {"hospital": {"hospital_id": "MISSING-DIRECT", "name": "Missing Direct", "latitude": None, "longitude": None}},
            {"hospital": {"hospital_id": "PARTIAL-DIRECT", "name": "Partial Direct", "latitude": 12.975, "longitude": None}},
            {"hospital": {"hospital_id": "NAN-DIRECT", "name": "NaN Direct", "latitude": float("nan"), "longitude": 77.600}},
            {"hospital": {"hospital_id": "INF-DIRECT", "name": "Infinite Direct", "latitude": 12.975, "longitude": float("inf")}},
            {"hospital": {"hospital_id": "RANGE-DIRECT", "name": "Range Direct", "latitude": 91.0, "longitude": 77.600}},
        ]
        routes = [_route(valid["hospital_id"], dist_km=1.8, eta_min=6.0)]

        res = recommend_hospitals(
            self.origin, details, routes=routes, now=self.now,
            trusted_hospital_ids=_trusted_ids(valid),
        )

        self.assertEqual([rec.hospital_id for rec in res.recommendations], [valid["hospital_id"]])
        rec = res.recommendations[0]
        self.assertEqual(rec.route.status, "ok")
        self.assertAlmostEqual(rec.route.driving_distance_km, 1.8)
        self.assertEqual(rec.route.eta_minutes, 6.0)

    def test_recommend_from_repository_uses_mocked_osrm(self):
        h = self._make_hospital("Repo Hospital", 12.9780, 77.6020)
        self.repo.upsert_emergency_service(
            h["hospital_id"], "emergency_department", "Emergency Department",
            is_available=True, is_24x7=True, verification_status="verified", last_verified_at=self.fresh_ts,
            admin_actor=self.admin_actor,
        )
        self.repo.add_asv_stock(
            h["hospital_id"], "polyvalent", quantity_vials=12,
            verification_status="verified", last_verified_at=self.fresh_ts, source_id=self.official["source_id"],
            admin_actor=self.admin_actor,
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
        self._make_hospital("Unrouted Repo Hospital", 12.9780, 77.6020)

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

    def test_recommend_from_repository_uses_bbox_and_batch_loading(self):
        # Two nearby Bengaluru hospitals (inside 15 km), one far away in Delhi (~1740 km)
        h_near_real = self._make_hospital(
            "Nearby Verified Hospital", 12.9800, 77.6000,
            verification_status="verified", source_id=self.official["source_id"], pin="560050",
        )
        h_near_demo = self._make_hospital(
            "Nearby Demo Hospital", 12.9740, 77.5960,
            verification_status="unavailable", pin="560051",
        )
        self.repo.create_hospital(
            "Far Delhi Hospital",
            "Delhi",
            city="New Delhi",
            district="Central Delhi",
            pincode="110001",
            latitude=28.6139,
            longitude=77.2090,
            verification_status="verified",
            source_id=self.official["source_id"],
            admin_actor=self.admin_actor,
        )
        self.repo.upsert_emergency_service(
            h_near_real["hospital_id"], "emergency_department", "Emergency Department",
            is_available=True, is_24x7=True, verification_status="verified",
            last_verified_at=self.fresh_ts, admin_actor=self.admin_actor,
        )
        self.repo.add_asv_stock(
            h_near_real["hospital_id"], "polyvalent", quantity_vials=10,
            verification_status="verified", last_verified_at=self.fresh_ts,
            source_id=self.official["source_id"], admin_actor=self.admin_actor,
        )
        self.repo.add_asv_stock(
            h_near_demo["hospital_id"], "polyvalent", quantity_vials=99,
            is_synthetic=True, verification_status="simulated",
            source_id=self.demo["source_id"], admin_actor=self.admin_actor,
        )

        # Fail if recommend_from_repository falls back to N+1 get_hospital_detail
        original_single = self.repo.get_hospital_detail
        self.repo.get_hospital_detail = MagicMock(side_effect=AssertionError("Unexpected N+1 call"))
        queries = []
        self.conn.set_trace_callback(queries.append)
        try:
            res = recommend_from_repository(
                self.repo,
                self.origin,
                radius_km=15.0,
                fetch_routes=False,
                now=self.now,
            )
        finally:
            self.conn.set_trace_callback(None)
            self.repo.get_hospital_detail = original_single

        self.assertEqual(len(res.recommendations), 2)
        self.assertEqual(res.recommendations[0].hospital_id, h_near_real["hospital_id"])
        self.assertTrue(res.recommendations[0].is_confirmed_suitable)
        demo_rec = next(r for r in res.recommendations if r.hospital_id == h_near_demo["hospital_id"])
        self.assertEqual(demo_rec.asv_status_category, "simulated")
        self.assertFalse(demo_rec.is_confirmed_suitable)
        self.assertTrue(any("BETWEEN" in q for q in queries))
        # 1 bbox hospital SELECT + 4 batched child SELECTs, plus canonical trust lookups.
        self.assertTrue(any("FROM hospital_identity_records" in q for q in queries))
        self.assertTrue(any("FROM hospitals WHERE is_active" in q or "FROM hospitals" in q for q in queries))
        self.assertLessEqual(len(queries), 9)

        # Negative radius returns none_available cleanly
        empty_res = recommend_from_repository(
            self.repo, self.origin, radius_km=-1.0, fetch_routes=False, now=self.now
        )
        self.assertEqual(empty_res.confirmation_status, "none_available")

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
