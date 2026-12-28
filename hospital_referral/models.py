"""Models, constants, validation, and status helpers for the Hospital Referral System."""

import hashlib
import math
import re
import unicodedata
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from serpent_utils import norm_name

DEMONSTRATION_DATA_LABEL = "DEMONSTRATION DATA"
DEFAULT_STALE_AFTER_HOURS = 72


class VerificationStatus(str, Enum):
    VERIFIED = "verified"
    SIMULATED = "simulated"
    UNAVAILABLE = "unavailable"
    OUTDATED = "outdated"


class StockAvailability(str, Enum):
    IN_STOCK = "in_stock"
    LOW_STOCK = "low_stock"
    OUT_OF_STOCK = "out_of_stock"
    UNKNOWN = "unknown"


class FacilityType(str, Enum):
    GOVERNMENT_MEDICAL_COLLEGE = "government_medical_college"
    DISTRICT_HOSPITAL = "district_hospital"
    COMMUNITY_HEALTH_CENTRE = "community_health_centre"
    PRIMARY_HEALTH_CENTRE = "primary_health_centre"
    SUB_DISTRICT_HOSPITAL = "sub_district_hospital"
    PRIVATE_HOSPITAL = "private_hospital"
    TRUST_HOSPITAL = "trust_hospital"
    MILITARY_HOSPITAL = "military_hospital"
    OTHER = "other"


class OwnershipType(str, Enum):
    GOVERNMENT = "government"
    PRIVATE = "private"
    TRUST = "trust"
    PUBLIC_PRIVATE = "public_private"
    UNKNOWN = "unknown"


class SourceType(str, Enum):
    GOVERNMENT = "government"
    HOSPITAL_DIRECT = "hospital_direct"
    NGO = "ngo"
    COMMUNITY_VERIFIED = "community_verified"
    SYNTHETIC_DEMO = "synthetic_demo"
    OTHER = "other"


class ReliabilityLevel(str, Enum):
    OFFICIAL = "official"
    VERIFIED = "verified"
    COMMUNITY = "community"
    SYNTHETIC = "synthetic"
    UNVERIFIED = "unverified"


class ContactType(str, Enum):
    EMERGENCY = "emergency"
    CASUALTY = "casualty"
    ICU = "icu"
    AMBULANCE = "ambulance"
    RECEPTION = "reception"
    PHARMACY = "pharmacy"
    POISON_CONTROL = "poison_control"
    EMAIL = "email"
    WEBSITE = "website"
    OTHER = "other"


class AsvType(str, Enum):
    POLYVALENT = "polyvalent"
    MONOVALENT = "monovalent"
    UNSPECIFIED = "unspecified"


# All 28 states and 8 union territories of India -> (canonical display name, 2-letter code)
INDIAN_STATES_AND_UTS = {
    "andhra pradesh": ("Andhra Pradesh", "AP"),
    "arunachal pradesh": ("Arunachal Pradesh", "AR"),
    "assam": ("Assam", "AS"),
    "bihar": ("Bihar", "BR"),
    "chhattisgarh": ("Chhattisgarh", "CG"),
    "goa": ("Goa", "GA"),
    "gujarat": ("Gujarat", "GJ"),
    "haryana": ("Haryana", "HR"),
    "himachal pradesh": ("Himachal Pradesh", "HP"),
    "jharkhand": ("Jharkhand", "JH"),
    "karnataka": ("Karnataka", "KA"),
    "kerala": ("Kerala", "KL"),
    "madhya pradesh": ("Madhya Pradesh", "MP"),
    "maharashtra": ("Maharashtra", "MH"),
    "manipur": ("Manipur", "MN"),
    "meghalaya": ("Meghalaya", "ML"),
    "mizoram": ("Mizoram", "MZ"),
    "nagaland": ("Nagaland", "NL"),
    "odisha": ("Odisha", "OD"),
    "punjab": ("Punjab", "PB"),
    "rajasthan": ("Rajasthan", "RJ"),
    "sikkim": ("Sikkim", "SK"),
    "tamil nadu": ("Tamil Nadu", "TN"),
    "telangana": ("Telangana", "TS"),
    "tripura": ("Tripura", "TR"),
    "uttar pradesh": ("Uttar Pradesh", "UP"),
    "uttarakhand": ("Uttarakhand", "UK"),
    "west bengal": ("West Bengal", "WB"),
    "andaman and nicobar islands": ("Andaman and Nicobar Islands", "AN"),
    "chandigarh": ("Chandigarh", "CH"),
    "dadra and nagar haveli and daman and diu": (
        "Dadra and Nagar Haveli and Daman and Diu",
        "DN",
    ),
    "delhi": ("Delhi", "DL"),
    "jammu and kashmir": ("Jammu and Kashmir", "JK"),
    "ladakh": ("Ladakh", "LA"),
    "lakshadweep": ("Lakshadweep", "LD"),
    "puducherry": ("Puducherry", "PY"),
}

