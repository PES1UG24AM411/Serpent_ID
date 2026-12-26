"""Tests for the SerpentID Hospital Referral System SQLite database and data layer."""

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hospital_referral import (
    DEMONSTRATION_DATA_LABEL,
    DuplicateRecordError,
    AuthorisationError,
    HospitalReferralRepository,
    NotFoundError,
    ValidationError,
    VerificationStatus,
    compute_effective_status,
    connect_db,
    generate_hospital_id,
    get_schema_version,
    init_db,
    normalize_pincode,
    normalize_state,
    run_migrations,
)


class TestDatabaseInitAndMigrations(unittest.TestCase):
    def test_file_db_enables_wal_fk_and_idempotent_migrations(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "data" / "hospital_referral.db"
            conn = init_db(db_path)
            try:
                self.assertTrue(db_path.is_file())
                journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                self.assertEqual(journal.lower(), "wal")
                fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
                self.assertEqual(fk, 1)
                self.assertEqual(get_schema_version(conn), 2)

                # Re-running migrations is a safe no-op
                newly_applied = run_migrations(conn)
                self.assertEqual(newly_applied, [])
                self.assertEqual(get_schema_version(conn), 2)
            finally:
                conn.close()

    def test_incremental_custom_migration_applies_once(self):
        conn = connect_db(":memory:")
        try:
            self.assertEqual(get_schema_version(conn), 0)
            self.assertEqual(run_migrations(conn), [1, 2])
            self.assertEqual(get_schema_version(conn), 2)

            def mig_003(c):
                c.execute("CREATE TABLE custom_meta (k TEXT PRIMARY KEY, v TEXT)")

            from hospital_referral.db import MIGRATIONS

            extended = list(MIGRATIONS) + [(3, "add_custom_meta", mig_003)]
            self.assertEqual(run_migrations(conn, migrations=extended), [3])
            self.assertEqual(get_schema_version(conn), 3)
            # Second run does not re-apply
            self.assertEqual(run_migrations(conn, migrations=extended), [])
        finally:
            conn.close()


class TestValidationAndIdentifiers(unittest.TestCase):
    def test_indian_state_and_ut_normalization(self):
        self.assertEqual(normalize_state("KA"), ("Karnataka", "karnataka", "KA"))
        self.assertEqual(normalize_state("Orissa"), ("Odisha", "odisha", "OD"))
        self.assertEqual(normalize_state("NCT of Delhi"), ("Delhi", "delhi", "DL"))
        self.assertEqual(normalize_state("puducherry"), ("Puducherry", "puducherry", "PY"))
        with self.assertRaises(ValidationError):
            normalize_state("Narnia")

    def test_pincode_validation(self):
        self.assertEqual(normalize_pincode(""), "")
        self.assertEqual(normalize_pincode("560002"), "560002")
        for bad in ("5600", "5600021", "56A002"):
            with self.assertRaises(ValidationError):
                normalize_pincode(bad)

    def test_deterministic_hospital_id(self):
        id1 = generate_hospital_id("Karnataka", "Test General Hospital", "Bengaluru Urban", "560002")
        id2 = generate_hospital_id("KA", "  test   general hospital! ", "bengaluru urban", "560002")
        id3 = generate_hospital_id("KL", "Test General Hospital", "Ernakulam", "682001")
        self.assertEqual(id1, id2)
        self.assertTrue(id1.startswith("HOSP-IN-KA-"))
        self.assertTrue(id3.startswith("HOSP-IN-KL-"))
        self.assertNotEqual(id1, id3)

    def test_effective_status_freshness_semantics(self):
        now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
        fresh = (now - timedelta(hours=12)).isoformat()
        stale = (now - timedelta(hours=96)).isoformat()

        self.assertEqual(
            compute_effective_status("verified", last_verified_at=fresh, max_age_hours=72, now=now),
            "verified",
        )
        self.assertEqual(
            compute_effective_status("verified", last_verified_at=stale, max_age_hours=72, now=now),
            "outdated",
        )
        self.assertEqual(
            compute_effective_status("verified", last_verified_at=None, last_updated_at=None, now=now),
            "outdated",
        )
        self.assertEqual(compute_effective_status("simulated", last_verified_at=fresh, now=now), "simulated")
        self.assertEqual(compute_effective_status("unavailable", last_verified_at=fresh, now=now), "unavailable")
        self.assertEqual(compute_effective_status("outdated", last_verified_at=fresh, now=now), "outdated")


class TestHospitalReferralAdminAuthorisation(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.repo = HospitalReferralRepository(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_admin_actor_is_required_for_human_mutations(self):
        with self.assertRaises(AuthorisationError):
            self.repo.create_hospital(
                "Unauthorized Hospital",
                "Karnataka",
                admin_actor={"identity": "ordinary-user", "role": "user"},
            )
        with self.assertRaises(AuthorisationError):
            self.repo.create_hospital(
                "Missing Identity Hospital",
                "Karnataka",
                admin_actor={"role": "admin"},
            )

    def test_every_mutation_family_rejects_missing_and_non_admin_actors(self):
        missing = {"role": "admin"}
        ordinary = {"identity": "ordinary-user", "role": "user"}

        for call in (
            lambda actor: self.repo.create_hospital("A", "Karnataka", admin_actor=actor),
            lambda actor: self.repo.create_data_source("Source", admin_actor=actor),
        ):
            with self.assertRaises(AuthorisationError):
                call(missing)
            with self.assertRaises(AuthorisationError):
                call(ordinary)

        hospital = self.repo.create_hospital(
            "Protected Hospital", "Karnataka",
            admin_actor={"identity": "root-admin", "role": "admin"},
        )
        hid = hospital["hospital_id"]
        for call in (
            lambda actor: self.repo.update_hospital(hid, city="Bengaluru", admin_actor=actor),
            lambda actor: self.repo.add_contact(hid, "reception", "080-00000000", admin_actor=actor),
            lambda actor: self.repo.upsert_emergency_service(hid, "trauma", "Trauma", admin_actor=actor),
            lambda actor: self.repo.upsert_facility(hid, has_icu=True, admin_actor=actor),
            lambda actor: self.repo.add_asv_stock(hid, "polyvalent", admin_actor=actor),
        ):
            with self.assertRaises(AuthorisationError):
                call(missing)
            with self.assertRaises(AuthorisationError):
                call(ordinary)

    def test_admin_actor_is_audited_and_demonstration_data_is_not_real(self):
        hospital = self.repo.create_hospital(
            "Admin Test Hospital",
            "Karnataka",
            city="Bengaluru",
            district="Bengaluru Urban",
            pincode="560001",
            latitude=12.9716,
            longitude=77.5946,
            admin_actor={"identity": "district-admin", "role": "admin"},
        )
        stock = self.repo.add_asv_stock(
            hospital["hospital_id"],
            "polyvalent",
            quantity_vials=12,
            is_synthetic=True,
            verification_status="simulated",
            admin_actor={"identity": "district-admin", "role": "administrator"},
        )
        self.assertTrue(stock["is_demonstration_data"])
        self.assertEqual(stock["data_label"], DEMONSTRATION_DATA_LABEL)

        history = self.repo.list_update_history(hospital_id=hospital["hospital_id"])
        self.assertTrue(any(row["changed_by"] == "district-admin" for row in history))


class TestHospitalReferralRepository(unittest.TestCase):
    def setUp(self):
        self.conn = init_db(":memory:")
        self.repo = HospitalReferralRepository(self.conn)
        self.admin_actor = {"identity": "test-admin", "role": "admin"}
        self.demo_source = self.repo.create_data_source(
            "Local Demo Seed",
            source_type="synthetic_demo",
            reliability_level="synthetic",
            notes="Synthetic records for testing only",
            admin_actor=self.admin_actor,
        )
        self.official_source = self.repo.create_data_source(
            "State Health Registry",
            source_type="government",
            url="https://example.gov.in",
            reliability_level="official",
            admin_actor=self.admin_actor,
        )

    def tearDown(self):
        self.conn.close()

    def _create_sample_hospital(self, name="Sample District Hospital", state="Karnataka", **kwargs):
        defaults = {
            "facility_type": "district_hospital",
            "ownership": "government",
            "city": "Bengaluru",
            "district": "Bengaluru Urban",
            "pincode": "560001",
            "latitude": 12.9716,
            "longitude": 77.5946,
            "verification_status": "verified",
            "source_id": self.official_source["source_id"],
        }
        defaults.update(kwargs)
        defaults.setdefault("admin_actor", self.admin_actor)
        return self.repo.create_hospital(name, state, **defaults)

    def test_data_source_crud_and_duplicates(self):
        with self.assertRaises(DuplicateRecordError):
            self.repo.create_data_source("  state health registry  ", source_type="government", admin_actor=self.admin_actor)

        updated = self.repo.update_data_source(
            self.official_source["source_id"], notes="Verified directory", admin_actor=self.admin_actor
        )
        self.assertEqual(updated["notes"], "Verified directory")
        self.assertEqual(len(self.repo.list_data_sources()), 2)

        temp_src = self.repo.create_data_source("Temporary Source", admin_actor=self.admin_actor)
        self.repo.delete_data_source(temp_src["source_id"], admin_actor=self.admin_actor)
        with self.assertRaises(NotFoundError):
            self.repo.get_data_source(temp_src["source_id"])

    def test_hospital_crud_duplicate_and_pan_india_filtering(self):
        h_ka = self._create_sample_hospital()
        h_kl = self._create_sample_hospital(
            name="Coastal Medical College",
            state="Kerala",
            city="Kochi",
            district="Ernakulam",
            pincode="682001",
            latitude=9.9312,
            longitude=76.2673,
            facility_type="government_medical_college",
            verification_status="unavailable",
        )
        h_as = self._create_sample_hospital(
            name="Brahmaputra Referral Centre",
            state="Assam",
            city="Guwahati",
            district="Kamrup Metropolitan",
            pincode="781001",
            latitude=26.1445,
            longitude=91.7362,
            verification_status="simulated",
            source_id=self.demo_source["source_id"],
            admin_actor=self.admin_actor,
        )
        self.assertEqual(h_as["data_label"], DEMONSTRATION_DATA_LABEL)
        self.assertTrue(h_as["is_demonstration_data"])

        # Normalized duplicate rejected
        with self.assertRaises(DuplicateRecordError):
            self._create_sample_hospital(name="  sample district  hospital! ", state="KA")

        # Duplicate explicit hospital_id rejected
        with self.assertRaises(DuplicateRecordError):
            self._create_sample_hospital(
                name="Different Name", state="Tamil Nadu", hospital_id=h_ka["hospital_id"]
            )

        # Duplicate (source_id, external_id) rejected
        self._create_sample_hospital(
            name="External Alpha",
            state="Maharashtra",
            district="Pune",
            pincode="411001",
            external_id="EXT-101",
        )
        with self.assertRaises(DuplicateRecordError):
            self._create_sample_hospital(
                name="External Beta",
                state="Gujarat",
                district="Ahmedabad",
                pincode="380001",
                external_id="EXT-101",
            )

        # Coordinate validation
        with self.assertRaises(ValidationError):
            self._create_sample_hospital(
                name="Bad Coords", state="Goa", latitude=51.5, longitude=-0.1
            )
        with self.assertRaises(ValidationError):
            self._create_sample_hospital(name="Half Coords", state="Goa", latitude=15.5, longitude=None)

        # Filter by state, query, verification status
        self.assertEqual(len(self.repo.list_hospitals(state="KA")), 1)
        self.assertEqual(len(self.repo.list_hospitals(query="coastal")), 1)
        self.assertEqual(
            [h["hospital_id"] for h in self.repo.list_hospitals(verification_status="unavailable")],
            [h_kl["hospital_id"]],
        )

        # Update hospital
        updated = self.repo.update_hospital(h_ka["hospital_id"], city="Bangalore", changed_by="admin", admin_actor=self.admin_actor)
        self.assertEqual(updated["city"], "Bangalore")

    def test_contacts_services_and_facilities_crud(self):
        h = self._create_sample_hospital()
        hid = h["hospital_id"]

        c = self.repo.add_contact(
            hid, "emergency", "+91-80-0000-0001", label="Casualty desk", is_primary=True,
            verification_status="verified", source_id=self.official_source["source_id"], admin_actor=self.admin_actor,
        )
        # Same phone digits rejected as duplicate
        with self.assertRaises(DuplicateRecordError):
            self.repo.add_contact(hid, "emergency", "91 80 0000 0001", admin_actor=self.admin_actor)

        c_upd = self.repo.update_contact(c["contact_id"], label="24x7 Casualty", admin_actor=self.admin_actor)
        self.assertEqual(c_upd["label"], "24x7 Casualty")
        self.assertEqual(len(self.repo.list_contacts(hid)), 1)
        self.repo.delete_contact(c["contact_id"], admin_actor=self.admin_actor)
        self.assertEqual(self.repo.list_contacts(hid), [])

        svc = self.repo.upsert_emergency_service(
            hid, "Snakebite Protocol", "Snakebite Emergency Care",
            is_available=True, is_24x7=True, verification_status="verified", admin_actor=self.admin_actor,
        )
        self.assertEqual(svc["service_code"], "snakebite_protocol")
        svc_upd = self.repo.upsert_emergency_service(
            hid, "snakebite_protocol", "Snakebite Emergency Care",
            is_available=True, is_24x7=False, verification_status="outdated", admin_actor=self.admin_actor,
        )
        self.assertEqual(svc_upd["is_24x7"], 0)
        self.assertEqual(svc_upd["effective_status"], "outdated")
        self.repo.delete_emergency_service(hid, "snakebite_protocol", admin_actor=self.admin_actor)
        self.assertEqual(self.repo.list_emergency_services(hid), [])

        with self.assertRaises(ValidationError):
            self.repo.upsert_facility(hid, has_icu=True, icu_beds_total=4, icu_beds_available=5, admin_actor=self.admin_actor)

        fac = self.repo.upsert_facility(
            hid,
            has_icu=True,
            icu_beds_total=12,
            icu_beds_available=3,
            has_ventilator=True,
            ventilators_total=6,
            has_20wbct_lab=True,
            has_dialysis=True,
            has_blood_bank=True,
            has_ambulance=True,
            has_oxygen_supply=True,
            verification_status="verified",
            admin_actor=self.admin_actor,
        )
        self.assertEqual(fac["icu_beds_available"], 3)
        self.assertEqual(len(self.repo.list_hospitals(has_icu=True)), 1)
        self.repo.delete_facility(hid, admin_actor=self.admin_actor)
        self.assertIsNone(self.repo.get_facility(hid))

    def test_asv_stock_safety_labels_staleness_and_verification(self):
        h = self._create_sample_hospital()
        hid = h["hospital_id"]

        # Synthetic stock is automatically labelled DEMONSTRATION DATA and cannot be verified
        syn = self.repo.add_asv_stock(
            hid,
            "polyvalent",
            manufacturer="Demo Corp",
            batch_number="DEMO-001",
            quantity_vials=10,
            min_threshold_vials=5,
            is_synthetic=True,
            verification_status="simulated",
            source_id=self.demo_source["source_id"],
            admin_actor=self.admin_actor,
        )
        self.assertEqual(syn["data_label"], DEMONSTRATION_DATA_LABEL)
        self.assertTrue(syn["is_demonstration_data"])
        self.assertEqual(syn["availability_status"], "in_stock")

        with self.assertRaises(ValidationError):
            self.repo.add_asv_stock(
                hid, "polyvalent", batch_number="BAD-1",
                is_synthetic=True, verification_status="verified",
                admin_actor=self.admin_actor,
            )
        with self.assertRaises(ValidationError):
            self.repo.add_asv_stock(
                hid, "polyvalent", batch_number="BAD-2",
                is_synthetic=True, verification_status="simulated", data_label="REAL",
                admin_actor=self.admin_actor,
            )
        with self.assertRaises(ValidationError):
            self.repo.verify_asv_stock(syn["stock_id"], verified_by="reviewer", admin_actor=self.admin_actor)

        # Database CHECK constraints also reject misleading synthetic inserts directly
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                """
                INSERT INTO asv_stock_records (
                    hospital_id, asv_type, manufacturer, batch_number,
                    is_synthetic, verification_status, data_label, last_updated_at
                ) VALUES (?, 'polyvalent', 'X', 'RAW-BAD', 1, 'verified', '', '2026-12-24T00:00:00+00:00')
                """,
                (hid,),
            )

        # Real record: stale timestamp surfaces as effective_status='outdated'
        old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).replace(microsecond=0).isoformat()
        real = self.repo.add_asv_stock(
            hid,
            "polyvalent",
            manufacturer="Verified Pharma",
            batch_number="BATCH-99",
            quantity_vials=4,
            min_threshold_vials=5,
            verification_status="verified",
            last_verified_at=old_ts,
            source_id=self.official_source["source_id"],
            admin_actor=self.admin_actor,
        )
        self.assertEqual(real["availability_status"], "low_stock")
        fetched = self.repo.get_asv_stock(real["stock_id"])
        self.assertEqual(fetched["effective_status"], VerificationStatus.OUTDATED.value)

        # Filtering excludes synthetic and outdated records when requested
        self.assertEqual(len(self.repo.list_asv_stock(hospital_id=hid, include_synthetic=False)), 1)
        self.assertEqual(
            self.repo.list_asv_stock(hospital_id=hid, include_synthetic=False, include_outdated=False),
            [],
        )

        # Verify refreshes timestamp & status
        reverified = self.repo.verify_asv_stock(
            real["stock_id"], verified_by="district_officer", quantity_vials=0, admin_actor=self.admin_actor
        )
        self.assertEqual(reverified["effective_status"], "verified")
        self.assertEqual(reverified["availability_status"], "out_of_stock")
        self.assertEqual(reverified["verified_by"], "test-admin")

        # Duplicate batch rejected
        with self.assertRaises(DuplicateRecordError):
            self.repo.add_asv_stock(
                hid, "polyvalent", manufacturer="Verified Pharma", batch_number="BATCH-99", admin_actor=self.admin_actor
            )

        # Hospital filter reflects ASV stock presence (out_of_stock excluded, demo in_stock present)
        self.assertEqual(len(self.repo.list_hospitals(has_asv_stock=True)), 1)
        self.repo.delete_asv_stock(syn["stock_id"], admin_actor=self.admin_actor)
        self.assertEqual(len(self.repo.list_hospitals(has_asv_stock=True)), 0)

    def test_hospital_detail_cascade_delete_and_audit_history(self):
        h = self._create_sample_hospital()
        hid = h["hospital_id"]
        self.repo.add_contact(hid, "emergency", "108", verification_status="verified", admin_actor=self.admin_actor)
        self.repo.upsert_emergency_service(hid, "trauma", "Trauma Care", is_available=True, admin_actor=self.admin_actor)
        self.repo.upsert_facility(hid, has_icu=True, icu_beds_total=8, icu_beds_available=2, admin_actor=self.admin_actor)
        self.repo.add_asv_stock(hid, "polyvalent", is_synthetic=True, verification_status="simulated", admin_actor=self.admin_actor)

        detail = self.repo.get_hospital_detail(hid)
        self.assertEqual(len(detail["contacts"]), 1)
        self.assertEqual(len(detail["emergency_services"]), 1)
        self.assertIsNotNone(detail["facility"])
        self.assertEqual(len(detail["asv_stock"]), 1)

        self.repo.delete_hospital(hid, changed_by="moderator", admin_actor=self.admin_actor)
        with self.assertRaises(NotFoundError):
            self.repo.get_hospital(hid)

        # Child records cascaded away
        self.assertEqual(self.repo.list_contacts(hid), [])
        self.assertEqual(self.repo.list_emergency_services(hid), [])
        self.assertIsNone(self.repo.get_facility(hid))
        self.assertEqual(self.repo.list_asv_stock(hospital_id=hid), [])

        # Update history retains create + child creates + delete audit record
        history = self.repo.list_update_history(hospital_id=hid)
        actions = {row["action"] for row in history}
        self.assertIn("create", actions)
        self.assertIn("delete", actions)
        self.assertTrue(any(row["entity_type"] == "hospital" and row["action"] == "delete" for row in history))


if __name__ == "__main__":
    unittest.main()
