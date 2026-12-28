"""Conservative, read-only dry-run importer for SerpentID hospital Excel datasets.

This module intentionally performs NO database writes and NO schema migrations.
It separates workbook reading, row normalization, conservative eligibility
filtering, duplicate detection, synthetic-resource auditing, and report export
so every exclusion and quarantine decision is auditable before any future import.
"""

from __future__ import annotations

import csv
import json
import math
import os
import re
import tempfile
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

import openpyxl

from serpent_utils import atomic_write_csv, norm_name, sanitize_csv_cell

from .models import (
    DEMONSTRATION_DATA_LABEL,
    FacilityType,
    ValidationError,
    VerificationStatus,
    normalize_hospital_name_key,
    normalize_state,
    validate_coordinates,
)

IMPORT_SOURCE_ID = "src_osm_india_hospital_master"
HEALTH_FACILITIES_SOURCE_ID = "src_osm_india_health_facilities"
SYNTHETIC_DEMO_SOURCE_ID = "src_india_hospital_synthetic_20261028"

HOSPITAL_MASTER_SHEET = "Hospital Master"
SYNTHETIC_CAPABILITIES_SHEET = "Synthetic Capabilities"
SYNTHETIC_RESOURCES_SHEET = "Synthetic Resources"
HEALTH_FACILITIES_SHEET = "Health Facilities"

HOSPITAL_MASTER_REQUIRED_COLUMNS = (
    "facility_id",
    "facility_name",
    "facility_name_latin",
    "country",
    "state_or_UT",
    "district_or_area",
    "subdistrict_or_block",
    "latitude",
    "longitude",
    "osm_amenity_tag",
    "osm_healthcare_tag",
)

# Synthetic/inferred tier column in India_Hospital_Synthetic_Resource_Dataset.xlsx.
# Explicitly optional: never required for import validation and never used for
# eligibility filtering or clinical scoring.
HOSPITAL_MASTER_OPTIONAL_COLUMNS = ("facility_level_scenario",)

HEALTH_FACILITIES_REQUIRED_COLUMNS = (
    "id",
    "name",
    "name_latin",
    "amenity",
    "healthcare",
    "adm0_name",
    "adm1_name",
    "adm2_name",
    "adm3_name",
    "geometry_type",
    "latitude",
    "longitude",
)

SYNTHETIC_CAPABILITIES_REQUIRED_COLUMNS = (
    "facility_id",
    "has_emergency_department_scenario",
    "has_antivenom_capability_scenario",
    "has_icu_scenario",
    "has_ventilator_scenario",
    "has_oxygen_support_scenario",
    "has_blood_bank_scenario",
    "has_dialysis_scenario",
    "has_operating_theatre_scenario",
    "has_ambulance_service_scenario",
    "capability_data_status",
)

SYNTHETIC_RESOURCES_REQUIRED_COLUMNS = (
    "facility_id",
    "total_beds_capacity_simulated",
    "icu_beds_capacity_simulated",
    "icu_beds_available_simulated",
    "emergency_spaces_capacity_simulated",
    "blood_units_available_simulated",
    "antivenom_vials_available_simulated",
)

_OSM_ID_RE = re.compile(r"^(?:osm:)?(node|way|relation)/(\d+)$", re.IGNORECASE)

_PLACEHOLDER_NAMES = {
    "hospital",
    "clinic",
    "pharmacy",
    "medical",
    "medical store",
    "chemist",
    "doctor",
    "doctors",
    "dispensary",
    "health centre",
    "health center",
    "nursing home",
    "unnamed",
    "unknown",
    "test",
    "na",
    "n_a",
    "nil",
    "none",
}

# OSM tag values that represent unsuitable / non-emergency facilities.
_EXCLUDED_TAG_GROUPS: tuple[tuple[str, frozenset[str]], ...] = (
    ("excluded_veterinary_tag", frozenset({"veterinary", "veterinary_pharmacy"})),
    ("excluded_pharmacy_tag", frozenset({"pharmacy", "chemist", "medial store"})),
    ("excluded_dental_tag", frozenset({"dentist"})),
    ("excluded_eye_tag", frozenset({"optometrist", "opthalmologist", "ophthalmologist"})),
    (
        "excluded_diagnostic_lab_tag",
        frozenset({"laboratory", "sample_collection", "medical_imaging", "scan_center"}),
    ),
    (
        "excluded_ayush_alternative_tag",
        frozenset(
            {
                "alternative",
                "homeopathy",
                "homoeopathic",
                "homeo dispensary",
                "homeopathic hospital",
                "homeo hospital",
                "ayurvedic",
                "ayurveda",
                "unani",
                "siddha",
                "naturopathy",
            }
        ),
    ),
    (
        "excluded_rehab_hospice_tag",
        frozenset(
            {
                "rehabilitation",
                "hospice",
                "physiotherapist",
                "occupational_therapist",
                "speech_therapist",
                "audiologist",
                "podiatrist",
                "psychotherapist",
                "counselling",
            }
        ),
    ),
    (
        "excluded_non_hospital_poi_tag",
        frozenset(
            {
                "childcare",
                "ground",
                "marketplace",
                "place_of_worship",
                "monastery",
                "fast_food",
                "post_office",
                "retreat_centre",
                "school",
                "kindergarten",
                "research_institute",
                "building",
                "nurse",
                "community_health_worker",
                "vaccination_centre",
                "dispensary",
                "dispensory",
                "nursing",
                "nursing_home",
            }
        ),
    ),
)

# Tags paired with `hospital` that make the facility ambiguous for emergency snakebite care.
_AMBIGUOUS_MIXED_TAGS = frozenset(
    {"clinic", "centre", "doctor", "doctors", "midwife", "birthing_centre", "blood_bank", "blood_donation"}
)

# Name-based conservative exclusion rules (checked even when OSM tags say "hospital").
_EXCLUDED_NAME_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "excluded_veterinary_name",
        re.compile(
            r"\b(veterinary|vet\b|animal|canine|cattle|livestock|pashu)\b"
            r"|(?<!mr-)(?<!mr )(?<![.\-])\bpet[\s-]+(?:care|clinic|hospital|hospitals|centre|center|dispensary|doctor|doctors|wellness|medical)\b"
            r"|(?<![.\-])\bpet\s*$",
            re.I,
        ),
    ),
    (
        "excluded_pharmacy_name",
        re.compile(
            r"\b(pharmacy|pharmacist|chemist|medical\s+store|drug\s+store|druggist|aushadhi|aushadh)\b",
            re.I,
        ),
    ),
    (
        "excluded_ayush_alternative_name",
        re.compile(
            r"\b(ayurved\w*|homoeo\w*|homoep\w*|homeo\w*|unani|siddha|naturopath\w*|panchakarma|yoga|tibbia)\b",
            re.I,
        ),
    ),
    (
        "excluded_dental_name",
        re.compile(r"\b(dental|dentist\w*|orthodont\w*|tooth|teeth|oral\s+care)\b", re.I),
    ),
    (
        "excluded_eye_only_name",
        re.compile(
            r"\b(eye|eyes|optical|optometr\w*|ophthalm\w*|netralaya|vision|lasik|cataract)\b",
            re.I,
        ),
    ),
    (
        "excluded_diagnostic_lab_name",
        re.compile(
            r"\b(diagnostic\w*|pathology|lab\b|laboratory|scan\s+cent(?:re|er)|imaging|mri|ct\s+scan|ultrasound|x[\s-]?ray|xray)\b",
            re.I,
        ),
    ),
    (
        "excluded_rehab_hospice_name",
        re.compile(
            r"\b(rehab\w*|hospice|palliative|de[\s-]?addiction|physiotherap\w*)\b",
            re.I,
        ),
    ),
    (
        "excluded_ambiguous_specialty_name",
        re.compile(
            r"\b(skin|hair|cosmetic|laser|derma\w*|aesthetic|tricholog\w*|beauty|spa|fertility|ivf)\b",
            re.I,
        ),
    ),
)

_AMBIGUOUS_SPECIALTY_NAME_RE = re.compile(
    r"\b(maternity|gynaec\w*|gynec\w*|obstetric\w*|motherhood|women|children|pediatric|paediatric|"
    r"kids|baby|neonatal|cradle|opd|polyclinic|dispensary|nursing\s+home|ent\b|ortho\w*|"
    r"cardiac|heart|neuro\w*|cancer|oncolog\w*|dialysis|kidney|renal|urolog\w*|spine|joint|knee)\b",
    re.I,
)

_CLINIC_ONLY_NAME_RE = re.compile(r"\bclinic\b", re.I)
_HOSPITAL_OVERRIDE_NAME_RE = re.compile(
    r"\b(hospital|medical\s+college|aiims|all\s+india\s+institute\s+of\s+medical\s+sciences|"
    r"community\s+health\s+cent(?:re|er)|primary\s+health\s+cent(?:re|er)|"
    r"sub[\s-]?district\s+hospital|district\s+hospital|\bchc\b|\bphc\b)\b",
    re.I,
)

_MULTI_OR_GENERAL_OVERRIDE_RE = re.compile(
    r"\b(multi[\s-]?special(?:i)?ty|general\s+hospital|district\s+hospital|"
    r"medical\s+college|aiims|all\s+india\s+institute\s+of\s+medical\s+sciences)\b",
    re.I,
)

# Tags that represent plausible public primary/community centres ONLY in a secondary review pool.
_PUBLIC_CENTRE_NAME_RE = re.compile(
    r"\b(primary\s+health\s+cent(?:re|er)|community\s+health\s+cent(?:re|er)|"
    r"sub[\s-]?district\s+hospital|district\s+hospital|taluk(?:a)?\s+hospital|sdh\b|\bchc\b|\bphc\b)\b",
    re.I,
)


@dataclass
class RawFacilityRecord:
    """Original unaltered values read from a workbook row."""

    source_file: str
    source_sheet: str
    row_number: int
    raw_facility_id: Any = None
    raw_name: Any = None
    raw_name_latin: Any = None
    raw_country: Any = None
    raw_state: Any = None
    raw_district: Any = None
    raw_subdistrict: Any = None
    raw_latitude: Any = None
    raw_longitude: Any = None
    raw_amenity: Any = None
    raw_healthcare: Any = None
    raw_geometry_type: Any = None
    raw_scenario_level: Any = None

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "source_sheet": self.source_sheet,
            "row_number": self.row_number,
            "facility_id": "" if self.raw_facility_id is None else str(self.raw_facility_id),
            "name": "" if self.raw_name is None else str(self.raw_name),
            "name_latin": "" if self.raw_name_latin is None else str(self.raw_name_latin),
            "country": "" if self.raw_country is None else str(self.raw_country),
            "state": "" if self.raw_state is None else str(self.raw_state),
            "district": "" if self.raw_district is None else str(self.raw_district),
            "subdistrict": "" if self.raw_subdistrict is None else str(self.raw_subdistrict),
            "latitude": "" if self.raw_latitude is None else str(self.raw_latitude),
            "longitude": "" if self.raw_longitude is None else str(self.raw_longitude),
            "amenity": "" if self.raw_amenity is None else str(self.raw_amenity),
            "healthcare": "" if self.raw_healthcare is None else str(self.raw_healthcare),
            "geometry_type": "" if self.raw_geometry_type is None else str(self.raw_geometry_type),
            "facility_level_scenario": (
                "" if self.raw_scenario_level is None else str(self.raw_scenario_level)
            ),
        }