_STATE_ALIASES = {
    "orissa": "odisha",
    "uttaranchal": "uttarakhand",
    "nct of delhi": "delhi",
    "new delhi": "delhi",
    "pondicherry": "puducherry",
    "andaman nicobar": "andaman and nicobar islands",
    "daman and diu": "dadra and nagar haveli and daman and diu",
    "dadra and nagar haveli": "dadra and nagar haveli and daman and diu",
}

_STATE_BY_CODE = {code: (name, code) for name, code in INDIAN_STATES_AND_UTS.values()}


class HospitalReferralError(Exception):
    """Base exception for the Hospital Referral System data layer."""


class DuplicateRecordError(HospitalReferralError):
    """Raised when inserting or updating a record would violate uniqueness."""


class NotFoundError(HospitalReferralError):
    """Raised when a requested record does not exist."""


class ValidationError(HospitalReferralError):
    """Raised when input data fails schema or domain validation."""


class AuthorisationError(HospitalReferralError):
    """Raised when an authenticated user lacks permission for an administrative action."""


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format (seconds precision)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso_timestamp(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp string to a timezone-aware UTC datetime."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(f"Invalid ISO-8601 timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_state(state: str) -> tuple[str, str, str]:
    """Validate and normalize an Indian state or union territory.

    Returns (display_name, state_norm, two_letter_code).
    """
    raw = str(state or "").strip()
    if not raw:
        raise ValidationError("State / union territory is required.")
    upper = raw.upper()
    if upper in _STATE_BY_CODE:
        display, code = _STATE_BY_CODE[upper]
        return display, norm_name(display), code

    decomposed = unicodedata.normalize("NFKD", raw)
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", folded.lower()).strip()
    cleaned = _STATE_ALIASES.get(cleaned, cleaned)
    if cleaned not in INDIAN_STATES_AND_UTS:
        raise ValidationError(f"Unrecognized Indian state or union territory: {state!r}")
    display, code = INDIAN_STATES_AND_UTS[cleaned]
    return display, norm_name(display), code


def normalize_pincode(pincode: Optional[str]) -> str:
    """Validate an optional 6-digit Indian PIN code."""
    text = str(pincode or "").strip()
    if not text:
        return ""
    if not re.fullmatch(r"\d{6}", text):
        raise ValidationError(f"Invalid Indian PIN code (expected 6 digits): {pincode!r}")
    return text


def validate_coordinates(
    latitude: Optional[float], longitude: Optional[float]
) -> tuple[Optional[float], Optional[float]]:
    """Validate optional WGS-84 coordinates fall within India's bounding box."""
    if latitude is None and longitude is None:
        return None, None
    if latitude is None or longitude is None:
        raise ValidationError("Both latitude and longitude must be provided together.")
    lat = float(latitude)
    lon = float(longitude)
    if not math.isfinite(lat) or not math.isfinite(lon):
        raise ValidationError("Latitude and longitude must be finite numbers.")
    if not (-90.0 <= lat <= 90.0):
        raise ValidationError(f"Latitude out of range [-90.0, 90.0]: {lat}")
    if not (-180.0 <= lon <= 180.0):
        raise ValidationError(f"Longitude out of range [-180.0, 180.0]: {lon}")
    if not (6.0 <= lat <= 37.6):
        raise ValidationError(f"Latitude out of India range [6.0, 37.6]: {lat}")
    if not (68.0 <= lon <= 97.5):
        raise ValidationError(f"Longitude out of India range [68.0, 97.5]: {lon}")
    return lat, lon


def validate_enum(value: str, enum_cls, field_name: str) -> str:
    """Validate a string value against an Enum class and return its canonical value."""
    text = str(value).strip().lower()
    allowed = {member.value for member in enum_cls}
    if text not in allowed:
        raise ValidationError(
            f"Invalid {field_name}: {value!r}. Allowed: {sorted(allowed)}"
        )
    return text


def normalize_contact_value(contact_type: str, value: str) -> str:
    """Normalize contact strings for duplicate detection."""
    text = str(value or "").strip()
    if not text:
        raise ValidationError("Contact value cannot be empty.")
    if contact_type in {"emergency", "casualty", "icu", "ambulance", "reception", "pharmacy", "poison_control"}:
        digits = re.sub(r"\D+", "", text)
        return digits or text.lower()
    return text.lower()


def validate_bool_optional(value, field_name: str) -> Optional[int]:
    """Convert optional boolean/int flags to SQLite NULL, 0, or 1."""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int) and value in (0, 1):
        return value
    raise ValidationError(f"Invalid boolean flag for {field_name}: {value!r}")


