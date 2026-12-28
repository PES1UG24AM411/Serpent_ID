"""Unit tests for the read-only hospital dataset dry-run importer."""

import csv
import json
import tempfile
import unittest
from pathlib import Path

from unittest.mock import patch

import openpyxl

from hospital_referral.importer import (
    HOSPITAL_MASTER_OPTIONAL_COLUMNS,
    HOSPITAL_MASTER_REQUIRED_COLUMNS,
    HEALTH_FACILITIES_REQUIRED_COLUMNS,
    SYNTHETIC_CAPABILITIES_REQUIRED_COLUMNS,
    SYNTHETIC_RESOURCES_REQUIRED_COLUMNS,
    RawFacilityRecord,
    SourceDryRunSummary,
    _AtomicCsvIssueStreamWriter,
    _ISSUE_CSV_COLUMNS,
    _validate_summary_accounting,
    audit_synthetic_sheets,
    classify_facility,
    format_markdown_report,
    iter_hospital_master_rows,
    normalize_facility_row,
    prepare_identity_mappings,
    run_dry_run,
    save_dry_run_reports,
)
from hospital_referral import HospitalReferralRepository, init_db
from hospital_referral.models import (
    DEMONSTRATION_DATA_LABEL,
    FacilityType,
    ValidationError,
    generate_hospital_id,
    normalize_hospital_name_key,
)