@dataclass
class NormalizedFacilityRecord:
    """Normalized hospital candidate retaining full raw source values for auditability."""

    source_id: str
    external_id: str
    name: str
    name_norm: str
    name_latin: str
    facility_type: str
    country: str
    state: str
    state_norm: str
    state_code: str
    district: str
    district_norm: str
    subdistrict: str
    latitude: Optional[float]
    longitude: Optional[float]
    amenity_tokens: tuple[str, ...]
    healthcare_tokens: tuple[str, ...]
    geometry_type: str
    verification_status: str = VerificationStatus.UNAVAILABLE.value
    data_label: str = ""
    coord_issue: str = ""
    coord_detail: str = ""
    state_issue: str = ""
    state_detail: str = ""
    warnings: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    def to_preview_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "external_id": self.external_id,
            "name": self.name,
            "name_norm": self.name_norm,
            "name_latin": self.name_latin,
            "facility_type": self.facility_type,
            "state": self.state,
            "state_code": self.state_code,
            "district": self.district,
            "subdistrict": self.subdistrict,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "amenity_tags": list(self.amenity_tokens),
            "healthcare_tags": list(self.healthcare_tokens),
            "verification_status": self.verification_status,
            "warnings": list(self.warnings),
            "raw_source": self.raw,
        }


@dataclass
class ClassificationResult:
    """Explicit eligibility decision for a facility row."""

    status: str  # "eligible" | "excluded" | "quarantined"
    reason: str
    detail: str


@dataclass
class EvaluatedRow:
    """Combined normalized row and eligibility decision."""

    raw: RawFacilityRecord
    normalized: NormalizedFacilityRecord
    decision: ClassificationResult


@dataclass
class SyntheticAuditSummary:
    """Read-only summary of demonstration-only synthetic sheets (never imported)."""

    source_file: str
    data_label: str = DEMONSTRATION_DATA_LABEL
    verification_status: str = VerificationStatus.SIMULATED.value
    imported: bool = False
    capabilities_rows: int = 0
    resources_rows: int = 0
    missing_sheets: list[str] = field(default_factory=list)
    duplicate_capabilities_ids_count: int = 0
    duplicate_resources_ids_count: int = 0
    blank_capabilities_ids_count: int = 0
    blank_resources_ids_count: int = 0
    antivenom_capability_counts: dict[str, int] = field(default_factory=dict)
    emergency_capability_counts: dict[str, int] = field(default_factory=dict)
    blood_bank_capability_counts: dict[str, int] = field(default_factory=dict)
    icu_capability_counts: dict[str, int] = field(default_factory=dict)
    invalid_capability_flags: dict[str, int] = field(default_factory=dict)
    antivenom_vials_positive_rows: int = 0
    antivenom_vials_zero_rows: int = 0
    antivenom_vials_negative_rows: int = 0
    antivenom_vials_missing_rows: int = 0
    antivenom_vials_non_numeric_rows: int = 0
    missing_resource_values: dict[str, int] = field(default_factory=dict)
    non_numeric_resource_values: dict[str, int] = field(default_factory=dict)
    negative_resource_values: dict[str, int] = field(default_factory=dict)
    cross_sheet_contradictions: dict[str, int] = field(default_factory=dict)
    id_mismatches: dict[str, int] = field(default_factory=dict)
    sample_issues: list[dict[str, Any]] = field(default_factory=list)
    note: str = (
        "All synthetic capabilities, beds, ICU, emergency, blood, and ASV values are "
        "DEMONSTRATION DATA only. They are excluded from import and clinical scoring."
    )


@dataclass
class SourceDryRunSummary:
    """Per-workbook dry-run evaluation summary."""

    source_file: str
    source_sheet: str
    source_id: str
    total_rows: int = 0
    eligible_count: int = 0
    excluded_count: int = 0
    quarantined_count: int = 0
    duplicate_external_id_count: int = 0
    possible_name_location_duplicate_groups: int = 0
    possible_name_location_duplicate_rows: int = 0
    missing_name_count: int = 0
    missing_coordinates_count: int = 0
    incomplete_coordinates_count: int = 0
    invalid_coordinates_count: int = 0
    missing_state_count: int = 0
    invalid_state_count: int = 0
    missing_district_count: int = 0
    missing_subdistrict_count: int = 0
    excluded_by_reason: dict[str, int] = field(default_factory=dict)
    quarantined_by_reason: dict[str, int] = field(default_factory=dict)
    eligible_by_state: dict[str, int] = field(default_factory=dict)
    eligible_by_facility_type: dict[str, int] = field(default_factory=dict)
    sample_eligible: list[dict[str, Any]] = field(default_factory=list)
    sample_excluded: list[dict[str, Any]] = field(default_factory=list)
    sample_quarantined: list[dict[str, Any]] = field(default_factory=list)
    sample_duplicate_ids: list[dict[str, Any]] = field(default_factory=list)
    sample_possible_duplicates: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class IdentityPreparationRow:
    """One source OSM identifier's identity-preparation result."""

    external_id: str
    source_id: str
    canonical_hospital_id: Optional[str] = None
    identity_status: str = "UNMATCHED"
    alias_status: str = "UNMATCHED"
    disposition: str = "UNMATCHED"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class IdentityPreparationSummary:
    """Deterministic, read-only summary of explicit canonical identity mappings."""

    approved_count: int = 0
    pending_count: int = 0
    rejected_count: int = 0
    unmatched_count: int = 0
    quarantined_count: int = 0
    rows: list[IdentityPreparationRow] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DryRunReport:
    """Aggregate dry-run report across all inspected hospital workbooks."""

    generated_at: str
    mode: str = "DRY_RUN_ONLY"
    database_modified: bool = False
    synthetic_resources_imported: bool = False
    hospital_master: Optional[SourceDryRunSummary] = None
    health_facilities: Optional[SourceDryRunSummary] = None
    synthetic_audit: Optional[SyntheticAuditSummary] = None
    identity_preparation: Optional[IdentityPreparationSummary] = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def prepare_identity_mappings(
    external_ids: Iterable[str],
    *,
    source_id: str,
    identity_mappings: Optional[Iterable[dict[str, Any]]] = None,
) -> IdentityPreparationSummary:
    """Prepare source identity disposition from explicit approved/pending/rejected mappings only.

    This function performs no database access or inference. Unknown source identifiers are
    reported separately and never become canonical or trusted records.
    """
    clean_source = str(source_id or "").strip()
    if not clean_source:
        raise ValidationError("source_id is required for identity preparation.")

    mapping_by_external: dict[str, dict[str, Any]] = {}
    for mapping in identity_mappings or []:
        if not isinstance(mapping, dict):
            raise ValidationError("Each identity mapping must be a dictionary.")
        mapping_source = str(mapping.get("source_id") or "").strip()
        external = str(mapping.get("external_id") or "").strip()
        if mapping_source != clean_source or not external:
            continue
        if external in mapping_by_external:
            raise ValidationError(f"Duplicate identity mapping for {external}.")
        identity_status = str(mapping.get("identity_status") or "PENDING").strip().upper()
        alias_status = str(mapping.get("alias_status") or "PENDING").strip().upper()
        canonical_id = str(mapping.get("canonical_hospital_id") or "").strip()
        if identity_status not in {"PENDING", "APPROVED", "REJECTED"}:
            raise ValidationError("identity_status must be PENDING, APPROVED, or REJECTED.")
        if alias_status not in {"PENDING", "APPROVED", "REJECTED", "HISTORICAL"}:
            raise ValidationError("Invalid alias_status.")
        if identity_status == "APPROVED" and alias_status != "APPROVED":
            raise ValidationError("APPROVED identity mappings require an APPROVED alias.")
        if identity_status == "APPROVED" and not canonical_id:
            raise ValidationError("APPROVED identity mappings require canonical_hospital_id.")
        mapping_by_external[external] = {
            "canonical_hospital_id": canonical_id or None,
            "identity_status": identity_status,
            "alias_status": alias_status,
        }

    rows: list[IdentityPreparationRow] = []
    approved = pending = rejected = unmatched = quarantined = 0
    unique_ids = sorted({str(ext or "").strip() for ext in external_ids if str(ext or "").strip()})
    for external in unique_ids:
        mapping = mapping_by_external.get(external)
        if mapping is None:
            disposition = "UNMATCHED"
            reason = "No explicit canonical identity mapping exists."
            unmatched += 1
            quarantined += 1
            canonical_id = None
            identity_status = "UNMATCHED"
            alias_status = "UNMATCHED"
        else:
            canonical_id = mapping["canonical_hospital_id"]
            identity_status = mapping["identity_status"]
            alias_status = mapping["alias_status"]
            if identity_status == "APPROVED" and alias_status == "APPROVED":
                disposition = "APPROVED"
                reason = "Explicit approved canonical identity and approved source alias."
                approved += 1
            elif identity_status == "REJECTED" or alias_status == "REJECTED":
                disposition = "REJECTED"
                reason = "Identity or alias is explicitly rejected."
                rejected += 1
                quarantined += 1
            else:
                disposition = "PENDING"
                reason = "Identity or alias remains pending human approval."
                pending += 1
                quarantined += 1
        rows.append(IdentityPreparationRow(
            external_id=external,
            source_id=clean_source,
            canonical_hospital_id=canonical_id,
            identity_status=identity_status,
            alias_status=alias_status,
            disposition=disposition,
            reason=reason,
        ))

    return IdentityPreparationSummary(
        approved_count=approved,
        pending_count=pending,
        rejected_count=rejected,
        unmatched_count=unmatched,
        quarantined_count=quarantined,
        rows=rows,
    )


# ---------------------------------------------------------------------------
# Workbook reading
# ---------------------------------------------------------------------------


def _require_columns(headers: tuple[Any, ...], required: tuple[str, ...], sheet_name: str) -> dict[str, int]:
    col_map: dict[str, int] = {}
    for idx, header in enumerate(headers):
        if header is not None:
            col_map[str(header).strip()] = idx
    missing = [col for col in required if col not in col_map]
    if missing:
        raise ValidationError(f"Sheet {sheet_name!r} is missing required columns: {missing}")
    return col_map


def _cell(row: tuple[Any, ...], col_map: dict[str, int], name: str) -> Any:
    idx = col_map.get(name)
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def iter_hospital_master_rows(
    workbook_path: Path | str,
    sheet_name: str = HOSPITAL_MASTER_SHEET,
    *,
    workbook: Optional[openpyxl.Workbook] = None,
) -> Iterator[RawFacilityRecord]:
    """Stream rows from the Hospital Master worksheet without modifying anything.

    ``HOSPITAL_MASTER_OPTIONAL_COLUMNS`` (currently ``facility_level_scenario``)
    are read for audit visibility when present, but are NOT required and are
    never used for eligibility filtering or clinical scoring.

    When ``workbook`` is supplied, the caller retains ownership and must close it.
    """
    path = Path(workbook_path)
    owns_wb = workbook is None
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True) if owns_wb else workbook
    try:
        if sheet_name not in wb.sheetnames:
            raise ValidationError(f"Worksheet {sheet_name!r} not found in {path.name}.")
        ws = wb[sheet_name]
        row_iter = ws.iter_rows(values_only=True)
        headers = next(row_iter, None)
        if not headers:
            raise ValidationError(f"Worksheet {sheet_name!r} in {path.name} is empty.")
        cols = _require_columns(headers, HOSPITAL_MASTER_REQUIRED_COLUMNS, sheet_name)
        has_scenario_col = all(col in cols for col in HOSPITAL_MASTER_OPTIONAL_COLUMNS)
        for row_number, row in enumerate(row_iter, start=2):
            yield RawFacilityRecord(
                source_file=path.name,
                source_sheet=sheet_name,
                row_number=row_number,
                raw_facility_id=_cell(row, cols, "facility_id"),
                raw_name=_cell(row, cols, "facility_name"),
                raw_name_latin=_cell(row, cols, "facility_name_latin"),
                raw_country=_cell(row, cols, "country"),
                raw_state=_cell(row, cols, "state_or_UT"),
                raw_district=_cell(row, cols, "district_or_area"),
                raw_subdistrict=_cell(row, cols, "subdistrict_or_block"),
                raw_latitude=_cell(row, cols, "latitude"),
                raw_longitude=_cell(row, cols, "longitude"),
                raw_amenity=_cell(row, cols, "osm_amenity_tag"),
                raw_healthcare=_cell(row, cols, "osm_healthcare_tag"),
                raw_geometry_type=None,
                raw_scenario_level=(
                    _cell(row, cols, "facility_level_scenario") if has_scenario_col else None
                ),
            )
    finally:
        if owns_wb:
            wb.close()