def validate_non_negative_int(value, field_name: str) -> Optional[int]:
    """Validate optional non-negative integer counts."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationError(f"{field_name} must be a non-negative integer or None.")
    return value


def validate_verification_and_label(
    verification_status: str,
    data_label: str = "",
    is_synthetic: bool = False,
) -> tuple[str, int, str]:
    """Enforce honest verification status and explicit DEMONSTRATION DATA labelling."""
    status = validate_enum(verification_status, VerificationStatus, "verification_status")
    synthetic_flag = 1 if is_synthetic else 0
    label = str(data_label or "").strip()

    if synthetic_flag and status == VerificationStatus.VERIFIED.value:
        raise ValidationError("Synthetic records cannot have verification_status='verified'.")
    if status == VerificationStatus.SIMULATED.value:
        synthetic_flag = 1
        if label and label != DEMONSTRATION_DATA_LABEL:
            raise ValidationError(
                f"Simulated records must use data_label={DEMONSTRATION_DATA_LABEL!r}."
            )
        label = DEMONSTRATION_DATA_LABEL
    elif synthetic_flag:
        if label and label != DEMONSTRATION_DATA_LABEL:
            raise ValidationError(
                f"Synthetic records must use data_label={DEMONSTRATION_DATA_LABEL!r}."
            )
        label = DEMONSTRATION_DATA_LABEL

    return status, synthetic_flag, label


def _fold_to_ascii_slug(value: Optional[str]) -> str:
    """NFKD-fold Latin diacritics and return a canonical snake_case ASCII slug."""
    text = str(value or "").strip()
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return norm_name(folded)


def normalize_hospital_name_key(name: Optional[str], name_latin: Optional[str] = "") -> tuple[str, str]:
    """Normalize a hospital name with NFKD folding and optional Latin fallback.

    Returns ``(name_norm, source)`` where ``source`` is ``"primary"``, ``"latin"``,
    or ``""`` when neither input produces a valid alphanumeric identifier.
    """
    primary_slug = _fold_to_ascii_slug(name)
    if primary_slug:
        return primary_slug, "primary"
    latin_slug = _fold_to_ascii_slug(name_latin)
    if latin_slug:
        return latin_slug, "latin"
    return "", ""


def generate_hospital_id(
    state: str,
    name: str,
    district: str = "",
    pincode: str = "",
    *,
    name_latin: str = "",
) -> str:
    """Generate a deterministic, consistent hospital identifier across India.

    Format: HOSP-IN-<STATE_CODE>-<8-CHAR-SHA1>
    """
    _, state_norm, state_code = normalize_state(state)
    name_norm, _ = normalize_hospital_name_key(name, name_latin)
    if not name_norm:
        raise ValidationError("Hospital name must contain at least one alphanumeric character.")
    district_norm = norm_name(district)
    pin = normalize_pincode(pincode)
    key = "|".join([name_norm, state_norm, district_norm, pin])
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8].upper()
    return f"HOSP-IN-{state_code}-{digest}"


def compute_effective_status(
    verification_status: str,
    last_verified_at: Optional[str] = None,
    last_updated_at: Optional[str] = None,
    max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
    now: Optional[datetime] = None,
) -> str:
    """Compute effective freshness/verification status for display and referral filtering."""
    status = str(verification_status or VerificationStatus.UNAVAILABLE.value).strip().lower()
    if status == VerificationStatus.SIMULATED.value:
        return VerificationStatus.SIMULATED.value
    if status == VerificationStatus.UNAVAILABLE.value:
        return VerificationStatus.UNAVAILABLE.value
    if status == VerificationStatus.OUTDATED.value:
        return VerificationStatus.OUTDATED.value
    if status != VerificationStatus.VERIFIED.value:
        return VerificationStatus.UNAVAILABLE.value

    ref_ts = parse_iso_timestamp(last_verified_at) or parse_iso_timestamp(last_updated_at)
    if ref_ts is None:
        return VerificationStatus.OUTDATED.value

    current = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    age_hours = (current - ref_ts).total_seconds() / 3600.0
    if age_hours > max_age_hours:
        return VerificationStatus.OUTDATED.value
    return VerificationStatus.VERIFIED.value