def _write_hospital_workbook(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Hospital Master"
    ws_m.append(list(HOSPITAL_MASTER_REQUIRED_COLUMNS) + ["facility_level_scenario"])
    rows = [
        # 1. Valid hospital with Unicode diacritic state
        ("node/101", "Government District Hospital", "Government District Hospital", "India", "Karnātaka", "Bangalore", "Bengaluru North", 12.9716, 77.5946, "hospital", "hospital", "General/district-like scenario (inferred; verify)"),
        # 2. Valid medical college with University + Hospital tag
        ("node/102", "AIIMS Demo Hospital", "AIIMS Demo Hospital", "India", "Mahārāshtra", "Nagpur", "Nagpur Urban", 21.0365, 79.0585, "university", "hospital", "Large/tertiary-like scenario (inferred; verify)"),
        # 3. Same name & location, DIFFERENT OSM ID (must NOT be auto-merged)
        ("node/103", "Government District Hospital", "Government District Hospital", "India", "Karnātaka", "Bangalore", "Bengaluru South", 12.9610, 77.5900, "hospital", None, "General/district-like scenario (inferred; verify)"),
        # 4. Exact duplicate OSM ID of node/101 (must be quarantined)
        ("node/101", "Government District Hospital", "Government District Hospital", "India", "Karnātaka", "Bangalore", "Bengaluru North", 12.9716, 77.5946, "hospital", "hospital", "General/district-like scenario (inferred; verify)"),
        # 5. Mis-tagged veterinary hospital
        ("node/104", "Govt Veterinary Hospital", "Govt Veterinary Hospital", "India", "Tamil Nādu", "Chennai", "Egmore", 13.0827, 80.2707, "hospital", None, "Small/primary-like scenario (inferred; verify)"),
        # 6. Mis-tagged dental hospital
        ("node/105", "Pranam Dental Hospital", "Pranam Dental Hospital", "India", "Gujarāt", "Ahmedabad", "City", 23.0225, 72.5714, "hospital", None, "Small/primary-like scenario (inferred; verify)"),
        # 7. Mis-tagged eye-only super speciality hospital (override must NOT keep it)
        ("node/106", "Super Speciality Eye Hospital", "Super Speciality Eye Hospital", "India", "Bihār", "Patna", "Sadar", 25.5941, 85.1376, "hospital", None, "General/district-like scenario (inferred; verify)"),
        # 8. Mis-tagged diagnostic lab
        ("node/107", "Vignesh Lab and Diagnostics", "Vignesh Lab and Diagnostics", "India", "Telangāna", "Hyderabad", "North", 17.3850, 78.4867, "hospital", None, "Small/primary-like scenario (inferred; verify)"),
        # 9. Mis-tagged AYUSH hospital
        ("node/108", "Government Ayurvedic Hospital", "Government Ayurvedic Hospital", "India", "Kerala", "Kochi", "Ernakulam", 9.9312, 76.2673, "hospital", None, "General/district-like scenario (inferred; verify)"),
        # 10. Mis-tagged pharmacy
        ("node/109", "City Pharmacy", "City Pharmacy", "India", "Odisha", "Bhubaneswar", "Khordha", 20.2961, 85.8245, "hospital", "hospital", "Small/primary-like scenario (inferred; verify)"),
        # 11. Hospice tag exclusion
        ("node/110", "Peace Hospice", "Peace Hospice", "India", "Goa", "North Goa", "Panaji", 15.4909, 73.8278, "hospital", "hospice", "Small/primary-like scenario (inferred; verify)"),
        # 12. Missing name in both columns (quarantined)
        ("node/111", None, None, "India", "Kerala", "Thrissur", "", 10.5276, 76.2144, "hospital", None, "General/district-like scenario (inferred; verify)"),
        # 13. Invalid out-of-India coordinate (quarantined)
        ("node/112", "Remote General Hospital", "Remote General Hospital", "India", "Assam", "Kamrup", "", 51.5074, -0.1278, "hospital", "hospital", "General/district-like scenario (inferred; verify)"),
        # 14. Missing coordinates on way/ polygon (quarantined)
        ("way/201", "Polygon General Hospital", "Polygon General Hospital", "India", "Rajasthan", "Jaipur", "", None, None, "hospital", "hospital", "General/district-like scenario (inferred; verify)"),
        # 15. Invalid state name (quarantined)
        ("node/113", "Invalid State Hospital", "Invalid State Hospital", "India", "Narnia", "Nowhere", "", 12.9716, 77.5946, "hospital", "hospital", "General/district-like scenario (inferred; verify)"),
        # 16. Ambiguous specialty name (quarantined)
        ("node/114", "Motherhood Children's Hospital", "Motherhood Children's Hospital", "India", "Karnātaka", "Bangalore", "North", 13.0620, 77.5930, "hospital", None, "General/district-like scenario (inferred; verify)"),
        # 17. Mixed hospital + clinic tag (quarantined)
        ("node/115", "Mixed Tag General Hospital", "Mixed Tag General Hospital", "India", "Karnātaka", "Bangalore", "East", 12.9700, 77.6400, "hospital", "clinic", "General/district-like scenario (inferred; verify)"),
        # 18. Valid fallback to name_latin when primary name is empty
        ("node/116", "", "Latin Fallback General Hospital", "India", "Tamil Nādu", "Madurai", "", 9.9252, 78.1198, "hospital", "hospital", "General/district-like scenario (inferred; verify)"),
    ]
    for r in rows:
        ws_m.append(list(r))

    ws_c = wb.create_sheet("Synthetic Capabilities")
    ws_c.append(list(SYNTHETIC_CAPABILITIES_REQUIRED_COLUMNS))
    ws_c.append(["node/101", "No", "No", True, True, True, "No", True, True, True, "SIMULATED — VERIFY BEFORE USE"])
    ws_c.append(["node/102", "Yes", "Yes", True, True, True, "Yes", False, True, True, "SIMULATED — VERIFY BEFORE USE"])

    ws_r = wb.create_sheet("Synthetic Resources")
    ws_r.append(list(SYNTHETIC_RESOURCES_REQUIRED_COLUMNS))
    # Contradictions: ED='No' with spaces>0, ASV='No' with vials>0, BB='No' with units>0
    ws_r.append(["node/101", 100, 10, 4, 8, 25, 12])
    # Contradiction: ASV='Yes' with vials==0
    ws_r.append(["node/102", 200, 20, 6, 15, 50, 0])

    wb.save(path)


def _write_health_facilities_workbook(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Health Facilities"
    ws.append(list(HEALTH_FACILITIES_REQUIRED_COLUMNS))
    rows = [
        ("node/1", "Zuddha Natural & Wellness Store", "Zuddha Natural & Wellness Store", None, "alternative", "India", "Karnātaka", "Bangalore", "North", "Point", 13.0636, 77.5878),
        ("node/2", "Dr. Prashanth Clinic", "Dr. Prashanth Clinic", "doctors", "doctor", "India", "Karnātaka", "Bangalore", "North", "Point", 13.0600, 77.5800),
        ("node/3", "City General Hospital", "City General Hospital", "hospital", "hospital", "India", "Mahārāshtra", "Pune", "Pune City", "Point", 18.5204, 73.8567),
        ("node/4", "SubCentre Mopal", "SubCentre Mopal", "health_post", "yes", "India", "Telangāna", "Nizamabad", "", "Point", 18.6725, 78.0941),
        ("node/3", "City General Hospital", "City General Hospital", "hospital", "hospital", "India", "Mahārāshtra", "Pune", "Pune City", "Point", 18.5204, 73.8567),
    ]
    for r in rows:
        ws.append(list(r))
    wb.save(path)


class TestIdentityAwareDryRunPreparation(unittest.TestCase):
    def test_approved_pending_rejected_and_unmatched_dispositions(self):
        mappings = [
            {"source_id": "src_test", "external_id": "osm:node/1", "canonical_hospital_id": "CH-1", "identity_status": "APPROVED", "alias_status": "APPROVED"},
            {"source_id": "src_test", "external_id": "osm:node/2", "canonical_hospital_id": "CH-2", "identity_status": "PENDING", "alias_status": "PENDING"},
            {"source_id": "src_test", "external_id": "osm:node/3", "canonical_hospital_id": "CH-3", "identity_status": "REJECTED", "alias_status": "REJECTED"},
        ]
        summary = prepare_identity_mappings(
            ["osm:node/3", "osm:node/1", "osm:node/2", "osm:node/999"],
            source_id="src_test",
            identity_mappings=mappings,
        )
        self.assertEqual(summary.approved_count, 1)
        self.assertEqual(summary.pending_count, 1)
        self.assertEqual(summary.rejected_count, 1)
        self.assertEqual(summary.unmatched_count, 1)
        self.assertEqual(summary.quarantined_count, 3)
        by_id = {row.external_id: row for row in summary.rows}
        self.assertEqual(by_id["osm:node/1"].disposition, "APPROVED")
        self.assertEqual(by_id["osm:node/2"].disposition, "PENDING")
        self.assertEqual(by_id["osm:node/3"].disposition, "REJECTED")
        self.assertEqual(by_id["osm:node/999"].disposition, "UNMATCHED")

    def test_duplicate_mapping_and_invalid_approved_mapping_are_rejected(self):
        duplicate = [
            {"source_id": "src_test", "external_id": "osm:node/1", "canonical_hospital_id": "CH-1", "identity_status": "APPROVED", "alias_status": "APPROVED"},
            {"source_id": "src_test", "external_id": "osm:node/1", "canonical_hospital_id": "CH-2", "identity_status": "APPROVED", "alias_status": "APPROVED"},
        ]
        with self.assertRaises(ValidationError):
            prepare_identity_mappings(["osm:node/1"], source_id="src_test", identity_mappings=duplicate)

        invalid = [{"source_id": "src_test", "external_id": "osm:node/1", "identity_status": "APPROVED", "alias_status": "APPROVED"}]
        with self.assertRaises(ValidationError):
            prepare_identity_mappings(["osm:node/1"], source_id="src_test", identity_mappings=invalid)

    def test_preparation_is_deterministic_and_never_infers_by_name_or_coordinates(self):
        mappings = [{"source_id": "src_test", "external_id": "osm:node/1", "canonical_hospital_id": "CH-1", "identity_status": "PENDING", "alias_status": "PENDING"}]
        ids = ["osm:node/3", "osm:node/1", "osm:node/2", "osm:node/1"]
        first = prepare_identity_mappings(ids, source_id="src_test", identity_mappings=mappings)
        second = prepare_identity_mappings(list(reversed(ids)), source_id="src_test", identity_mappings=mappings)
        self.assertEqual([r.to_dict() for r in first.rows], [r.to_dict() for r in second.rows])
        self.assertEqual([r.external_id for r in first.rows], ["osm:node/1", "osm:node/2", "osm:node/3"])

    def test_duplicate_candidates_remain_pending_and_not_approved(self):
        summary = prepare_identity_mappings(
            ["osm:node/10", "osm:node/11"],
            source_id="src_test",
            identity_mappings=[],
        )
        self.assertEqual(summary.unmatched_count, 2)
        self.assertTrue(all(r.disposition == "UNMATCHED" for r in summary.rows))
        self.assertEqual(summary.approved_count, 0)


class TestHospitalDatasetImporterDryRun(unittest.TestCase):
    def test_dry_run_filtering_normalization_duplicates_and_synthetic_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            hosp_xlsx = tmp_dir / "hospitals.xlsx"
            hf_xlsx = tmp_dir / "health_facilities.xlsx"
            _write_hospital_workbook(hosp_xlsx)
            _write_health_facilities_workbook(hf_xlsx)

            issues: list[dict] = []
            report = run_dry_run(
                hospital_workbook=hosp_xlsx,
                health_facilities_workbook=hf_xlsx,
                sample_limit=20,
                collect_master_issues=issues,
            )

            self.assertEqual(report.mode, "DRY_RUN_ONLY")
            self.assertFalse(report.database_modified)
            self.assertFalse(report.synthetic_resources_imported)

            hm = report.hospital_master
            self.assertEqual(hm.total_rows, 18)
            # Eligible: node/101, node/102, node/103, node/116
            self.assertEqual(hm.eligible_count, 4)
            # Excluded: vet, dental, eye, lab, ayush, pharmacy, hospice = 7
            self.assertEqual(hm.excluded_count, 7)
            # Quarantined: dup node/101, missing name, out-of-india coord, missing way coord,
            # invalid state, ambiguous specialty, mixed tag = 7
            self.assertEqual(hm.quarantined_count, 7)
            self.assertEqual(hm.duplicate_external_id_count, 1)

            # Unicode state normalization preserved and mapped to canonical names
            self.assertEqual(
                hm.eligible_by_state,
                {"Karnataka": 2, "Maharashtra": 1, "Tamil Nadu": 1},
            )

            # Similar/identical names at distinct OSM IDs are flagged, NEVER merged
            self.assertEqual(hm.possible_name_location_duplicate_groups, 1)
            self.assertEqual(hm.possible_name_location_duplicate_rows, 2)
            eligible_ids = {r["external_id"] for r in hm.sample_eligible}
            self.assertEqual(eligible_ids, {"osm:node/101", "osm:node/102", "osm:node/103", "osm:node/116"})

            # Original raw source values preserved for auditability
            node_101 = next(r for r in hm.sample_eligible if r["external_id"] == "osm:node/101")
            self.assertEqual(node_101["state"], "Karnataka")
            self.assertEqual(node_101["state_code"], "KA")
            self.assertEqual(node_101["raw_source"]["state"], "Karnātaka")
            self.assertEqual(node_101["raw_source"]["facility_id"], "node/101")
            self.assertEqual(node_101["verification_status"], "unavailable")

            # Exclusion & quarantine reasons explicitly recorded
            self.assertEqual(hm.excluded_by_reason["excluded_veterinary_name"], 1)
            self.assertEqual(hm.excluded_by_reason["excluded_dental_name"], 1)
            self.assertEqual(hm.excluded_by_reason["excluded_eye_only_name"], 1)
            self.assertEqual(hm.excluded_by_reason["excluded_diagnostic_lab_name"], 1)
            self.assertEqual(hm.excluded_by_reason["excluded_ayush_alternative_name"], 1)
            self.assertEqual(hm.excluded_by_reason["excluded_pharmacy_name"], 1)
            self.assertEqual(hm.excluded_by_reason["excluded_rehab_hospice_tag"], 1)

            self.assertEqual(hm.quarantined_by_reason["quarantined_duplicate_external_id"], 1)
            self.assertEqual(hm.quarantined_by_reason["quarantined_missing_name"], 1)
            self.assertEqual(hm.quarantined_by_reason["quarantined_invalid_coordinates"], 1)
            self.assertEqual(hm.quarantined_by_reason["quarantined_missing_coordinates"], 1)
            self.assertEqual(hm.quarantined_by_reason["quarantined_invalid_state"], 1)
            self.assertEqual(hm.quarantined_by_reason["quarantined_ambiguous_specialty_name"], 1)
            self.assertEqual(hm.quarantined_by_reason["quarantined_ambiguous_mixed_tag"], 1)

            # Synthetic audit strictly labels demonstration data & flags contradictions
            sa = report.synthetic_audit
            self.assertEqual(sa.data_label, DEMONSTRATION_DATA_LABEL)
            self.assertEqual(sa.verification_status, "simulated")
            self.assertFalse(sa.imported)
            self.assertEqual(sa.capabilities_rows, 2)
            self.assertEqual(sa.resources_rows, 2)
            self.assertEqual(
                sa.cross_sheet_contradictions,
                {
                    "ed_no_but_spaces_gt_0": 1,
                    "asv_no_but_vials_gt_0": 1,
                    "blood_bank_no_but_units_gt_0": 1,
                    "asv_yes_but_vials_eq_0": 1,
                },
            )

            # Health facilities workbook excludes wellness/doctor/health_post and quarantines dup ID
            hf = report.health_facilities
            self.assertEqual(hf.total_rows, 5)
            self.assertEqual(hf.eligible_count, 1)
            self.assertEqual(hf.excluded_count, 3)
            self.assertEqual(hf.quarantined_count, 1)
            self.assertEqual(hf.duplicate_external_id_count, 1)
            self.assertEqual(hf.excluded_by_reason["excluded_ayush_alternative_tag"], 1)
            self.assertEqual(hf.excluded_by_reason["excluded_doctor_or_clinic_tag"], 1)
            self.assertEqual(hf.excluded_by_reason["excluded_non_hospital_health_post_or_centre"], 1)

            # Saved reports are created cleanly and contain no DB artifacts
            out_dir = tmp_dir / "reports"
            paths = save_dry_run_reports(report, out_dir, master_issues=issues)
            self.assertTrue(paths["markdown"].is_file())
            self.assertTrue(paths["json"].is_file())
            self.assertTrue(paths["issues_csv"].is_file())

            md = format_markdown_report(report)
            self.assertIn("DRY_RUN_ONLY", md)
            self.assertIn(DEMONSTRATION_DATA_LABEL, md)
            parsed = json.loads(paths["json"].read_text(encoding="utf-8"))
            self.assertFalse(parsed["database_modified"])
            with paths["issues_csv"].open(newline="", encoding="utf-8") as handle:
                csv_rows = list(csv.DictReader(handle))
            self.assertEqual(len(csv_rows), 14)  # 7 excluded + 7 quarantined


class TestImporterSafetyRegressions(unittest.TestCase):
    @staticmethod
    def _eval(
        facility_id: str,
        name: str,
        name_latin: str = "",
        state: str = "Karnataka",
        amenity: str = "hospital",
        healthcare: str = "hospital",
        lat: float = 12.9716,
        lon: float = 77.5946,
    ):
        raw = RawFacilityRecord(
            source_file="regression.xlsx",
            source_sheet="Hospital Master",
            row_number=2,
            raw_facility_id=facility_id,
            raw_name=name,
            raw_name_latin=name_latin,
            raw_country="India",
            raw_state=state,
            raw_district="Test District",
            raw_subdistrict="Test Block",
            raw_latitude=lat,
            raw_longitude=lon,
            raw_amenity=amenity,
            raw_healthcare=healthcare,
        )
        norm = normalize_facility_row(raw)
        return norm, classify_facility(norm)

    def test_non_latin_primary_with_excluded_english_latin_name(self):
        norm, decision = self._eval(
            "node/4584884493",
            "ए एस जी आखोँ का अस्पताल",
            "Asg eye hospital",
            state="Rajasthan",
        )
        self.assertEqual(norm.name, "ए एस जी आखोँ का अस्पताल")
        self.assertEqual(decision.status, "excluded")
        self.assertEqual(decision.reason, "excluded_eye_only_name")
        self.assertIn("name_latin", decision.detail)

        # Non-Latin name with ambiguous specialty in name_latin is quarantined
        _, q_decision = self._eval(
            "node/14072658784",
            "স্বস্তি নার্সিং হোম",
            "Swasti Nursing Home",
            state="West Bengal",
        )
        self.assertEqual(q_decision.status, "quarantined")
        self.assertEqual(q_decision.reason, "quarantined_ambiguous_specialty_name")
        self.assertIn("name_latin", q_decision.detail)

    def test_non_latin_primary_with_valid_latin_fallback_and_repo_consistency(self):
        norm, decision = self._eval(
            "node/7651453369",
            "योगेश हॉस्पिटल",
            "Yogesh Hospital",
            state="Maharashtra",
        )
        self.assertEqual(decision.status, "eligible")
        self.assertEqual(norm.name, "योगेश हॉस्पिटल")
        self.assertEqual(norm.name_norm, "yogesh_hospital")
        self.assertIn("primary_name_non_latin_used_latin_for_norm", norm.warnings)

        conn = init_db(":memory:")
        try:
            repo = HospitalReferralRepository(conn)
            actor = {"identity": "test-admin", "role": "admin"}

            # Without Latin fallback, repository validation still rejects empty name_norm
            with self.assertRaises(ValidationError):
                repo.create_hospital("योगेश हॉस्पिटल", "Maharashtra", admin_actor=actor)

            # With valid Latin fallback, repository stores primary display name & matches importer name_norm
            created = repo.create_hospital(
                norm.name,
                norm.state,
                name_latin=norm.name_latin,
                district=norm.district,
                latitude=norm.latitude,
                longitude=norm.longitude,
                admin_actor=actor,
            )
            self.assertEqual(created["name"], "योगेश हॉस्पिटल")
            self.assertEqual(created["name_norm"], "yogesh_hospital")
            found = repo.find_hospital_by_identity(
                norm.name,
                norm.state,
                district=norm.district,
                name_latin=norm.name_latin,
            )
            self.assertIsNotNone(found)
            self.assertEqual(found["hospital_id"], created["hospital_id"])
            self.assertEqual(
                created["hospital_id"],
                generate_hospital_id(
                    norm.state, norm.name, norm.district, name_latin=norm.name_latin
                ),
            )
        finally:
            conn.close()

    def test_public_centre_name_latin_allows_hospital_centre_tag(self):
        norm, decision = self._eval(
            "node/990001",
            "அரசு ஆரம்ப சுகாதார நிலையம்",
            "Government Primary Health Centre",
            state="Tamil Nadu",
            amenity="hospital",
            healthcare="centre",
        )
        self.assertEqual(decision.status, "eligible")
        self.assertEqual(norm.facility_type, FacilityType.PRIMARY_HEALTH_CENTRE.value)

    def test_hopital_saint_joseph_nfkd_normalization(self):
        norm, decision = self._eval(
            "node/3406731009",
            "Hôpital Saint-Joseph",
            "Hopital Saint-Joseph",
            state="Puducherry",
        )
        self.assertEqual(decision.status, "eligible")
        self.assertEqual(norm.name_norm, "hopital_saint_joseph")
        self.assertEqual(
            normalize_hospital_name_key("Hôpital Saint-Joseph"),
            ("hopital_saint_joseph", "primary"),
        )
        self.assertEqual(
            generate_hospital_id("Puducherry", "Hôpital Saint-Joseph"),
            generate_hospital_id("Puducherry", "Hopital Saint-Joseph"),
        )

    def test_veterinary_regex_preserves_rk_pet_and_mr_pet_but_excludes_real_pet_clinics(self):
        _, rk_decision = self._eval(
            "node/7252256213",
            "Government Hospital, R.K.Pet",
            "Government Hospital, R.K.Pet",
            state="Tamil Nadu",
        )
        self.assertEqual(rk_decision.status, "eligible")

        _, mrpet_decision = self._eval(
            "node/11295217457",
            "Nimhans Mr-pet Center",
            "Nimhans Mr-pet Center",
            state="Karnataka",
        )
        self.assertNotEqual(mrpet_decision.reason, "excluded_veterinary_name")
        self.assertEqual(mrpet_decision.status, "eligible")

        for vet_name in ("mini pet care", "pet clinic", "Little Paws Pet Hospital", "Pet hospital"):
            _, vet_decision = self._eval("node/999", vet_name, vet_name)
            self.assertEqual(vet_decision.status, "excluded", msg=vet_name)
            self.assertEqual(vet_decision.reason, "excluded_veterinary_name", msg=vet_name)

    def test_homoepathic_spelling_variant_is_excluded(self):
        _, decision = self._eval(
            "node/7385",
            "Lions Club Homoepathic Hospital",
            "Lions Club Homoepathic Hospital",
            state="Maharashtra",
        )
        self.assertEqual(decision.status, "excluded")
        self.assertEqual(decision.reason, "excluded_ayush_alternative_name")

    def test_aiims_full_name_inferred_as_government_medical_college(self):
        norm, decision = self._eval(
            "way/1309907795",
            "All India Institute of Medical Sciences, Rajkot",
            "All India Institute of Medical Sciences, Rajkot",
            state="Gujarat",
            amenity="university",
            healthcare="hospital",
            lat=22.3039,
            lon=70.8022,
        )
        self.assertEqual(decision.status, "eligible")
        self.assertEqual(norm.facility_type, FacilityType.GOVERNMENT_MEDICAL_COLLEGE.value)

    def test_facility_level_scenario_column_is_explicitly_optional(self):
        self.assertIn("facility_level_scenario", HOSPITAL_MASTER_OPTIONAL_COLUMNS)
        self.assertNotIn("facility_level_scenario", HOSPITAL_MASTER_REQUIRED_COLUMNS)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "no_scenario.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Hospital Master"
            ws.append(list(HOSPITAL_MASTER_REQUIRED_COLUMNS))
            ws.append([
                "node/1", "City General Hospital", "City General Hospital",
                "India", "Karnataka", "Bengaluru Urban", "North",
                12.9716, 77.5946, "hospital", "hospital",
            ])
            wb.save(path)

            rows = list(iter_hospital_master_rows(path))
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0].raw_scenario_level)

            # Removing a required column still raises ValidationError
            bad_path = Path(tmp) / "missing_required.xlsx"
            wb2 = openpyxl.Workbook()
            ws2 = wb2.active
            ws2.title = "Hospital Master"
            ws2.append(list(HOSPITAL_MASTER_REQUIRED_COLUMNS[:-1]))
            ws2.append(["node/1"] * (len(HOSPITAL_MASTER_REQUIRED_COLUMNS) - 1))
            wb2.save(bad_path)
            with self.assertRaises(ValidationError):
                list(iter_hospital_master_rows(bad_path))