def iter_health_facilities_rows(
    workbook_path: Path | str, sheet_name: str = HEALTH_FACILITIES_SHEET
) -> Iterator[RawFacilityRecord]:
    """Stream rows from the Health Facilities worksheet without modifying anything."""
    path = Path(workbook_path)
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet_name not in wb.sheetnames:
            raise ValidationError(f"Worksheet {sheet_name!r} not found in {path.name}.")
        ws = wb[sheet_name]
        row_iter = ws.iter_rows(values_only=True)
        headers = next(row_iter, None)
        if not headers:
            raise ValidationError(f"Worksheet {sheet_name!r} in {path.name} is empty.")
        cols = _require_columns(headers, HEALTH_FACILITIES_REQUIRED_COLUMNS, sheet_name)
        for row_number, row in enumerate(row_iter, start=2):
            yield RawFacilityRecord(
                source_file=path.name,
                source_sheet=sheet_name,
                row_number=row_number,
                raw_facility_id=_cell(row, cols, "id"),
                raw_name=_cell(row, cols, "name"),
                raw_name_latin=_cell(row, cols, "name_latin"),
                raw_country=_cell(row, cols, "adm0_name"),
                raw_state=_cell(row, cols, "adm1_name"),
                raw_district=_cell(row, cols, "adm2_name"),
                raw_subdistrict=_cell(row, cols, "adm3_name"),
                raw_latitude=_cell(row, cols, "latitude"),
                raw_longitude=_cell(row, cols, "longitude"),
                raw_amenity=_cell(row, cols, "amenity"),
                raw_healthcare=_cell(row, cols, "healthcare"),
                raw_geometry_type=_cell(row, cols, "geometry_type"),
                raw_scenario_level=None,
            )
    finally:
        wb.close()


_SYNTHETIC_NUMERIC_COLUMNS = (
    "total_beds_capacity_simulated",
    "general_beds_occupied_simulated",
    "general_beds_available_simulated",
    "icu_beds_capacity_simulated",
    "icu_beds_occupied_simulated",
    "icu_beds_available_simulated",
    "ventilators_capacity_simulated",
    "ventilators_in_use_simulated",
    "ventilators_available_simulated",
    "oxygen_beds_capacity_simulated",
    "oxygen_beds_in_use_simulated",
    "oxygen_beds_available_simulated",
    "emergency_spaces_capacity_simulated",
    "emergency_spaces_occupied_simulated",
    "emergency_spaces_available_simulated",
    "blood_units_available_simulated",
    "antivenom_vials_available_simulated",
    "dialysis_machines_capacity_simulated",
    "dialysis_slots_available_simulated",
    "operating_theatres_simulated",
    "ambulances_total_simulated",
    "ambulances_available_simulated",
    "pediatric_beds_capacity_simulated",
    "pediatric_beds_available_simulated",
)

_SYNTHETIC_CAPACITY_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("general_beds_available_simulated", "total_beds_capacity_simulated", "general_beds_available_gt_total_capacity"),
    ("general_beds_occupied_simulated", "total_beds_capacity_simulated", "general_beds_occupied_gt_total_capacity"),
    ("icu_beds_available_simulated", "icu_beds_capacity_simulated", "icu_beds_available_gt_capacity"),
    ("icu_beds_occupied_simulated", "icu_beds_capacity_simulated", "icu_beds_occupied_gt_capacity"),
    ("ventilators_available_simulated", "ventilators_capacity_simulated", "ventilators_available_gt_capacity"),
    ("ventilators_in_use_simulated", "ventilators_capacity_simulated", "ventilators_in_use_gt_capacity"),
    ("oxygen_beds_available_simulated", "oxygen_beds_capacity_simulated", "oxygen_beds_available_gt_capacity"),
    ("oxygen_beds_in_use_simulated", "oxygen_beds_capacity_simulated", "oxygen_beds_in_use_gt_capacity"),
    ("emergency_spaces_available_simulated", "emergency_spaces_capacity_simulated", "emergency_spaces_available_gt_capacity"),
    ("emergency_spaces_occupied_simulated", "emergency_spaces_capacity_simulated", "emergency_spaces_occupied_gt_capacity"),
    ("dialysis_slots_available_simulated", "dialysis_machines_capacity_simulated", "dialysis_slots_available_gt_capacity"),
    ("ambulances_available_simulated", "ambulances_total_simulated", "ambulances_available_gt_total"),
    ("pediatric_beds_available_simulated", "pediatric_beds_capacity_simulated", "pediatric_beds_available_gt_capacity"),
)


def _normalize_yes_no_unknown(raw_value: Any) -> str:
    """Normalize Yes/No/Unknown synthetic flags without mutating original evidence."""
    if raw_value is None:
        return "<EMPTY>"
    if isinstance(raw_value, bool):
        return "Yes" if raw_value else "No"
    text = _clean_text(raw_value)
    if not text:
        return "<EMPTY>"
    low = text.lower()
    if low == "yes":
        return "Yes"
    if low == "no":
        return "No"
    if low == "unknown":
        return "Unknown"
    return "<INVALID>"


def _normalize_icu_flag(raw_value: Any) -> str:
    """Normalize ICU boolean/text flags (True/False/Unknown) without altering raw data."""
    if raw_value is None:
        return "<EMPTY>"
    if isinstance(raw_value, bool):
        return "True" if raw_value else "False"
    text = _clean_text(raw_value)
    if not text:
        return "<EMPTY>"
    low = text.lower()
    if low in {"true", "yes"}:
        return "True"
    if low in {"false", "no"}:
        return "False"
    if low == "unknown":
        return "Unknown"
    return "<INVALID>"


def _parse_audit_number(raw_value: Any) -> tuple[Optional[float], str]:
    """Parse a synthetic numeric cell, distinguishing missing, non-numeric, and negative."""
    if raw_value is None:
        return None, "missing"
    if isinstance(raw_value, bool):
        return None, "non_numeric"
    if isinstance(raw_value, str) and not raw_value.strip():
        return None, "missing"
    num = _to_number(raw_value)
    if num is None:
        return None, "non_numeric"
    if num < 0:
        return num, "negative"
    return num, "ok"


def _normalize_audit_facility_id(raw_value: Any) -> str:
    text = _clean_text(raw_value)
    if not text:
        return ""
    return normalize_osm_external_id(text) or text


_CAP_YNU_TO_CODE = {"<EMPTY>": 0, "No": 1, "Yes": 2, "Unknown": 3, "<INVALID>": 4}
_CAP_CODE_TO_YNU = ("<EMPTY>", "No", "Yes", "Unknown", "<INVALID>")
_CAP_ICU_TO_CODE = {"<EMPTY>": 0, "False": 1, "True": 2, "Unknown": 3, "<INVALID>": 4}
_CAP_CODE_TO_ICU = ("<EMPTY>", "False", "True", "Unknown", "<INVALID>")
_CAP_CODE_TO_RAW_YNU = (None, "No", "Yes", "Unknown", None)
_CAP_CODE_TO_RAW_ICU = (None, False, True, "Unknown", None)


def _pack_cap_flags(ed: str, asv: str, bb: str, icu: str) -> int:
    return (
        _CAP_YNU_TO_CODE[ed]
        | (_CAP_YNU_TO_CODE[asv] << 3)
        | (_CAP_YNU_TO_CODE[bb] << 6)
        | (_CAP_ICU_TO_CODE[icu] << 9)
    )


def _unpack_cap_flags(packed: int) -> tuple[str, str, str, str]:
    return (
        _CAP_CODE_TO_YNU[packed & 0x7],
        _CAP_CODE_TO_YNU[(packed >> 3) & 0x7],
        _CAP_CODE_TO_YNU[(packed >> 6) & 0x7],
        _CAP_CODE_TO_ICU[(packed >> 9) & 0x7],
    )


def _is_canonical_raw_cap(raw_ed: Any, raw_asv: Any, raw_bb: Any, raw_icu: Any, packed: int) -> bool:
    return (
        raw_ed == _CAP_CODE_TO_RAW_YNU[packed & 0x7]
        and raw_asv == _CAP_CODE_TO_RAW_YNU[(packed >> 3) & 0x7]
        and raw_bb == _CAP_CODE_TO_RAW_YNU[(packed >> 6) & 0x7]
        and (
            (raw_icu is _CAP_CODE_TO_RAW_ICU[(packed >> 9) & 0x7])
            if isinstance(_CAP_CODE_TO_RAW_ICU[(packed >> 9) & 0x7], bool)
            else raw_icu == _CAP_CODE_TO_RAW_ICU[(packed >> 9) & 0x7]
        )
        and type(raw_ed) is type(_CAP_CODE_TO_RAW_YNU[packed & 0x7])
        and type(raw_asv) is type(_CAP_CODE_TO_RAW_YNU[(packed >> 3) & 0x7])
        and type(raw_bb) is type(_CAP_CODE_TO_RAW_YNU[(packed >> 6) & 0x7])
        and type(raw_icu) is type(_CAP_CODE_TO_RAW_ICU[(packed >> 9) & 0x7])
    )


def _remember_raw_id(raw_id_by_norm: dict[str, str], norm_id: str, raw_fid: Any) -> None:
    raw_str = str(raw_fid)
    default_raw = norm_id[4:] if norm_id.startswith("osm:") else norm_id
    if raw_str != default_raw:
        raw_id_by_norm.setdefault(norm_id, raw_str)


def _restore_raw_id(raw_id_by_norm: dict[str, str], norm_id: str) -> str:
    if norm_id in raw_id_by_norm:
        return raw_id_by_norm[norm_id]
    return norm_id[4:] if norm_id.startswith("osm:") else norm_id


def audit_synthetic_sheets(
    workbook_path: Path | str,
    *,
    sample_limit: int = 25,
    workbook: Optional[openpyxl.Workbook] = None,
    master_ids: Optional[set[str]] = None,
) -> SyntheticAuditSummary:
    """Audit demonstration-only synthetic capability/resource sheets without modifying data.

    When ``workbook`` is supplied, the caller retains ownership and must close it.
    When ``master_ids`` is supplied, ``Hospital Master`` is not re-scanned.
    """
    path = Path(workbook_path)
    summary = SyntheticAuditSummary(source_file=path.name)
    owns_wb = workbook is None
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True) if owns_wb else workbook
    try:
        cap_flags_by_id: dict[str, int] = {}
        raw_cap_overrides: dict[str, tuple[Any, Any, Any, Any]] = {}
        cap_first_row: dict[str, int] = {}
        res_first_row: dict[str, int] = {}
        raw_id_by_norm: dict[str, str] = {}
        ed_counts: Counter[str] = Counter()
        asv_counts: Counter[str] = Counter()
        bb_counts: Counter[str] = Counter()
        icu_counts: Counter[str] = Counter()
        invalid_flags: Counter[str] = Counter()
        missing_vals: Counter[str] = Counter()
        non_numeric_vals: Counter[str] = Counter()
        negative_vals: Counter[str] = Counter()
        contradictions: Counter[str] = Counter()
        sample_issues: list[dict[str, Any]] = []

        def _record_issue(
            sheet: str,
            row_number: Optional[int],
            issue: str,
            *,
            raw_facility_id: Any = None,
            field_name: str = "",
            raw_value: Any = None,
            raw_values: Optional[dict[str, Any]] = None,
        ) -> None:
            if len(sample_issues) >= sample_limit:
                return
            entry: dict[str, Any] = {
                "sheet": sheet,
                "row_number": row_number,
                "facility_id": "" if raw_facility_id is None else str(raw_facility_id),
                "issue": issue,
            }
            if field_name:
                entry["field"] = field_name
            if raw_value is not None:
                entry["raw_value"] = raw_value
            if raw_values is not None:
                entry["raw_values"] = raw_values
            sample_issues.append(entry)

        # Explicitly report missing required synthetic worksheets
        has_caps = SYNTHETIC_CAPABILITIES_SHEET in wb.sheetnames
        has_res = SYNTHETIC_RESOURCES_SHEET in wb.sheetnames
        if not has_caps:
            summary.missing_sheets.append(SYNTHETIC_CAPABILITIES_SHEET)
            _record_issue(SYNTHETIC_CAPABILITIES_SHEET, None, "missing_sheet")
        if not has_res:
            summary.missing_sheets.append(SYNTHETIC_RESOURCES_SHEET)
            _record_issue(SYNTHETIC_RESOURCES_SHEET, None, "missing_sheet")

        # Collect Hospital Master IDs for cross-sheet reconciliation when not provided
        if master_ids is None and HOSPITAL_MASTER_SHEET in wb.sheetnames:
            ws_m = wb[HOSPITAL_MASTER_SHEET]
            it_m = ws_m.iter_rows(values_only=True)
            hdr_m = next(it_m, None)
            if hdr_m:
                m_cols = {str(h).strip(): i for i, h in enumerate(hdr_m) if h is not None}
                if "facility_id" in m_cols:
                    fid_idx_m = m_cols["facility_id"]
                    master_ids = set()
                    for row in it_m:
                        raw_mid = row[fid_idx_m] if fid_idx_m < len(row) else None
                        norm_mid = _normalize_audit_facility_id(raw_mid)
                        if norm_mid:
                            master_ids.add(norm_mid)
                            _remember_raw_id(raw_id_by_norm, norm_mid, raw_mid)

        if has_caps:
            ws_c = wb[SYNTHETIC_CAPABILITIES_SHEET]
            it_c = ws_c.iter_rows(values_only=True)
            hdr_c = next(it_c, None)
            if hdr_c:
                cc = _require_columns(
                    hdr_c, SYNTHETIC_CAPABILITIES_REQUIRED_COLUMNS, SYNTHETIC_CAPABILITIES_SHEET
                )
                c_fid_idx = cc["facility_id"]
                c_ed_idx = cc["has_emergency_department_scenario"]
                c_asv_idx = cc["has_antivenom_capability_scenario"]
                c_bb_idx = cc["has_blood_bank_scenario"]
                c_icu_idx = cc["has_icu_scenario"]
                for row_number, row in enumerate(it_c, start=2):
                    summary.capabilities_rows += 1
                    row_len = len(row)
                    raw_fid = row[c_fid_idx] if c_fid_idx < row_len else None
                    fid = _normalize_audit_facility_id(raw_fid)
                    raw_ed = row[c_ed_idx] if c_ed_idx < row_len else None
                    raw_asv = row[c_asv_idx] if c_asv_idx < row_len else None
                    raw_bb = row[c_bb_idx] if c_bb_idx < row_len else None
                    raw_icu = row[c_icu_idx] if c_icu_idx < row_len else None

                    ed = _normalize_yes_no_unknown(raw_ed)
                    asv = _normalize_yes_no_unknown(raw_asv)
                    bb = _normalize_yes_no_unknown(raw_bb)
                    icu = _normalize_icu_flag(raw_icu)

                    ed_counts[ed] += 1
                    asv_counts[asv] += 1
                    bb_counts[bb] += 1
                    icu_counts[icu] += 1

                    if ed == "<INVALID>":
                        invalid_flags["has_emergency_department_scenario"] += 1
                        _record_issue(SYNTHETIC_CAPABILITIES_SHEET, row_number, "invalid_capability_flag", raw_facility_id=raw_fid, field_name="has_emergency_department_scenario", raw_value=raw_ed)
                    if asv == "<INVALID>":
                        invalid_flags["has_antivenom_capability_scenario"] += 1
                        _record_issue(SYNTHETIC_CAPABILITIES_SHEET, row_number, "invalid_capability_flag", raw_facility_id=raw_fid, field_name="has_antivenom_capability_scenario", raw_value=raw_asv)
                    if bb == "<INVALID>":
                        invalid_flags["has_blood_bank_scenario"] += 1
                        _record_issue(SYNTHETIC_CAPABILITIES_SHEET, row_number, "invalid_capability_flag", raw_facility_id=raw_fid, field_name="has_blood_bank_scenario", raw_value=raw_bb)
                    if icu == "<INVALID>":
                        invalid_flags["has_icu_scenario"] += 1
                        _record_issue(SYNTHETIC_CAPABILITIES_SHEET, row_number, "invalid_capability_flag", raw_facility_id=raw_fid, field_name="has_icu_scenario", raw_value=raw_icu)

                    if not fid:
                        summary.blank_capabilities_ids_count += 1
                        _record_issue(
                            SYNTHETIC_CAPABILITIES_SHEET,
                            row_number,
                            "blank_facility_id",
                            raw_facility_id=raw_fid,
                        )
                    elif fid in cap_first_row:
                        summary.duplicate_capabilities_ids_count += 1
                        _record_issue(
                            SYNTHETIC_CAPABILITIES_SHEET,
                            row_number,
                            "duplicate_facility_id",
                            raw_facility_id=raw_fid,
                            raw_values={
                                "first_row_number": cap_first_row[fid],
                                "has_emergency_department_scenario": raw_ed,
                                "has_antivenom_capability_scenario": raw_asv,
                                "has_blood_bank_scenario": raw_bb,
                                "has_icu_scenario": raw_icu,
                            },
                        )
                    else:
                        cap_first_row[fid] = row_number
                        _remember_raw_id(raw_id_by_norm, fid, raw_fid)
                        packed = _pack_cap_flags(ed, asv, bb, icu)
                        cap_flags_by_id[fid] = packed
                        if not _is_canonical_raw_cap(raw_ed, raw_asv, raw_bb, raw_icu, packed):
                            raw_cap_overrides[fid] = (raw_ed, raw_asv, raw_bb, raw_icu)

        if has_res:
            ws_r = wb[SYNTHETIC_RESOURCES_SHEET]
            it_r = ws_r.iter_rows(values_only=True)
            hdr_r = next(it_r, None)
            if hdr_r:
                rc = _require_columns(
                    hdr_r, SYNTHETIC_RESOURCES_REQUIRED_COLUMNS, SYNTHETIC_RESOURCES_SHEET
                )
                r_fid_idx = rc["facility_id"]
                numeric_col_specs = [
                    (col, rc[col]) for col in _SYNTHETIC_NUMERIC_COLUMNS if col in rc
                ]
                col_pos = {col: pos for pos, (col, _) in enumerate(numeric_col_specs)}
                pair_specs = [
                    (col_pos[avail_col], col_pos[cap_col], avail_col, cap_col, rc[avail_col], rc[cap_col], issue_key)
                    for avail_col, cap_col, issue_key in _SYNTHETIC_CAPACITY_PAIRS
                    if avail_col in col_pos and cap_col in col_pos
                ]
                asv_pos = col_pos.get("antivenom_vials_available_simulated")
                ed_pos = col_pos.get("emergency_spaces_capacity_simulated")
                bb_pos = col_pos.get("blood_units_available_simulated")
                icu_cap_pos = col_pos.get("icu_beds_capacity_simulated")
                icu_avail_pos = col_pos.get("icu_beds_available_simulated")
                asv_idx = rc.get("antivenom_vials_available_simulated")
                ed_idx = rc.get("emergency_spaces_capacity_simulated")
                bb_idx = rc.get("blood_units_available_simulated")
                icu_cap_idx = rc.get("icu_beds_capacity_simulated")
                icu_avail_idx = rc.get("icu_beds_available_simulated")
                n_cols = len(numeric_col_specs)
                can_record_more = sample_limit > 0

                for row_number, row in enumerate(it_r, start=2):
                    summary.resources_rows += 1
                    row_len = len(row)
                    raw_fid = row[r_fid_idx] if r_fid_idx < row_len else None
                    fid = _normalize_audit_facility_id(raw_fid)

                    if not fid:
                        summary.blank_resources_ids_count += 1
                        _record_issue(
                            SYNTHETIC_RESOURCES_SHEET,
                            row_number,
                            "blank_facility_id",
                            raw_facility_id=raw_fid,
                        )
                    elif fid in res_first_row:
                        summary.duplicate_resources_ids_count += 1
                        _record_issue(
                            SYNTHETIC_RESOURCES_SHEET,
                            row_number,
                            "duplicate_facility_id",
                            raw_facility_id=raw_fid,
                            raw_values={"first_row_number": res_first_row[fid]},
                        )
                    else:
                        res_first_row[fid] = row_number
                        _remember_raw_id(raw_id_by_norm, fid, raw_fid)

                    parsed_list: list[Optional[float]] = [None] * n_cols
                    asv_status = "missing"
                    for pos, (col, c_idx) in enumerate(numeric_col_specs):
                        raw_val = row[c_idx] if c_idx < row_len else None
                        num, num_status = _parse_audit_number(raw_val)
                        parsed_list[pos] = num
                        if pos == asv_pos:
                            asv_status = num_status
                        if num_status == "missing":
                            missing_vals[col] += 1
                        elif num_status == "non_numeric":
                            non_numeric_vals[col] += 1
                            _record_issue(
                                SYNTHETIC_RESOURCES_SHEET,
                                row_number,
                                "non_numeric_resource_value",
                                raw_facility_id=raw_fid,
                                field_name=col,
                                raw_value=raw_val,
                            )
                        elif num_status == "negative":
                            negative_vals[col] += 1
                            contradictions["negative_resource_value"] += 1
                            _record_issue(
                                SYNTHETIC_RESOURCES_SHEET,
                                row_number,
                                "negative_resource_value",
                                raw_facility_id=raw_fid,
                                field_name=col,
                                raw_value=raw_val,
                            )

                    # Available / occupied quantities exceeding capacity
                    for a_pos, c_pos, avail_col, cap_col, a_idx, c_idx, issue_key in pair_specs:
                        avail_val = parsed_list[a_pos]
                        cap_val = parsed_list[c_pos]
                        if avail_val is not None and cap_val is not None and avail_val > cap_val:
                            contradictions[issue_key] += 1
                            if can_record_more and len(sample_issues) < sample_limit:
                                _record_issue(
                                    SYNTHETIC_RESOURCES_SHEET,
                                    row_number,
                                    issue_key,
                                    raw_facility_id=raw_fid,
                                    raw_values={
                                        avail_col: row[a_idx] if a_idx < row_len else None,
                                        cap_col: row[c_idx] if c_idx < row_len else None,
                                    },
                                )

                    asv_vials = parsed_list[asv_pos] if asv_pos is not None else None
                    if asv_vials is None:
                        if asv_status == "non_numeric":
                            summary.antivenom_vials_non_numeric_rows += 1
                        else:
                            summary.antivenom_vials_missing_rows += 1
                    elif asv_vials > 0:
                        summary.antivenom_vials_positive_rows += 1
                    elif asv_vials == 0:
                        summary.antivenom_vials_zero_rows += 1
                    else:
                        summary.antivenom_vials_negative_rows += 1

                    packed = cap_flags_by_id.get(fid)
                    if packed is not None:
                        ed_spaces = parsed_list[ed_pos] if ed_pos is not None else None
                        blood_units = parsed_list[bb_pos] if bb_pos is not None else None
                        icu_cap = parsed_list[icu_cap_pos] if icu_cap_pos is not None else None
                        icu_avail = parsed_list[icu_avail_pos] if icu_avail_pos is not None else None

                        ed_flag, asv_flag, bb_flag, icu_flag = _unpack_cap_flags(packed)
                        need_raw = can_record_more and len(sample_issues) < sample_limit
                        if need_raw:
                            if fid in raw_cap_overrides:
                                r_ed, r_asv, r_bb, r_icu = raw_cap_overrides[fid]
                            else:
                                r_ed = _CAP_CODE_TO_RAW_YNU[packed & 0x7]
                                r_asv = _CAP_CODE_TO_RAW_YNU[(packed >> 3) & 0x7]
                                r_bb = _CAP_CODE_TO_RAW_YNU[(packed >> 6) & 0x7]
                                r_icu = _CAP_CODE_TO_RAW_ICU[(packed >> 9) & 0x7]

                        if ed_spaces is not None:
                            ed_issue = ""
                            if ed_flag == "No" and ed_spaces > 0:
                                ed_issue = "ed_no_but_spaces_gt_0"
                            elif ed_flag == "Yes" and ed_spaces == 0:
                                ed_issue = "ed_yes_but_spaces_eq_0"
                            elif ed_flag == "Unknown" and ed_spaces > 0:
                                ed_issue = "ed_unknown_but_spaces_gt_0"
                            if ed_issue:
                                contradictions[ed_issue] += 1
                                if need_raw and len(sample_issues) < sample_limit:
                                    _record_issue(
                                        SYNTHETIC_RESOURCES_SHEET,
                                        row_number,
                                        ed_issue,
                                        raw_facility_id=raw_fid,
                                        raw_values={
                                            "has_emergency_department_scenario": r_ed,
                                            "emergency_spaces_capacity_simulated": (
                                                row[ed_idx] if ed_idx is not None and ed_idx < row_len else None
                                            ),
                                        },
                                    )

                        if asv_vials is not None:
                            asv_issue = ""
                            if asv_flag == "No" and asv_vials > 0:
                                asv_issue = "asv_no_but_vials_gt_0"
                            elif asv_flag == "Unknown" and asv_vials > 0:
                                asv_issue = "asv_unknown_but_vials_gt_0"
                            elif asv_flag == "Yes" and asv_vials == 0:
                                asv_issue = "asv_yes_but_vials_eq_0"
                            if asv_issue:
                                contradictions[asv_issue] += 1
                                if need_raw and len(sample_issues) < sample_limit:
                                    _record_issue(
                                        SYNTHETIC_RESOURCES_SHEET,
                                        row_number,
                                        asv_issue,
                                        raw_facility_id=raw_fid,
                                        raw_values={
                                            "has_antivenom_capability_scenario": r_asv,
                                            "antivenom_vials_available_simulated": (
                                                row[asv_idx] if asv_idx is not None and asv_idx < row_len else None
                                            ),
                                        },
                                    )

                        if blood_units is not None:
                            bb_issue = ""
                            if bb_flag == "No" and blood_units > 0:
                                bb_issue = "blood_bank_no_but_units_gt_0"
                            elif bb_flag == "Yes" and blood_units == 0:
                                bb_issue = "blood_bank_yes_but_units_eq_0"
                            elif bb_flag == "Unknown" and blood_units > 0:
                                bb_issue = "blood_bank_unknown_but_units_gt_0"
                            if bb_issue:
                                contradictions[bb_issue] += 1
                                if need_raw and len(sample_issues) < sample_limit:
                                    _record_issue(
                                        SYNTHETIC_RESOURCES_SHEET,
                                        row_number,
                                        bb_issue,
                                        raw_facility_id=raw_fid,
                                        raw_values={
                                            "has_blood_bank_scenario": r_bb,
                                            "blood_units_available_simulated": (
                                                row[bb_idx] if bb_idx is not None and bb_idx < row_len else None
                                            ),
                                        },
                                    )

                        if icu_flag == "False" and (
                            (icu_cap is not None and icu_cap > 0)
                            or (icu_avail is not None and icu_avail > 0)
                        ):
                            contradictions["icu_false_but_beds_gt_0"] += 1
                            if need_raw and len(sample_issues) < sample_limit:
                                _record_issue(
                                    SYNTHETIC_RESOURCES_SHEET,
                                    row_number,
                                    "icu_false_but_beds_gt_0",
                                    raw_facility_id=raw_fid,
                                    raw_values={
                                        "has_icu_scenario": r_icu,
                                        "icu_beds_capacity_simulated": (
                                            row[icu_cap_idx] if icu_cap_idx is not None and icu_cap_idx < row_len else None
                                        ),
                                        "icu_beds_available_simulated": (
                                            row[icu_avail_idx] if icu_avail_idx is not None and icu_avail_idx < row_len else None
                                        ),
                                    },
                                )
                        elif icu_flag == "True" and icu_cap is not None and icu_cap == 0:
                            contradictions["icu_true_but_beds_eq_0"] += 1
                            if need_raw and len(sample_issues) < sample_limit:
                                _record_issue(
                                    SYNTHETIC_RESOURCES_SHEET,
                                    row_number,
                                    "icu_true_but_beds_eq_0",
                                    raw_facility_id=raw_fid,
                                    raw_values={
                                        "has_icu_scenario": r_icu,
                                        "icu_beds_capacity_simulated": (
                                            row[icu_cap_idx] if icu_cap_idx is not None and icu_cap_idx < row_len else None
                                        ),
                                    },
                                )

        # Cross-sheet facility ID reconciliation
        cap_ids = cap_first_row.keys()
        res_ids = res_first_row.keys()
        mismatch_sets: list[tuple[str, set[str], str]] = []
        if has_caps and has_res:
            mismatch_sets.append(
                ("capabilities_only_vs_resources", cap_ids - res_ids, SYNTHETIC_CAPABILITIES_SHEET)
            )
            mismatch_sets.append(
                ("resources_only_vs_capabilities", res_ids - cap_ids, SYNTHETIC_RESOURCES_SHEET)
            )
        if master_ids is not None:
            if has_caps:
                mismatch_sets.append(
                    ("capabilities_not_in_master", cap_ids - master_ids, SYNTHETIC_CAPABILITIES_SHEET)
                )
                mismatch_sets.append(
                    ("master_not_in_capabilities", master_ids - cap_ids, HOSPITAL_MASTER_SHEET)
                )
            if has_res:
                mismatch_sets.append(
                    ("resources_not_in_master", res_ids - master_ids, SYNTHETIC_RESOURCES_SHEET)
                )
                mismatch_sets.append(
                    ("master_not_in_resources", master_ids - res_ids, HOSPITAL_MASTER_SHEET)
                )

        id_mismatches: dict[str, int] = {}
        for key, diff_ids, sheet_label in mismatch_sets:
            id_mismatches[key] = len(diff_ids)
            for mid in sorted(diff_ids)[:3]:
                _record_issue(
                    sheet_label,
                    None,
                    key,
                    raw_facility_id=_restore_raw_id(raw_id_by_norm, mid),
                )

        summary.emergency_capability_counts = dict(ed_counts)
        summary.antivenom_capability_counts = dict(asv_counts)
        summary.blood_bank_capability_counts = dict(bb_counts)
        summary.icu_capability_counts = dict(icu_counts)
        summary.invalid_capability_flags = dict(invalid_flags)
        summary.missing_resource_values = dict(missing_vals)
        summary.non_numeric_resource_values = dict(non_numeric_vals)
        summary.negative_resource_values = dict(negative_vals)
        summary.cross_sheet_contradictions = dict(contradictions)
        summary.id_mismatches = id_mismatches
        summary.sample_issues = sample_issues
        return summary
    finally:
        if owns_wb:
            wb.close()