class TestSyntheticAuditHardening(unittest.TestCase):
    def test_missing_synthetic_sheets_are_explicitly_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing_all.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Hospital Master"
            ws.append(["facility_id"])
            ws.append(["node/1"])
            wb.save(path)

            sa = audit_synthetic_sheets(path)
            self.assertEqual(sa.data_label, DEMONSTRATION_DATA_LABEL)
            self.assertEqual(sa.verification_status, "simulated")
            self.assertFalse(sa.imported)
            self.assertEqual(
                sa.missing_sheets,
                ["Synthetic Capabilities", "Synthetic Resources"],
            )
            self.assertEqual(sa.capabilities_rows, 0)
            self.assertEqual(sa.resources_rows, 0)
            self.assertEqual(
                [i["sheet"] for i in sa.sample_issues if i["issue"] == "missing_sheet"],
                ["Synthetic Capabilities", "Synthetic Resources"],
            )

    def test_duplicates_case_normalization_missing_non_numeric_and_negatives(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dirty_synthetic.xlsx"
            wb = openpyxl.Workbook()
            ws_m = wb.active
            ws_m.title = "Hospital Master"
            ws_m.append(["facility_id"])
            ws_m.append(["node/1"])
            ws_m.append(["node/2"])
            ws_m.append(["node/only_master"])

            ws_c = wb.create_sheet("Synthetic Capabilities")
            ws_c.append(list(SYNTHETIC_CAPABILITIES_REQUIRED_COLUMNS))
            # node/1: whitespace & case variations + reverse contradictions
            ws_c.append(["node/1", "  yes  ", " uNkNoWn ", True, True, True, "YES", True, True, True, "SIMULATED"])
            # node/1 duplicate with conflicting values (must NOT overwrite first row)
            ws_c.append(["node/1", "no", "no", False, True, True, "no", True, True, True, "SIMULATED"])
            # node/2: invalid flag + ICU False
            ws_c.append(["node/2", "maybe", " yes ", " false ", True, True, " no ", True, True, True, "SIMULATED"])
            # Blank ID + caps-only ID
            ws_c.append(["   ", "No", "No", False, True, True, "No", True, True, True, "SIMULATED"])
            ws_c.append(["node/cap_only", "No", "No", False, True, True, "No", True, True, True, "SIMULATED"])

            ws_r = wb.create_sheet("Synthetic Resources")
            ws_r.append(list(SYNTHETIC_RESOURCES_REQUIRED_COLUMNS) + ["ambulances_total_simulated", "ambulances_available_simulated"])
            # node/1: ED yes with 0 spaces, BB yes with 0 units, ICU true with 0 cap, ASV unknown with >0 vials, ambulances avail > total
            ws_r.append(["node/1", 50, 0, 2, 0, 0, 5, 2, 5])
            # node/1 duplicate resource row with missing & non-numeric values
            ws_r.append(["node/1", "abc", "", "   ", -3, "N/A", "bad", 1, 1])
            # node/2: ICU false with beds > 0, negative ASV vials, missing BB units
            ws_r.append(["node/2", 20, 4, 1, 2, None, -7, 1, 0])
            # Blank ID + res-only ID
            ws_r.append([None, 10, 0, 0, 0, 0, 0, 0, 0])
            ws_r.append(["node/res_only", 10, 0, 0, 0, 0, 0, 0, 0])
            wb.save(path)

            sa = audit_synthetic_sheets(path, sample_limit=50)

            # Demonstration-only safety invariants
            self.assertEqual(sa.data_label, DEMONSTRATION_DATA_LABEL)
            self.assertEqual(sa.verification_status, "simulated")
            self.assertFalse(sa.imported)
            self.assertEqual(sa.missing_sheets, [])

            # Duplicate & blank IDs
            self.assertEqual(sa.duplicate_capabilities_ids_count, 1)
            self.assertEqual(sa.duplicate_resources_ids_count, 1)
            self.assertEqual(sa.blank_capabilities_ids_count, 1)
            self.assertEqual(sa.blank_resources_ids_count, 1)

            # Case/whitespace normalization & invalid flag tracking
            self.assertEqual(sa.emergency_capability_counts["Yes"], 1)
            self.assertEqual(sa.emergency_capability_counts["<INVALID>"], 1)
            self.assertEqual(sa.antivenom_capability_counts["Unknown"], 1)
            self.assertEqual(sa.blood_bank_capability_counts["Yes"], 1)
            self.assertEqual(sa.icu_capability_counts["True"], 1)
            self.assertEqual(sa.icu_capability_counts["False"], 4)
            self.assertEqual(sa.invalid_capability_flags, {"has_emergency_department_scenario": 1})

            # Missing, non-numeric, and negative quantities
            self.assertEqual(sa.antivenom_vials_positive_rows, 1)
            self.assertEqual(sa.antivenom_vials_zero_rows, 2)
            self.assertEqual(sa.antivenom_vials_negative_rows, 1)
            self.assertEqual(sa.antivenom_vials_non_numeric_rows, 1)
            self.assertEqual(sa.antivenom_vials_missing_rows, 0)
            self.assertEqual(sa.missing_resource_values["icu_beds_capacity_simulated"], 1)
            self.assertEqual(sa.missing_resource_values["icu_beds_available_simulated"], 1)
            self.assertEqual(sa.missing_resource_values["blood_units_available_simulated"], 1)
            self.assertEqual(sa.non_numeric_resource_values["total_beds_capacity_simulated"], 1)
            self.assertEqual(sa.non_numeric_resource_values["blood_units_available_simulated"], 1)
            self.assertEqual(sa.non_numeric_resource_values["antivenom_vials_available_simulated"], 1)
            self.assertEqual(sa.negative_resource_values["emergency_spaces_capacity_simulated"], 1)
            self.assertEqual(sa.negative_resource_values["antivenom_vials_available_simulated"], 1)

            # Contradictions (including reverse contradictions, ICU disagreement, avail > capacity, negatives)
            # First row of node/1 preserved (not overwritten by duplicate 'no' row)
            self.assertEqual(sa.cross_sheet_contradictions["ed_yes_but_spaces_eq_0"], 1)
            self.assertEqual(sa.cross_sheet_contradictions["blood_bank_yes_but_units_eq_0"], 1)
            self.assertEqual(sa.cross_sheet_contradictions["asv_unknown_but_vials_gt_0"], 1)
            self.assertEqual(sa.cross_sheet_contradictions["icu_true_but_beds_eq_0"], 1)
            self.assertEqual(sa.cross_sheet_contradictions["icu_false_but_beds_gt_0"], 1)
            self.assertEqual(sa.cross_sheet_contradictions["icu_beds_available_gt_capacity"], 1)
            self.assertEqual(sa.cross_sheet_contradictions["ambulances_available_gt_total"], 1)
            self.assertEqual(sa.cross_sheet_contradictions["negative_resource_value"], 2)

            # Raw original values preserved in audit evidence (not silently corrected)
            ed_issue = next(i for i in sa.sample_issues if i["issue"] == "ed_yes_but_spaces_eq_0")
            self.assertEqual(ed_issue["raw_values"]["has_emergency_department_scenario"], "  yes  ")
            bad_flag = next(i for i in sa.sample_issues if i["issue"] == "invalid_capability_flag")
            self.assertEqual(bad_flag["raw_value"], "maybe")
            neg_asv = next(
                i for i in sa.sample_issues
                if i["issue"] == "negative_resource_value"
                and i.get("field") == "antivenom_vials_available_simulated"
            )
            self.assertEqual(neg_asv["raw_value"], -7)

            # Cross-sheet facility ID mismatches across Master, Capabilities, and Resources
            self.assertEqual(
                sa.id_mismatches,
                {
                    "capabilities_only_vs_resources": 1,
                    "resources_only_vs_capabilities": 1,
                    "capabilities_not_in_master": 1,
                    "master_not_in_capabilities": 1,
                    "resources_not_in_master": 1,
                    "master_not_in_resources": 1,
                },
            )


class TestDryRunReportGeneration(unittest.TestCase):
    def test_markdown_renders_duplicate_excluded_and_quarantined_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            hosp_xlsx = tmp_dir / "hospitals.xlsx"
            hf_xlsx = tmp_dir / "health_facilities.xlsx"
            _write_hospital_workbook(hosp_xlsx)
            _write_health_facilities_workbook(hf_xlsx)

            report = run_dry_run(
                hospital_workbook=hosp_xlsx,
                health_facilities_workbook=hf_xlsx,
                sample_limit=10,
                generated_at="2026-12-27T00:00:00+00:00",
            )
            md = format_markdown_report(report)
            self.assertIn("### Sample Duplicate OSM IDs (Quarantined)", md)
            self.assertIn("### Sample Excluded Records", md)
            self.assertIn("### Sample Quarantined Records", md)
            self.assertIn("`osm:node/101` — row 5 (first seen at row 2)", md)
            self.assertIn("`osm:node/3` — row 6 (first seen at row 4)", md)
            self.assertIn("Row accounting check:** 18 / 18 (MATCH)", md)
            self.assertIn("Row accounting check:** 5 / 5 (MATCH)", md)
            self.assertIn("excluded_veterinary_name", md)
            self.assertIn("quarantined_missing_name", md)

    def test_health_facilities_issue_export_streaming_and_duplicate_reporting(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            hosp_xlsx = tmp_dir / "hospitals.xlsx"
            hf_xlsx = tmp_dir / "health_facilities.xlsx"
            _write_hospital_workbook(hosp_xlsx)
            _write_health_facilities_workbook(hf_xlsx)

            master_csv = tmp_dir / "streamed_master.csv"
            hf_csv = tmp_dir / "streamed_hf.csv"
            hf_collected: list[dict] = []
            report = run_dry_run(
                hospital_workbook=hosp_xlsx,
                health_facilities_workbook=hf_xlsx,
                master_issues_csv_path=master_csv,
                health_facilities_issues_csv_path=hf_csv,
                collect_health_facilities_issues=hf_collected,
                generated_at="2026-12-27T00:00:00+00:00",
            )

            with master_csv.open(newline="", encoding="utf-8") as handle:
                m_rows = list(csv.DictReader(handle))
            with hf_csv.open(newline="", encoding="utf-8") as handle:
                hf_rows = list(csv.DictReader(handle))

            self.assertEqual(
                len(m_rows),
                report.hospital_master.excluded_count + report.hospital_master.quarantined_count,
            )
            self.assertEqual(
                len(hf_rows),
                report.health_facilities.excluded_count + report.health_facilities.quarantined_count,
            )
            self.assertEqual(len(hf_collected), len(hf_rows))
            dup_rows = [r for r in hf_rows if r["reason"] == "quarantined_duplicate_external_id"]
            self.assertEqual(len(dup_rows), 1)
            self.assertEqual(dup_rows[0]["external_id"], "osm:node/3")

            # Also verify save_dry_run_reports accepts a streaming generator for HF issues
            out_dir = tmp_dir / "out"
            saved = save_dry_run_reports(
                report,
                out_dir,
                health_facilities_issues=(row for row in hf_collected),
            )
            self.assertIn("health_facilities_issues_csv", saved)
            with saved["health_facilities_issues_csv"].open(newline="", encoding="utf-8") as handle:
                saved_hf_rows = list(csv.DictReader(handle))
            self.assertEqual(len(saved_hf_rows), len(hf_rows))

    def test_csv_formula_sanitization_preserved_in_streaming_and_saved_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            hf_xlsx = tmp_dir / "formula_hf.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Health Facilities"
            ws.append(list(HEALTH_FACILITIES_REQUIRED_COLUMNS))
            ws.append(["node/1", "", "+EVIL", "pharmacy", "", "India", "Karnataka", "D", "B", "Point", 12.97, 77.59])
            ws.cell(row=2, column=2, value="=CMD|' /C calc'!A0").data_type = "s"
            ws.append(["node/2", "-1+1", "@SUM(1,1)", "clinic", "", "India", "Karnataka", "D", "B", "Point", 12.97, 77.59])
            ws.cell(row=3, column=2, value="-1+1").data_type = "s"
            wb.save(hf_xlsx)

            hf_csv = tmp_dir / "hf_sanitized.csv"
            collected: list[dict] = []
            report = run_dry_run(
                health_facilities_workbook=hf_xlsx,
                health_facilities_issues_csv_path=hf_csv,
                collect_health_facilities_issues=collected,
                generated_at="2026-12-27T00:00:00+00:00",
            )
            with hf_csv.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["raw_name"], "'=CMD|' /C calc'!A0")
            self.assertEqual(rows[0]["raw_name_latin"], "'+EVIL")
            self.assertEqual(rows[1]["raw_name"], "'-1+1")
            self.assertEqual(rows[1]["raw_name_latin"], "'@SUM(1,1)")

            saved = save_dry_run_reports(
                report, tmp_dir / "out", health_facilities_issues=collected
            )
            with saved["health_facilities_issues_csv"].open(newline="", encoding="utf-8") as handle:
                saved_rows = list(csv.DictReader(handle))
            self.assertEqual(saved_rows[0]["raw_name"], "'=CMD|' /C calc'!A0")
            self.assertEqual(saved_rows[1]["raw_name_latin"], "'@SUM(1,1)")

    def test_deterministic_reports_with_fixed_generated_at(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            hosp_xlsx = tmp_dir / "hospitals.xlsx"
            hf_xlsx = tmp_dir / "health_facilities.xlsx"
            _write_hospital_workbook(hosp_xlsx)
            _write_health_facilities_workbook(hf_xlsx)

            ts = "2026-12-27T06:00:00+00:00"
            r1 = run_dry_run(
                hospital_workbook=hosp_xlsx,
                health_facilities_workbook=hf_xlsx,
                generated_at=ts,
            )
            r2 = run_dry_run(
                hospital_workbook=hosp_xlsx,
                health_facilities_workbook=hf_xlsx,
                generated_at=ts,
            )
            p1 = save_dry_run_reports(r1, tmp_dir / "run1")
            p2 = save_dry_run_reports(r2, tmp_dir / "run2")
            self.assertEqual(
                p1["markdown"].read_text(encoding="utf-8"),
                p2["markdown"].read_text(encoding="utf-8"),
            )
            self.assertEqual(
                p1["json"].read_text(encoding="utf-8"),
                p2["json"].read_text(encoding="utf-8"),
            )

            with self.assertRaises(ValidationError):
                run_dry_run(generated_at="   ")

    def test_atomic_writes_and_strict_json_reject_nan(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            hosp_xlsx = tmp_dir / "hospitals.xlsx"
            _write_hospital_workbook(hosp_xlsx)

            report = run_dry_run(
                hospital_workbook=hosp_xlsx,
                generated_at="2026-12-27T06:00:00+00:00",
            )
            out_dir = tmp_dir / "out"
            saved = save_dry_run_reports(report, out_dir)
            orig_md = saved["markdown"].read_text(encoding="utf-8")
            orig_json = saved["json"].read_text(encoding="utf-8")

            # Strict JSON rejects NaN/Infinity without overwriting existing report files
            report.hospital_master.sample_eligible[0]["latitude"] = float("nan")
            with self.assertRaises(ValidationError):
                save_dry_run_reports(report, out_dir)
            self.assertEqual(saved["markdown"].read_text(encoding="utf-8"), orig_md)
            self.assertEqual(saved["json"].read_text(encoding="utf-8"), orig_json)

            # Fix NaN and simulate os.replace failure during atomic text write
            report.hospital_master.sample_eligible[0]["latitude"] = 12.9716
            with patch("hospital_referral.importer.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    save_dry_run_reports(report, out_dir)
            self.assertEqual(saved["markdown"].read_text(encoding="utf-8"), orig_md)
            self.assertEqual(saved["json"].read_text(encoding="utf-8"), orig_json)
            self.assertEqual(list(out_dir.glob("*.tmp")), [])

            # Streaming CSV writer cleans up temp file on exception and preserves existing CSV
            csv_path = out_dir / "existing.csv"
            csv_path.write_text("original\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                with _AtomicCsvIssueStreamWriter(csv_path, _ISSUE_CSV_COLUMNS) as writer:
                    writer.write_row({"source_file": "x.xlsx", "raw_name": "=1+1"})
                    raise RuntimeError("boom")
            self.assertEqual(csv_path.read_text(encoding="utf-8"), "original\n")
            self.assertEqual(list(out_dir.glob("*.tmp")), [])

    def test_row_accounting_mismatch_raises_validation_error(self):
        bad = SourceDryRunSummary(
            source_file="bad.xlsx",
            source_sheet="Hospital Master",
            source_id="src_test",
            total_rows=10,
            eligible_count=5,
            excluded_count=2,
            quarantined_count=2,
            excluded_by_reason={"excluded_pharmacy_tag": 2},
            quarantined_by_reason={"quarantined_missing_name": 2},
            eligible_by_state={"Karnataka": 5},
            eligible_by_facility_type={"other": 5},
        )
        with self.assertRaises(ValidationError):
            _validate_summary_accounting(bad)

        bad_dup = SourceDryRunSummary(
            source_file="bad.xlsx",
            source_sheet="Health Facilities",
            source_id="src_test",
            total_rows=3,
            eligible_count=1,
            excluded_count=1,
            quarantined_count=1,
            duplicate_external_id_count=2,
            excluded_by_reason={"excluded_pharmacy_tag": 1},
            quarantined_by_reason={"quarantined_duplicate_external_id": 1},
            eligible_by_state={"Karnataka": 1},
            eligible_by_facility_type={"other": 1},
        )
        with self.assertRaises(ValidationError):
            _validate_summary_accounting(bad_dup)


if __name__ == "__main__":
    unittest.main()