# ---------------------------------------------------------------------------
# Normalization & validation
# ---------------------------------------------------------------------------


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _to_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        num = float(text)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def split_osm_tags(raw_value: Any) -> tuple[str, ...]:
    """Split semicolon-delimited OSM tag strings into normalized lowercase tokens."""
    text = _clean_text(raw_value).lower()
    if not text:
        return ()
    tokens = [tok.strip() for tok in text.split(";") if tok.strip()]
    return tuple(dict.fromkeys(tokens))


def normalize_osm_external_id(raw_id: Any) -> str:
    """Normalize OSM IDs to match live discovery's `osm:{type}/{id}` convention."""
    text = _clean_text(raw_id)
    if not text:
        return ""
    match = _OSM_ID_RE.match(text)
    if not match:
        return ""
    return f"osm:{match.group(1).lower()}/{match.group(2)}"


def normalize_facility_name(raw_name: Any, raw_name_latin: Any) -> tuple[str, str, str, list[str]]:
    """Return (display_name, name_norm, latin_name, warnings) without destroying distinctions."""
    name = _clean_text(raw_name)
    latin = _clean_text(raw_name_latin)
    warnings: list[str] = []

    if name:
        n_norm, source = normalize_hospital_name_key(name, latin)
        if source == "latin":
            warnings.append("primary_name_non_latin_used_latin_for_norm")
        return name, n_norm, latin, warnings

    if latin:
        l_norm, _ = normalize_hospital_name_key(latin)
        warnings.append("used_name_latin_fallback")
        return latin, l_norm, latin, warnings

    return "", "", "", warnings


def validate_raw_coordinates(
    raw_lat: Any, raw_lon: Any
) -> tuple[Optional[float], Optional[float], str, str]:
    """Validate optional coordinates against India's bounding box without fabricating values."""
    lat_empty = raw_lat is None or _clean_text(raw_lat) == ""
    lon_empty = raw_lon is None or _clean_text(raw_lon) == ""
    if lat_empty and lon_empty:
        return None, None, "missing_coordinates", "Both latitude and longitude are missing."
    if lat_empty or lon_empty:
        return None, None, "incomplete_coordinates", "Only one of latitude or longitude is present."

    lat = _to_number(raw_lat)
    lon = _to_number(raw_lon)
    if lat is None or lon is None:
        return (
            None,
            None,
            "invalid_coordinates",
            f"Non-numeric or non-finite coordinates: ({raw_lat!r}, {raw_lon!r}).",
        )
    try:
        valid_lat, valid_lon = validate_coordinates(lat, lon)
    except ValidationError as exc:
        return None, None, "invalid_coordinates", str(exc)
    return valid_lat, valid_lon, "", ""


def infer_facility_type(
    name: str,
    amenity_tokens: tuple[str, ...],
    healthcare_tokens: tuple[str, ...],
    name_latin: str = "",
) -> str:
    """Conservatively infer existing FacilityType enum value from explicit name cues."""
    candidates = [t.lower() for t in (name, name_latin) if t]
    for low in candidates:
        is_aiims = bool(
            re.search(r"\baiims\b", low)
            or "all india institute of medical sciences" in low
        )
        if "medical college" in low or is_aiims:
            if is_aiims or re.search(r"\b(govt|government)\b", low):
                return FacilityType.GOVERNMENT_MEDICAL_COLLEGE.value
            return FacilityType.OTHER.value
        if (
            "sub-district hospital" in low
            or "sub district hospital" in low
            or "taluk hospital" in low
            or "taluka hospital" in low
            or re.search(r"\bsdh\b", low)
        ):
            return FacilityType.SUB_DISTRICT_HOSPITAL.value
        if "district hospital" in low:
            return FacilityType.DISTRICT_HOSPITAL.value
        if (
            "community health centre" in low
            or "community health center" in low
            or re.search(r"\bchc\b", low)
        ):
            return FacilityType.COMMUNITY_HEALTH_CENTRE.value
        if (
            "primary health centre" in low
            or "primary health center" in low
            or re.search(r"\bphc\b", low)
        ):
            return FacilityType.PRIMARY_HEALTH_CENTRE.value
    return FacilityType.OTHER.value


def normalize_facility_row(raw: RawFacilityRecord, *, source_id: str = IMPORT_SOURCE_ID) -> NormalizedFacilityRecord:
    """Normalize a raw workbook row while preserving original source values verbatim."""
    warnings: list[str] = []
    external_id = normalize_osm_external_id(raw.raw_facility_id)
    name, name_norm, latin, name_warnings = normalize_facility_name(raw.raw_name, raw.raw_name_latin)
    warnings.extend(name_warnings)

    country = _clean_text(raw.raw_country)
    raw_state_txt = _clean_text(raw.raw_state)
    state_display = ""
    state_norm = ""
    state_code = ""
    state_issue = ""
    state_detail = ""
    if not raw_state_txt:
        state_issue = "missing_state"
        state_detail = "State / union territory is missing."
    else:
        try:
            state_display, state_norm, state_code = normalize_state(raw_state_txt)
        except ValidationError as exc:
            state_issue = "invalid_state"
            state_detail = str(exc)

    district = _clean_text(raw.raw_district)
    district_norm = norm_name(district) if district else ""
    if not district:
        warnings.append("missing_district")

    subdistrict = _clean_text(raw.raw_subdistrict)
    if not subdistrict:
        warnings.append("missing_subdistrict")

    lat, lon, coord_issue, coord_detail = validate_raw_coordinates(raw.raw_latitude, raw.raw_longitude)
    amenity_tokens = split_osm_tags(raw.raw_amenity)
    healthcare_tokens = split_osm_tags(raw.raw_healthcare)
    facility_type = infer_facility_type(name, amenity_tokens, healthcare_tokens, name_latin=latin)
    geom_type = _clean_text(raw.raw_geometry_type) or (
        "Point" if external_id.startswith("osm:node/") else ""
    )

    return NormalizedFacilityRecord(
        source_id=source_id,
        external_id=external_id,
        name=name,
        name_norm=name_norm,
        name_latin=latin,
        facility_type=facility_type,
        country=country,
        state=state_display,
        state_norm=state_norm,
        state_code=state_code,
        district=district,
        district_norm=district_norm,
        subdistrict=subdistrict,
        latitude=lat,
        longitude=lon,
        amenity_tokens=amenity_tokens,
        healthcare_tokens=healthcare_tokens,
        geometry_type=geom_type,
        verification_status=VerificationStatus.UNAVAILABLE.value,
        data_label="",
        coord_issue=coord_issue,
        coord_detail=coord_detail,
        state_issue=state_issue,
        state_detail=state_detail,
        warnings=warnings,
        raw=raw.to_audit_dict(),
    )


# ---------------------------------------------------------------------------
# Conservative eligibility filtering
# ---------------------------------------------------------------------------


def _is_unreliable_name(name: str, name_norm_val: str) -> bool:
    if not name_norm_val:
        return True
    if len(name_norm_val) < 3:
        return True
    if name_norm_val.isdigit():
        return True
    if name.lower().strip() in _PLACEHOLDER_NAMES or name_norm_val.replace("_", " ") in _PLACEHOLDER_NAMES:
        return True
    return False


def classify_facility(norm: NormalizedFacilityRecord) -> ClassificationResult:
    """Conservatively decide whether a normalized facility is eligible, excluded, or quarantined."""
    # 1. Valid OSM identifier
    if not norm.external_id:
        return ClassificationResult(
            "quarantined",
            "quarantined_invalid_external_id",
            f"Unrecognized or missing OSM facility ID: {norm.raw.get('facility_id')!r}",
        )

    # 2. Tag-based exclusions (evaluated before name quarantine so obvious non-hospitals are excluded cleanly)
    all_tags = set(norm.amenity_tokens) | set(norm.healthcare_tokens)
    has_hospital_tag = "hospital" in all_tags

    for reason, bad_tags in _EXCLUDED_TAG_GROUPS:
        matched = sorted(all_tags & bad_tags)
        if matched:
            return ClassificationResult(
                "excluded",
                reason,
                f"Unsuitable OSM tag(s): {', '.join(matched)}",
            )

    if not has_hospital_tag:
        if all_tags & {"doctors", "doctor", "clinic"}:
            return ClassificationResult(
                "excluded",
                "excluded_doctor_or_clinic_tag",
                f"Ordinary doctor/clinic tag without hospital tag: {sorted(all_tags)}",
            )
        if all_tags & {"health_post", "centre", "primary_health_centre", "primary health centre", "health_centre", "health_center"}:
            return ClassificationResult(
                "excluded",
                "excluded_non_hospital_health_post_or_centre",
                f"Non-hospital health post/centre tag: {sorted(all_tags)}",
            )
        return ClassificationResult(
            "excluded",
            "excluded_non_hospital_tag",
            f"Missing hospital OSM tag: {sorted(all_tags) or ['<EMPTY>']}",
        )

    # Evaluate both primary and Latin names so non-Latin primary names cannot
    # bypass exclusion, quarantine, or public healthcare centre rules.
    names_to_check: list[tuple[str, str]] = []
    if norm.name:
        names_to_check.append(("name", norm.name))
    if norm.name_latin and norm.name_latin != norm.name:
        names_to_check.append(("name_latin", norm.name_latin))

    def _find_match(pattern: re.Pattern[str]) -> Optional[tuple[str, str]]:
        for field_name, text in names_to_check:
            if pattern.search(text):
                return field_name, text
        return None

    # Mixed hospital + ambiguous tag (e.g. hospital+clinic, hospital+centre, hospital+midwife)
    # Exception: compound `hospital;centre` on healthcare tag when name explicitly identifies a public hospital/CHC/PHC.
    mixed_ambiguous = sorted(all_tags & _AMBIGUOUS_MIXED_TAGS)
    if mixed_ambiguous:
        if not (
            mixed_ambiguous == ["centre"]
            and _find_match(_PUBLIC_CENTRE_NAME_RE) is not None
        ):
            return ClassificationResult(
                "quarantined",
                "quarantined_ambiguous_mixed_tag",
                f"Mixed hospital and non-hospital/ambiguous tag(s): {', '.join(mixed_ambiguous)}",
            )

    # 3. Missing or unreliable name
    if not norm.name:
        return ClassificationResult(
            "quarantined",
            "quarantined_missing_name",
            "Both primary name and latinized name are missing.",
        )
    if _is_unreliable_name(norm.name, norm.name_norm):
        return ClassificationResult(
            "quarantined",
            "quarantined_unreliable_name",
            f"Name is too short, placeholder, or non-alphanumeric: {norm.name!r}",
        )

    # 4. Name-based exclusions (even when tagged as hospital in OSM)
    has_multi_or_general_override = _find_match(_MULTI_OR_GENERAL_OVERRIDE_RE) is not None
    for reason, pattern in _EXCLUDED_NAME_PATTERNS:
        hit = _find_match(pattern)
        if hit is not None:
            hit_field, hit_text = hit
            # Only preserve general/district/medical-college facilities if the excluded cue is
            # NOT veterinary/dental/eye/AYUSH/pharmacy (those often contain "Super Speciality").
            if reason == "excluded_ambiguous_specialty_name" and has_multi_or_general_override:
                continue
            source_note = f" via {hit_field}" if hit_field != "name" else ""
            return ClassificationResult(
                "excluded",
                reason,
                f"Name matched conservative exclusion rule ({reason}){source_note}: {hit_text!r}",
            )

    clinic_hit = _find_match(_CLINIC_ONLY_NAME_RE)
    if clinic_hit is not None and _find_match(_HOSPITAL_OVERRIDE_NAME_RE) is None:
        hit_field, hit_text = clinic_hit
        source_note = f" via {hit_field}" if hit_field != "name" else ""
        return ClassificationResult(
            "excluded",
            "excluded_doctor_or_clinic_name",
            f"Name indicates a clinic without hospital designation{source_note}: {hit_text!r}",
        )

    specialty_hit = _find_match(_AMBIGUOUS_SPECIALTY_NAME_RE)
    if specialty_hit is not None and not has_multi_or_general_override:
        hit_field, hit_text = specialty_hit
        source_note = f" via {hit_field}" if hit_field != "name" else ""
        return ClassificationResult(
            "quarantined",
            "quarantined_ambiguous_specialty_name",
            f"Specialty/limited-scope name requires review for emergency snakebite care{source_note}: {hit_text!r}",
        )

    # 5. Country, administrative, and coordinate validation (quarantine — never invent values)
    if norm.country and norm.country.lower() != "india":
        return ClassificationResult(
            "quarantined",
            "quarantined_non_india_country",
            f"Unexpected country value: {norm.country!r}",
        )
    if norm.state_issue:
        return ClassificationResult(
            "quarantined",
            f"quarantined_{norm.state_issue}",
            norm.state_detail,
        )
    if norm.coord_issue:
        return ClassificationResult(
            "quarantined",
            f"quarantined_{norm.coord_issue}",
            norm.coord_detail,
        )

    return ClassificationResult(
        "eligible",
        "eligible_hospital",
        "Plausible hospital / public healthcare facility with valid OSM ID, name, state, and coordinates.",
    )


# ---------------------------------------------------------------------------
# Dry-run evaluation & duplicate detection
# ---------------------------------------------------------------------------


def evaluate_facility_stream(
    records: Iterator[RawFacilityRecord],
    *,
    source_file: str,
    source_sheet: str,
    source_id: str,
    sample_limit: int = 10,
    collect_issues: Optional[list[dict[str, Any]]] = None,
    issue_writer: Optional[Callable[[dict[str, Any]], None]] = None,
    collect_master_ids: Optional[set[str]] = None,
) -> SourceDryRunSummary:
    """Evaluate a stream of raw records purely in memory without writing to SQLite."""
    summary = SourceDryRunSummary(
        source_file=source_file,
        source_sheet=source_sheet,
        source_id=source_id,
    )
    excluded_reasons: Counter[str] = Counter()
    quarantined_reasons: Counter[str] = Counter()
    eligible_states: Counter[str] = Counter()
    eligible_types: Counter[str] = Counter()

    seen_external_ids: dict[str, int] = {}
    name_loc_first: dict[
        tuple[str, str, str],
        tuple[str, int, str, str, str, Optional[float], Optional[float]],
    ] = {}
    name_loc_dup_counts: dict[tuple[str, str, str], int] = {}
    name_loc_dup_members: dict[
        tuple[str, str, str],
        list[tuple[str, int, str, str, str, Optional[float], Optional[float]]],
    ] = {}

    for raw in records:
        summary.total_rows += 1
        norm = normalize_facility_row(raw, source_id=source_id)

        if collect_master_ids is not None:
            raw_mid = norm.external_id or _clean_text(raw.raw_facility_id)
            if raw_mid:
                collect_master_ids.add(raw_mid)

        if not norm.name:
            summary.missing_name_count += 1
        if norm.coord_issue == "missing_coordinates":
            summary.missing_coordinates_count += 1
        elif norm.coord_issue == "incomplete_coordinates":
            summary.incomplete_coordinates_count += 1
        elif norm.coord_issue == "invalid_coordinates":
            summary.invalid_coordinates_count += 1
        if norm.state_issue == "missing_state":
            summary.missing_state_count += 1
        elif norm.state_issue == "invalid_state":
            summary.invalid_state_count += 1
        if not norm.district:
            summary.missing_district_count += 1
        if not norm.subdistrict:
            summary.missing_subdistrict_count += 1

        # Exact OSM ID duplicate detection (never auto-overwrite or silently skip)
        first_row = seen_external_ids.get(norm.external_id) if norm.external_id else None
        if first_row is not None:
            summary.duplicate_external_id_count += 1
            decision = ClassificationResult(
                "quarantined",
                "quarantined_duplicate_external_id",
                f"Duplicate OSM external_id already seen at row {first_row}.",
            )
            if len(summary.sample_duplicate_ids) < sample_limit:
                summary.sample_duplicate_ids.append(
                    {
                        "external_id": norm.external_id,
                        "row_number": raw.row_number,
                        "first_row_number": first_row,
                        "name": norm.name,
                        "state": norm.state or norm.raw.get("state", ""),
                    }
                )
        else:
            if norm.external_id:
                seen_external_ids[norm.external_id] = raw.row_number
            decision = classify_facility(norm)

        if decision.status == "eligible":
            summary.eligible_count += 1
            eligible_states[norm.state] += 1
            eligible_types[norm.facility_type] += 1
            loc_key = (norm.name_norm, norm.state_norm, norm.district_norm)
            member_tuple = (
                norm.external_id,
                raw.row_number,
                norm.name,
                norm.state,
                norm.district,
                norm.latitude,
                norm.longitude,
            )
            first_member = name_loc_first.get(loc_key)
            if first_member is None:
                name_loc_first[loc_key] = member_tuple
            else:
                if loc_key not in name_loc_dup_counts:
                    name_loc_dup_counts[loc_key] = 2
                    name_loc_dup_members[loc_key] = [first_member, member_tuple]
                else:
                    name_loc_dup_counts[loc_key] += 1
                    members = name_loc_dup_members[loc_key]
                    if len(members) < 5:
                        members.append(member_tuple)
            if len(summary.sample_eligible) < sample_limit:
                summary.sample_eligible.append(norm.to_preview_dict())
        elif decision.status == "excluded":
            summary.excluded_count += 1
            excluded_reasons[decision.reason] += 1
            if len(summary.sample_excluded) < sample_limit:
                summary.sample_excluded.append(
                    {
                        "external_id": norm.external_id,
                        "row_number": raw.row_number,
                        "name": norm.name,
                        "reason": decision.reason,
                        "detail": decision.detail,
                        "raw_source": norm.raw,
                    }
                )
            if collect_issues is not None or issue_writer is not None:
                issue = _issue_row(norm, decision)
                if collect_issues is not None:
                    collect_issues.append(issue)
                if issue_writer is not None:
                    issue_writer(issue)
        else:
            summary.quarantined_count += 1
            quarantined_reasons[decision.reason] += 1
            if len(summary.sample_quarantined) < sample_limit:
                summary.sample_quarantined.append(
                    {
                        "external_id": norm.external_id,
                        "row_number": raw.row_number,
                        "name": norm.name,
                        "reason": decision.reason,
                        "detail": decision.detail,
                        "raw_source": norm.raw,
                    }
                )
            if collect_issues is not None or issue_writer is not None:
                issue = _issue_row(norm, decision)
                if collect_issues is not None:
                    collect_issues.append(issue)
                if issue_writer is not None:
                    issue_writer(issue)

    # Flag possible name+location duplicates WITHOUT merging them.
    dup_keys = sorted(
        name_loc_dup_counts.keys(),
        key=lambda k: (-name_loc_dup_counts[k], name_loc_first[k][2].lower()),
    )
    summary.possible_name_location_duplicate_groups = len(dup_keys)
    summary.possible_name_location_duplicate_rows = sum(name_loc_dup_counts.values())
    for key in dup_keys[:sample_limit]:
        first_m = name_loc_first[key]
        summary.sample_possible_duplicates.append(
            {
                "name": first_m[2],
                "state": first_m[3],
                "district": first_m[4],
                "count": name_loc_dup_counts[key],
                "members": [
                    {
                        "external_id": m[0],
                        "row_number": m[1],
                        "name": m[2],
                        "state": m[3],
                        "district": m[4],
                        "latitude": m[5],
                        "longitude": m[6],
                    }
                    for m in name_loc_dup_members[key]
                ],
            }
        )

    summary.excluded_by_reason = dict(excluded_reasons.most_common())
    summary.quarantined_by_reason = dict(quarantined_reasons.most_common())
    summary.eligible_by_state = dict(sorted(eligible_states.items(), key=lambda item: (-item[1], item[0])))
    summary.eligible_by_facility_type = dict(eligible_types.most_common())
    _validate_summary_accounting(summary)
    return summary


def _issue_row(norm: NormalizedFacilityRecord, decision: ClassificationResult) -> dict[str, Any]:
    return {
        "source_file": norm.raw.get("source_file", ""),
        "source_sheet": norm.raw.get("source_sheet", ""),
        "row_number": norm.raw.get("row_number", ""),
        "status": decision.status,
        "reason": decision.reason,
        "detail": decision.detail,
        "external_id": norm.external_id,
        "raw_facility_id": norm.raw.get("facility_id", ""),
        "raw_name": norm.raw.get("name", ""),
        "raw_name_latin": norm.raw.get("name_latin", ""),
        "raw_state": norm.raw.get("state", ""),
        "normalized_state": norm.state,
        "raw_district": norm.raw.get("district", ""),
        "raw_subdistrict": norm.raw.get("subdistrict", ""),
        "raw_amenity": norm.raw.get("amenity", ""),
        "raw_healthcare": norm.raw.get("healthcare", ""),
        "raw_geometry_type": norm.raw.get("geometry_type", ""),
        "raw_latitude": norm.raw.get("latitude", ""),
        "raw_longitude": norm.raw.get("longitude", ""),
    }


def _validate_summary_accounting(summary: SourceDryRunSummary) -> None:
    """Ensure every evaluated source row and reason breakdown reconciles exactly."""
    accounted = summary.eligible_count + summary.excluded_count + summary.quarantined_count
    label = f"{summary.source_file}:{summary.source_sheet}"
    if accounted != summary.total_rows:
        raise ValidationError(
            f"Row accounting mismatch for {label}: "
            f"eligible ({summary.eligible_count}) + excluded ({summary.excluded_count}) + "
            f"quarantined ({summary.quarantined_count}) = {accounted} != total_rows ({summary.total_rows})."
        )
    if sum(summary.excluded_by_reason.values()) != summary.excluded_count:
        raise ValidationError(
            f"Excluded reason breakdown mismatch for {label}: "
            f"{sum(summary.excluded_by_reason.values())} != {summary.excluded_count}."
        )
    if sum(summary.quarantined_by_reason.values()) != summary.quarantined_count:
        raise ValidationError(
            f"Quarantined reason breakdown mismatch for {label}: "
            f"{sum(summary.quarantined_by_reason.values())} != {summary.quarantined_count}."
        )
    dup_reason_count = summary.quarantined_by_reason.get("quarantined_duplicate_external_id", 0)
    if dup_reason_count != summary.duplicate_external_id_count:
        raise ValidationError(
            f"Duplicate OSM ID count mismatch for {label}: "
            f"quarantined_duplicate_external_id ({dup_reason_count}) != "
            f"duplicate_external_id_count ({summary.duplicate_external_id_count})."
        )
    if sum(summary.eligible_by_state.values()) != summary.eligible_count:
        raise ValidationError(
            f"Eligible state breakdown mismatch for {label}: "
            f"{sum(summary.eligible_by_state.values())} != {summary.eligible_count}."
        )
    if sum(summary.eligible_by_facility_type.values()) != summary.eligible_count:
        raise ValidationError(
            f"Eligible facility_type breakdown mismatch for {label}: "
            f"{sum(summary.eligible_by_facility_type.values())} != {summary.eligible_count}."
        )


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via a same-directory temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


class _AtomicCsvIssueStreamWriter:
    """Stream issue rows directly to a sanitized UTF-8 CSV and replace atomically on close."""

    def __init__(self, path: Path | str, fieldnames: list[str] | tuple[str, ...]) -> None:
        self.path = Path(path)
        self.fieldnames = list(fieldnames)
        self._tmp_path: Optional[Path] = None
        self._handle: Any = None
        self._writer: Optional[csv.DictWriter[str]] = None
        self.rows_written = 0

    def __enter__(self) -> "_AtomicCsvIssueStreamWriter":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.stem}_", suffix=".tmp"
        )
        self._tmp_path = Path(tmp_name)
        try:
            self._handle = os.fdopen(fd, "w", newline="", encoding="utf-8")
            self._writer = csv.DictWriter(self._handle, fieldnames=self.fieldnames)
            self._writer.writeheader()
        except Exception:
            if self._handle is not None:
                self._handle.close()
                self._handle = None
            if self._tmp_path.exists():
                self._tmp_path.unlink(missing_ok=True)
            raise
        return self

    def write_row(self, row: dict[str, Any]) -> None:
        if self._writer is None:
            raise RuntimeError("Issue CSV stream writer is not open.")
        self._writer.writerow({k: sanitize_csv_cell(row.get(k, "")) for k in self.fieldnames})
        self.rows_written += 1

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            if self._handle is not None:
                self._handle.close()
                self._handle = None
            if exc_type is None and self._tmp_path is not None:
                os.replace(self._tmp_path, self.path)
            elif self._tmp_path is not None and self._tmp_path.exists():
                self._tmp_path.unlink(missing_ok=True)
        except Exception:
            if self._tmp_path is not None and self._tmp_path.exists():
                self._tmp_path.unlink(missing_ok=True)
            raise
        return False


def _serialize_report_json(report: DryRunReport) -> str:
    """Serialize DryRunReport as strict UTF-8 JSON (rejecting NaN / Infinity)."""
    try:
        return json.dumps(report.to_dict(), indent=2, ensure_ascii=False, allow_nan=False)
    except ValueError as exc:
        raise ValidationError(
            f"Dry-run report contains invalid non-finite numeric values: {exc}"
        ) from exc


def run_dry_run(
    *,
    hospital_workbook: Optional[Path | str] = None,
    health_facilities_workbook: Optional[Path | str] = None,
    sample_limit: int = 10,
    collect_master_issues: Optional[list[dict[str, Any]]] = None,
    collect_health_facilities_issues: Optional[list[dict[str, Any]]] = None,
    master_issues_csv_path: Optional[Path | str] = None,
    health_facilities_issues_csv_path: Optional[Path | str] = None,
    generated_at: Optional[str] = None,
    identity_mappings: Optional[Iterable[dict[str, Any]]] = None,
) -> DryRunReport:
    """Execute a complete read-only dry-run across the supplied Excel workbooks."""
    if generated_at is None:
        timestamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    else:
        timestamp = str(generated_at).strip()
        if not timestamp:
            raise ValidationError("generated_at must be a non-empty timestamp string or None.")

    report = DryRunReport(
        generated_at=timestamp,
        notes=[
            "DRY RUN ONLY: No SQLite database was opened, migrated, inserted into, or updated.",
            "All synthetic capability and resource sheets are audited strictly as DEMONSTRATION DATA and excluded from import.",
            "Possible name+location duplicates are flagged for review and NEVER automatically merged.",
            "Excluded and quarantined rows (including duplicate OSM IDs) can be streamed to formula-sanitized issues CSVs for both Hospital Master and Health Facilities.",
        ],
    )

    if hospital_workbook is not None:
        hw_path = Path(hospital_workbook)
        hw_wb = openpyxl.load_workbook(hw_path, read_only=True, data_only=True)
        try:
            master_ids: set[str] = set()
            if master_issues_csv_path is not None:
                with _AtomicCsvIssueStreamWriter(master_issues_csv_path, _ISSUE_CSV_COLUMNS) as writer:
                    report.hospital_master = evaluate_facility_stream(
                        iter_hospital_master_rows(hw_path, workbook=hw_wb),
                        source_file=hw_path.name,
                        source_sheet=HOSPITAL_MASTER_SHEET,
                        source_id=IMPORT_SOURCE_ID,
                        sample_limit=sample_limit,
                        collect_issues=collect_master_issues,
                        issue_writer=writer.write_row,
                        collect_master_ids=master_ids,
                    )
            else:
                report.hospital_master = evaluate_facility_stream(
                    iter_hospital_master_rows(hw_path, workbook=hw_wb),
                    source_file=hw_path.name,
                    source_sheet=HOSPITAL_MASTER_SHEET,
                    source_id=IMPORT_SOURCE_ID,
                    sample_limit=sample_limit,
                    collect_issues=collect_master_issues,
                    collect_master_ids=master_ids,
                )
            report.synthetic_audit = audit_synthetic_sheets(
                hw_path, workbook=hw_wb, master_ids=master_ids
            )
            if identity_mappings is not None:
                eligible_ids = [
                    str(row["external_id"])
                    for row in (report.hospital_master.sample_eligible if report.hospital_master else [])
                    if str(row.get("external_id") or "").strip()
                ]
                report.identity_preparation = prepare_identity_mappings(
                    eligible_ids,
                    source_id=IMPORT_SOURCE_ID,
                    identity_mappings=identity_mappings,
                )
        finally:
            hw_wb.close()

    if health_facilities_workbook is not None:
        hf_path = Path(health_facilities_workbook)
        if health_facilities_issues_csv_path is not None:
            with _AtomicCsvIssueStreamWriter(
                health_facilities_issues_csv_path, _ISSUE_CSV_COLUMNS
            ) as writer:
                report.health_facilities = evaluate_facility_stream(
                    iter_health_facilities_rows(hf_path),
                    source_file=hf_path.name,
                    source_sheet=HEALTH_FACILITIES_SHEET,
                    source_id=HEALTH_FACILITIES_SOURCE_ID,
                    sample_limit=sample_limit,
                    collect_issues=collect_health_facilities_issues,
                    issue_writer=writer.write_row,
                )
        else:
            report.health_facilities = evaluate_facility_stream(
                iter_health_facilities_rows(hf_path),
                source_file=hf_path.name,
                source_sheet=HEALTH_FACILITIES_SHEET,
                source_id=HEALTH_FACILITIES_SOURCE_ID,
                sample_limit=sample_limit,
                collect_issues=collect_health_facilities_issues,
            )

    return report


# ---------------------------------------------------------------------------
# Report formatting & saving
# ---------------------------------------------------------------------------

_ISSUE_CSV_COLUMNS = [
    "source_file",
    "source_sheet",
    "row_number",
    "status",
    "reason",
    "detail",
    "external_id",
    "raw_facility_id",
    "raw_name",
    "raw_name_latin",
    "raw_state",
    "normalized_state",
    "raw_district",
    "raw_subdistrict",
    "raw_amenity",
    "raw_healthcare",
    "raw_geometry_type",
    "raw_latitude",
    "raw_longitude",
]


def _render_summary_section(title: str, s: SourceDryRunSummary) -> list[str]:
    accounted = s.eligible_count + s.excluded_count + s.quarantined_count
    accounting_status = "MATCH" if accounted == s.total_rows else "MISMATCH"
    lines = [
        f"## {title}",
        "",
        f"- **Source:** `{s.source_file}` → `{s.source_sheet}` (`source_id`: `{s.source_id}`)",
        f"- **Total source rows:** {s.total_rows:,}",
        f"- **Eligible hospital rows:** {s.eligible_count:,}",
        f"- **Excluded rows:** {s.excluded_count:,}",
        f"- **Quarantined rows:** {s.quarantined_count:,}",
        f"- **Row accounting check:** {accounted:,} / {s.total_rows:,} ({accounting_status})",
        f"- **Duplicate OSM IDs (quarantined):** {s.duplicate_external_id_count:,}",
        f"- **Possible name+location duplicate groups (NOT merged):** "
        f"{s.possible_name_location_duplicate_groups:,} groups ({s.possible_name_location_duplicate_rows:,} rows)",
        "",
        "### Data Quality Indicators",
        "",
        "| Metric | Count |",
        "| :--- | ---: |",
        f"| Missing name (both primary and latin) | {s.missing_name_count:,} |",
        f"| Missing coordinates (both lat & lon empty) | {s.missing_coordinates_count:,} |",
        f"| Incomplete coordinates (only one present) | {s.incomplete_coordinates_count:,} |",
        f"| Invalid / out-of-India coordinates | {s.invalid_coordinates_count:,} |",
        f"| Missing state / UT | {s.missing_state_count:,} |",
        f"| Invalid state / UT | {s.invalid_state_count:,} |",
        f"| Missing district | {s.missing_district_count:,} |",
        f"| Missing subdistrict / block | {s.missing_subdistrict_count:,} |",
        "",
        "### Excluded Rows by Reason",
        "",
        "| Reason | Count |",
        "| :--- | ---: |",
    ]
    for reason, cnt in s.excluded_by_reason.items():
        lines.append(f"| `{reason}` | {cnt:,} |")
    if not s.excluded_by_reason:
        lines.append("| *(none)* | 0 |")

    lines.extend(["", "### Quarantined Rows by Reason", "", "| Reason | Count |", "| :--- | ---: |"])
    for reason, cnt in s.quarantined_by_reason.items():
        lines.append(f"| `{reason}` | {cnt:,} |")
    if not s.quarantined_by_reason:
        lines.append("| *(none)* | 0 |")

    lines.extend(["", "### Eligible Facilities by Inferred Type", "", "| Facility Type | Count |", "| :--- | ---: |"])
    for ftype, cnt in s.eligible_by_facility_type.items():
        lines.append(f"| `{ftype}` | {cnt:,} |")

    lines.extend(["", "### State-wise Eligible Hospital Counts", "", "| State / UT | Eligible Hospitals |", "| :--- | ---: |"])
    for st_name, cnt in s.eligible_by_state.items():
        lines.append(f"| {st_name} | {cnt:,} |")
    if not s.eligible_by_state:
        lines.append("| *(none)* | 0 |")

    lines.extend(["", "### Example Normalized Eligible Records", ""])
    for rec in s.sample_eligible[:5]:
        lines.append(
            f"- `{rec['external_id']}` — **{rec['name']}** ({rec['state']}, "
            f"district: {rec['district'] or 'missing'}, "
            f"type: `{rec['facility_type']}`, "
            f"coords: {rec['latitude']}, {rec['longitude']}, "
            f"raw state: `{rec['raw_source']['state']}`, "
            f"status: `{rec['verification_status']}`)"
        )
    if s.sample_duplicate_ids:
        lines.extend(["", "### Sample Duplicate OSM IDs (Quarantined)", ""])
        for dup in s.sample_duplicate_ids[:5]:
            dup_name = _clean_text(dup.get("name")) or "<EMPTY>"
            dup_state = _clean_text(dup.get("state")) or "missing"
            lines.append(
                f"- `{dup['external_id']}` — row {dup['row_number']} "
                f"(first seen at row {dup['first_row_number']}): "
                f"**{dup_name}** ({dup_state})"
            )
    if s.sample_excluded:
        lines.extend(["", "### Sample Excluded Records", ""])
        for rec in s.sample_excluded[:5]:
            rec_name = _clean_text(rec.get("name")) or "<EMPTY>"
            detail = _clean_text(rec.get("detail"))
            lines.append(
                f"- `{rec['external_id'] or '<NO_ID>'}` (row {rec['row_number']}) — "
                f"**{rec_name}** — `{rec['reason']}`: {detail}"
            )
    if s.sample_quarantined:
        lines.extend(["", "### Sample Quarantined Records", ""])
        for rec in s.sample_quarantined[:5]:
            rec_name = _clean_text(rec.get("name")) or "<EMPTY>"
            detail = _clean_text(rec.get("detail"))
            lines.append(
                f"- `{rec['external_id'] or '<NO_ID>'}` (row {rec['row_number']}) — "
                f"**{rec_name}** — `{rec['reason']}`: {detail}"
            )
    if s.sample_possible_duplicates:
        lines.extend(["", "### Sample Possible Name+Location Duplicates (NOT Merged)", ""])
        for grp in s.sample_possible_duplicates[:5]:
            ids = ", ".join(m["external_id"] for m in grp["members"])
            lines.append(
                f"- **{grp['name']}** ({grp['state']} / {grp['district'] or 'missing'}): "
                f"{grp['count']} distinct records (`{ids}`)"
            )
    lines.append("")
    return lines


def format_markdown_report(report: DryRunReport) -> str:
    """Format a human-readable Markdown dry-run audit report."""
    lines = [
        "# SerpentID Hospital Dataset Import — Dry-Run Report",
        "",
        f"- **Generated (UTC):** `{report.generated_at}`",
        f"- **Mode:** `{report.mode}`",
        f"- **Database modified:** `{report.database_modified}`",
        f"- **Synthetic resources imported:** `{report.synthetic_resources_imported}`",
        "",
    ]
    for note in report.notes:
        lines.append(f"> {note}")
    lines.append("")

    if report.hospital_master is not None:
        lines.extend(_render_summary_section("Hospital Master Evaluation", report.hospital_master))

    if report.identity_preparation is not None:
        ip = report.identity_preparation
        lines.extend([
            "",
            "## Canonical Identity Preparation (Explicit Mappings Only)",
            "",
            f"- **Approved and alias-approved:** {ip.approved_count}",
            f"- **Pending:** {ip.pending_count}",
            f"- **Rejected:** {ip.rejected_count}",
            f"- **Unmatched:** {ip.unmatched_count}",
            f"- **Quarantined pending/rejected/unmatched:** {ip.quarantined_count}",
            "- No source identity is inferred, merged, or trusted without an explicit approved canonical mapping.",
        ])

    if report.synthetic_audit is not None:
        sa = report.synthetic_audit
        lines.extend(
            [
                "## Synthetic Resources Audit (DEMONSTRATION DATA — EXCLUDED FROM IMPORT)",
                "",
                f"- **Source:** `{sa.source_file}`",
                f"- **Label:** `{sa.data_label}` | **Status:** `{sa.verification_status}` | **Imported:** `{sa.imported}`",
                f"- **Synthetic Capabilities rows:** {sa.capabilities_rows:,}",
                f"- **Synthetic Resources rows:** {sa.resources_rows:,}",
                f"- **ASV capability scenario counts:** `{sa.antivenom_capability_counts}`",
                f"- **Emergency dept scenario counts:** `{sa.emergency_capability_counts}`",
                f"- **Blood bank scenario counts:** `{sa.blood_bank_capability_counts}`",
                f"- **ICU scenario counts:** `{sa.icu_capability_counts}`",
                f"- **Simulated ASV vials > 0:** {sa.antivenom_vials_positive_rows:,} | **= 0:** {sa.antivenom_vials_zero_rows:,}",
                "",
                "### Cross-Sheet Synthetic Contradictions Detected",
                "",
                "| Contradiction | Count |",
                "| :--- | ---: |",
            ]
        )
        for key, cnt in sorted(sa.cross_sheet_contradictions.items()):
            lines.append(f"| `{key}` | {cnt:,} |")
        if not sa.cross_sheet_contradictions:
            lines.append("| *(none)* | 0 |")
        lines.extend(["", f"*{sa.note}*", ""])

    if report.health_facilities is not None:
        lines.extend(_render_summary_section("Health Facilities Full Workbook Audit", report.health_facilities))

    return "\n".join(lines).rstrip() + "\n"


def save_dry_run_reports(
    report: DryRunReport,
    output_dir: Path | str,
    *,
    master_issues: Optional[Iterable[dict[str, Any]]] = None,
    health_facilities_issues: Optional[Iterable[dict[str, Any]]] = None,
) -> dict[str, Path]:
    """Atomically save Markdown, strict JSON, and optional sanitized issues CSVs under output_dir."""
    if report.hospital_master is not None:
        _validate_summary_accounting(report.hospital_master)
    if report.health_facilities is not None:
        _validate_summary_accounting(report.health_facilities)

    md_content = format_markdown_report(report)
    json_content = _serialize_report_json(report)

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    md_path = out / "hospital_import_dry_run_report.md"
    json_path = out / "hospital_import_dry_run_summary.json"
    saved = {"markdown": md_path, "json": json_path}

    _atomic_write_text(md_path, md_content)
    _atomic_write_text(json_path, json_content)

    if master_issues is not None:
        csv_path = out / "hospital_import_dry_run_issues.csv"
        atomic_write_csv(csv_path, _ISSUE_CSV_COLUMNS, master_issues, sanitize=True)
        saved["issues_csv"] = csv_path

    if health_facilities_issues is not None:
        hf_csv_path = out / "hospital_import_dry_run_health_facilities_issues.csv"
        atomic_write_csv(hf_csv_path, _ISSUE_CSV_COLUMNS, health_facilities_issues, sanitize=True)
        saved["health_facilities_issues_csv"] = hf_csv_path

    return saved
