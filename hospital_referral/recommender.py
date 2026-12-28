"""Multi-criteria hospital referral recommendation engine (Streamlit-independent)."""

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Union

import requests

from .discovery import DEFAULT_RADIUS_KM, LocationResult, haversine_km
from .models import (
    DEFAULT_STALE_AFTER_HOURS,
    DEMONSTRATION_DATA_LABEL,
    StockAvailability,
    ValidationError,
    VerificationStatus,
    compute_effective_status,
    validate_coordinates,
)
from .repository import HospitalReferralRepository
from .routing import RouteResult, route_hospitals

EMERGENCY_SAFETY_NOTICE = (
    "A suspected snakebite is a medical emergency. Seek immediate emergency medical "
    "care (call 108 / 112 in India). Do not delay transport to identify a species or "
    "wait for ML predictions. Do not attempt to self-administer Anti-Snake Venom (ASV)."
)


@dataclass(frozen=True)
class ScoringWeights:
    """Point allocations summing to 100 for transparent multi-criteria ranking."""

    travel: float = 30.0
    emergency: float = 20.0
    icu: float = 15.0
    asv_stock: float = 20.0
    asv_verification: float = 10.0
    freshness_completeness: float = 5.0


@dataclass
class ScoringBreakdown:
    travel: float
    emergency: float
    icu_and_critical_care: float
    asv_stock: float
    asv_verification: float
    freshness_and_completeness: float
    total: float

    def to_dict(self) -> dict[str, float]:
        return {
            "travel": self.travel,
            "emergency": self.emergency,
            "icu_and_critical_care": self.icu_and_critical_care,
            "asv_stock": self.asv_stock,
            "asv_verification": self.asv_verification,
            "freshness_and_completeness": self.freshness_and_completeness,
            "total": self.total,
        }


@dataclass
class HospitalRecommendation:
    rank: int
    hospital_id: str
    hospital_name: str
    hospital: dict[str, Any]
    route: Optional[RouteResult]
    straight_line_distance_km: Optional[float]
    asv_status_category: str
    has_demonstration_asv: bool
    emergency_status: str
    icu_status: str
    is_confirmed_suitable: bool
    score: ScoringBreakdown
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    data_gaps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "hospital_id": self.hospital_id,
            "hospital_name": self.hospital_name,
            "hospital": self.hospital,
            "route": self.route.to_dict() if self.route is not None else None,
            "straight_line_distance_km": self.straight_line_distance_km,
            "asv_status_category": self.asv_status_category,
            "has_demonstration_asv": self.has_demonstration_asv,
            "emergency_status": self.emergency_status,
            "icu_status": self.icu_status,
            "is_confirmed_suitable": self.is_confirmed_suitable,
            "score": self.score.to_dict(),
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "data_gaps": list(self.data_gaps),
        }


@dataclass
class ReferralRecommendationResult:
    confirmation_status: str  # "confirmed_suitable" | "fallback_unconfirmed" | "none_available"
    has_confirmed_suitable_hospital: bool
    summary: str
    emergency_notice: str
    recommendations: list[HospitalRecommendation] = field(default_factory=list)
    nearest_emergency_fallback: Optional[HospitalRecommendation] = None
    used_straight_line_fallback: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmation_status": self.confirmation_status,
            "has_confirmed_suitable_hospital": self.has_confirmed_suitable_hospital,
            "summary": self.summary,
            "emergency_notice": self.emergency_notice,
            "recommendations": [r.to_dict() for r in self.recommendations],
            "nearest_emergency_fallback": (
                self.nearest_emergency_fallback.to_dict()
                if self.nearest_emergency_fallback is not None
                else None
            ),
            "used_straight_line_fallback": self.used_straight_line_fallback,
        }


_ASV_TIER_ORDER = {
    "verified_in_stock": 5,
    "verified_low_stock": 4,
    "outdated": 3,
    "unknown": 2,
    "unavailable": 2,
    "simulated": 1,
    "verified_out_of_stock": 0,
}


def _now_utc(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _extract_origin(
    origin: Union[LocationResult, tuple[Any, Any], list[Any], dict[str, Any], None]
) -> Optional[tuple[float, float]]:
    if origin is None:
        return None
    if isinstance(origin, LocationResult):
        lat_raw, lon_raw = origin.latitude, origin.longitude
    elif isinstance(origin, dict):
        lat_raw, lon_raw = origin.get("latitude"), origin.get("longitude")
    elif isinstance(origin, (tuple, list)) and len(origin) == 2:
        lat_raw, lon_raw = origin[0], origin[1]
    else:
        raise ValidationError("Origin must be a LocationResult, (lat, lon) tuple, dict, or None.")
    try:
        return validate_coordinates(lat_raw, lon_raw)
    except (TypeError, ValueError, ValidationError):
        return None


def _normalize_detail(item: dict[str, Any]) -> dict[str, Any]:
    if isinstance(item.get("hospital"), dict):
        return item
    return {
        "hospital": item,
        "contacts": item.get("contacts") or [],
        "emergency_services": item.get("emergency_services") or [],
        "facility": item.get("facility"),
        "asv_stock": item.get("asv_stock") or [],
    }


def _effective_status(
    record: dict[str, Any], max_age_hours: int, now: datetime
) -> str:
    return compute_effective_status(
        record.get("verification_status", VerificationStatus.UNAVAILABLE.value),
        last_verified_at=record.get("last_verified_at"),
        last_updated_at=record.get("last_updated_at"),
        max_age_hours=max_age_hours,
        now=now,
    )


def _decay(value: float, good: float, mid: float, max_val: float) -> float:
    """Piecewise smooth decay returning [0.0, 1.0]."""
    if value <= good:
        return 1.0
    if value <= mid:
        frac = (value - good) / max(1e-9, mid - good)
        return 1.0 - 0.5 * frac
    if value < max_val:
        frac = (value - mid) / max(1e-9, max_val - mid)
        return 0.5 * (1.0 - frac)
    return 0.0


def _score_travel(
    route: Optional[RouteResult],
    straight_line_km: Optional[float],
    max_points: float,
    reasons: list[str],
    warnings: list[str],
    data_gaps: list[str],
) -> tuple[float, bool]:
    """Return (score, used_straight_line_fallback)."""
    if route is not None and route.status == "ok":
        eta_min = route.eta_minutes
        dist_km = route.driving_distance_km
        if eta_min is not None and dist_km is not None:
            eta_factor = _decay(eta_min, good=5.0, mid=30.0, max_val=120.0)
            dist_factor = _decay(dist_km, good=2.0, mid=15.0, max_val=80.0)
            score = max_points * (0.67 * eta_factor + 0.33 * dist_factor)
            reasons.append(
                f"Driving route: {dist_km:.2f} km, {route.eta_label}."
            )
            return round(score, 2), False

    if route is not None and route.status == "unreachable":
        warnings.append("Hospital reported unreachable by road (OSRM); confirm access before travel.")
        data_gaps.append("Reachable driving route")
        return 0.0, False

    if route is not None and route.status in {"timeout", "error", "invalid_coordinates"}:
        warnings.append(
            f"Driving route unavailable ({route.status}); no driving distance or ETA invented."
        )
        data_gaps.append("OSRM driving distance and ETA")
    elif route is None:
        data_gaps.append("OSRM driving distance and ETA")

    if straight_line_km is not None:
        # Capped at 65% of travel weight so straight-line fallback never outranks equal confirmed routes.
        dist_factor = _decay(straight_line_km, good=2.0, mid=15.0, max_val=80.0)
        score = max_points * 0.65 * dist_factor
        warnings.append(
            f"Using straight-line fallback ({straight_line_km:.2f} km); "
            "actual driving distance and travel time may be significantly longer."
        )
        return round(score, 2), True

    data_gaps.append("Hospital coordinates")
    return 0.0, False


def _score_emergency(
    services: list[dict[str, Any]],
    max_points: float,
    max_age_hours: int,
    now: datetime,
    reasons: list[str],
    warnings: list[str],
    data_gaps: list[str],
) -> tuple[float, str, bool]:
    """Return (score, emergency_status, is_verified_available)."""
    if not services:
        data_gaps.append("Emergency service availability")
        return 0.0, "unknown", False

    # Prefer snakebite/emergency department records; evaluate best reliable evidence.
    best_score = -1.0
    best_status = "unknown"
    verified_avail = False
    saw_simulated = False
    saw_outdated = False
    saw_explicit_no = False

    for svc in services:
        eff = _effective_status(svc, max_age_hours, now)
        avail = svc.get("is_available")
        h24 = svc.get("is_24x7")
        name = svc.get("service_name") or svc.get("service_code") or "Emergency service"

        if eff == VerificationStatus.SIMULATED.value:
            saw_simulated = True
            continue
        if eff == VerificationStatus.OUTDATED.value:
            if avail == 1:
                saw_outdated = True
                cand = max_points * 0.30
                if cand > best_score:
                    best_score = cand
                    best_status = "outdated"
            continue
        if eff == VerificationStatus.VERIFIED.value:
            if avail == 1 and h24 == 1:
                cand = max_points
                if cand > best_score:
                    best_score = cand
                    best_status = "verified_24x7"
                    verified_avail = True
            elif avail == 1:
                cand = max_points * 0.70
                if cand > best_score:
                    best_score = cand
                    best_status = "verified_available"
                    verified_avail = True
            elif avail == 0:
                saw_explicit_no = True
        else:
            # Unavailable/unverified source (e.g. OSM tag): small hint only, never confirmed.
            if avail == 1:
                cand = max_points * 0.30
                if cand > best_score:
                    best_score = cand
                    best_status = "unverified_available"
            elif avail == 0:
                saw_explicit_no = True

    if best_status == "verified_24x7":
        reasons.append("Verified 24x7 emergency services available.")
    elif best_status == "verified_available":
        reasons.append("Verified emergency service available (24x7 hours not confirmed).")
    elif best_status == "unverified_available":
        warnings.append("Emergency service is listed by an unverified source; confirm directly.")
        data_gaps.append("Verified emergency service confirmation")
    elif best_status == "outdated":
        warnings.append("Emergency service verification is outdated; confirm availability by phone.")
        data_gaps.append("Fresh emergency service verification")
    elif saw_simulated:
        warnings.append(f"{DEMONSTRATION_DATA_LABEL}: Simulated emergency data excluded from scoring.")
        data_gaps.append("Verified emergency service availability")
        return 0.0, "simulated", False
    elif saw_explicit_no:
        warnings.append("Hospital indicates emergency service is not available.")
        return 0.0, "unavailable_confirmed", False
    else:
        data_gaps.append("Emergency service availability")
        return 0.0, "unknown", False

    return round(max(0.0, best_score), 2), best_status, verified_avail


def _score_icu(
    facility: Optional[dict[str, Any]],
    max_points: float,
    max_age_hours: int,
    now: datetime,
    reasons: list[str],
    warnings: list[str],
    data_gaps: list[str],
) -> tuple[float, str]:
    """Return (score, icu_status). Unknown/missing fields never earn confirmed credit."""
    if not facility:
        data_gaps.append("ICU and critical-care facilities")
        return 0.0, "unknown"

    eff = _effective_status(facility, max_age_hours, now)
    if eff == VerificationStatus.SIMULATED.value:
        warnings.append(f"{DEMONSTRATION_DATA_LABEL}: Simulated ICU/facility data excluded from scoring.")
        data_gaps.append("Real ICU and critical-care facility data")
        return 0.0, "simulated"

    if eff == VerificationStatus.VERIFIED.value:
        multiplier = 1.0
    elif eff == VerificationStatus.OUTDATED.value:
        multiplier = 0.35
        warnings.append("ICU and facility information is outdated; confirm bed availability.")
        data_gaps.append("Fresh ICU/facility verification")
    else:
        multiplier = 0.25
        warnings.append("ICU and facility information is unverified.")
        data_gaps.append("Verified ICU/facility confirmation")

    raw = 0.0
    has_icu = facility.get("has_icu")
    beds_avail = facility.get("icu_beds_available")
    icu_status = "unknown"

    if has_icu == 1:
        if beds_avail is not None and beds_avail > 0:
            raw += 8.0
            icu_status = (
                "verified_beds_available"
                if eff == VerificationStatus.VERIFIED.value
                else ("outdated" if eff == VerificationStatus.OUTDATED.value else "unverified_available")
            )
            if eff == VerificationStatus.VERIFIED.value:
                reasons.append(f"Verified ICU with {beds_avail} reported bed(s) available.")
        elif beds_avail == 0:
            raw += 2.0
            icu_status = (
                "verified_full"
                if eff == VerificationStatus.VERIFIED.value
                else ("outdated" if eff == VerificationStatus.OUTDATED.value else "unverified_available")
            )
            warnings.append("ICU reported full (0 beds currently available).")
        else:
            raw += 5.0
            icu_status = (
                "verified_available"
                if eff == VerificationStatus.VERIFIED.value
                else ("outdated" if eff == VerificationStatus.OUTDATED.value else "unverified_available")
            )
            if eff == VerificationStatus.VERIFIED.value:
                reasons.append("Verified ICU facility present (live bed count unavailable).")
    elif has_icu == 0:
        icu_status = (
            "verified_unavailable"
            if eff == VerificationStatus.VERIFIED.value
            else "unknown"
        )
        warnings.append("Hospital reports no ICU facility.")
    else:
        data_gaps.append("ICU availability")

    extras = []
    if facility.get("has_ventilator") == 1:
        raw += 3.0
        extras.append("ventilator")
    if facility.get("has_20wbct_lab") == 1:
        raw += 2.0
        extras.append("20WBCT lab")
    if facility.get("has_dialysis") == 1:
        raw += 1.0
        extras.append("dialysis")
    if facility.get("has_blood_bank") == 1:
        raw += 1.0
        extras.append("blood bank")

    if extras and eff == VerificationStatus.VERIFIED.value:
        reasons.append("Verified support facilities: " + ", ".join(extras) + ".")

    scaled = min(max_points, raw * (max_points / 15.0) * multiplier)
    return round(scaled, 2), icu_status


def _evaluate_asv(
    asv_records: list[dict[str, Any]],
    max_stock_points: float,
    max_verify_points: float,
    max_age_hours: int,
    now: datetime,
    reasons: list[str],
    warnings: list[str],
    data_gaps: list[str],
) -> tuple[float, float, str, bool, bool]:
    """Return (stock_score, verify_score, category, has_demo_asv, confirmed_real_asv)."""
    if not asv_records:
        data_gaps.append("ASV stock availability")
        return 0.0, 0.0, "unavailable", False, False

    has_demo = False
    real_verified_in = False
    real_verified_low = False
    real_verified_out = False
    real_outdated_avail = False
    real_outdated_any = False
    real_unknown = False

    for rec in asv_records:
        is_demo = bool(
            rec.get("is_synthetic", 0)
            or rec.get("data_label") == DEMONSTRATION_DATA_LABEL
            or rec.get("verification_status") == VerificationStatus.SIMULATED.value
        )
        if is_demo:
            has_demo = True
            continue

        eff = _effective_status(rec, max_age_hours, now)
        avail = str(rec.get("availability_status") or StockAvailability.UNKNOWN.value).lower()

        if eff == VerificationStatus.VERIFIED.value:
            if avail == StockAvailability.IN_STOCK.value:
                real_verified_in = True
            elif avail == StockAvailability.LOW_STOCK.value:
                real_verified_low = True
            elif avail == StockAvailability.OUT_OF_STOCK.value:
                real_verified_out = True
            else:
                real_unknown = True
        elif eff == VerificationStatus.OUTDATED.value:
            real_outdated_any = True
            if avail in {StockAvailability.IN_STOCK.value, StockAvailability.LOW_STOCK.value}:
                real_outdated_avail = True
        else:
            real_unknown = True

    if has_demo:
        warnings.append(
            f"{DEMONSTRATION_DATA_LABEL}: Synthetic ASV stock record(s) excluded; "
            "NOT treated as real availability."
        )

    if real_verified_in:
        reasons.append("Verified real ASV stock reported IN STOCK.")
        return round(max_stock_points, 2), round(max_verify_points, 2), "verified_in_stock", has_demo, True
    if real_verified_low:
        reasons.append("Verified real ASV stock reported LOW STOCK; confirm vial count by phone.")
        warnings.append("ASV stock is low; confirm adequate availability with the hospital.")
        return (
            round(max_stock_points * 0.55, 2),
            round(max_verify_points, 2),
            "verified_low_stock",
            has_demo,
            True,
        )
    if real_outdated_avail:
        warnings.append("ASV stock record is outdated; re-verify availability directly.")
        data_gaps.append("Fresh ASV stock verification")
        return (
            round(max_stock_points * 0.15, 2),
            round(max_verify_points * 0.30, 2),
            "outdated",
            has_demo,
            False,
        )
    if real_outdated_any:
        warnings.append("ASV stock record is outdated; current availability is unconfirmed.")
        data_gaps.append("Fresh ASV stock verification")
        return 0.0, round(max_verify_points * 0.20, 2), "outdated", has_demo, False
    if real_verified_out:
        warnings.append("Verified ASV stock is currently OUT OF STOCK.")
        return 0.0, round(max_verify_points * 0.50, 2), "verified_out_of_stock", has_demo, False
    if real_unknown:
        data_gaps.append("Confirmed ASV stock availability")
        return 0.0, 0.0, "unknown", has_demo, False

    # Only synthetic records existed
    data_gaps.append("Real verified ASV stock availability")
    return 0.0, 0.0, "simulated", True, False


def _score_freshness_completeness(
    detail: dict[str, Any],
    max_points: float,
    max_age_hours: int,
    now: datetime,
) -> float:
    hosp = detail["hospital"]
    contacts = detail.get("contacts") or []
    services = detail.get("emergency_services") or []
    facility = detail.get("facility")
    real_asv = [
        r for r in (detail.get("asv_stock") or [])
        if not (
            r.get("is_synthetic", 0)
            or r.get("data_label") == DEMONSTRATION_DATA_LABEL
            or r.get("verification_status") == VerificationStatus.SIMULATED.value
        )
    ]

    checks = [
        bool(hosp.get("address_line") or hosp.get("city") or hosp.get("district")),
        bool(contacts),
        bool(services),
        bool(facility),
        bool(real_asv),
    ]
    completeness = sum(checks) / len(checks)

    fresh_items = [hosp] + list(contacts) + list(services) + ([facility] if facility else []) + real_asv
    fresh_verified = sum(
        1 for item in fresh_items
        if _effective_status(item, max_age_hours, now) == VerificationStatus.VERIFIED.value
    )
    freshness = fresh_verified / len(fresh_items) if fresh_items else 0.0

    return round(max_points * (0.60 * completeness + 0.40 * freshness), 2)


def _rank_key(rec: HospitalRecommendation) -> tuple:
    eta_val = (
        rec.route.eta_minutes
        if rec.route is not None and rec.route.status == "ok" and rec.route.eta_minutes is not None
        else float("inf")
    )
    if rec.route is not None and rec.route.status == "ok" and rec.route.driving_distance_km is not None:
        dist_val = rec.route.driving_distance_km
    elif rec.straight_line_distance_km is not None:
        dist_val = rec.straight_line_distance_km
    else:
        dist_val = float("inf")
    return (
        -rec.score.total,
        -int(rec.is_confirmed_suitable),
        -_ASV_TIER_ORDER.get(rec.asv_status_category, 0),
        eta_val,
        dist_val,
        rec.hospital_name.lower(),
        rec.hospital_id,
    )


def _select_nearest_emergency_fallback(
    recommendations: list[HospitalRecommendation],
) -> Optional[HospitalRecommendation]:
    if not recommendations:
        return None

    def _dist_key(rec: HospitalRecommendation) -> tuple:
        unreachable_pen = 1 if (rec.route is not None and rec.route.status == "unreachable") else 0
        emerg_pen = (
            0
            if rec.emergency_status in {"verified_24x7", "verified_available"}
            else (1 if rec.emergency_status in {"unverified_available", "outdated"} else 2)
        )
        # Prefer reachable emergency-capable hospitals, then closest straight-line/driving distance.
        eta = (
            rec.route.eta_minutes
            if rec.route is not None and rec.route.status == "ok" and rec.route.eta_minutes is not None
            else float("inf")
        )
        dist = (
            rec.route.driving_distance_km
            if rec.route is not None and rec.route.status == "ok" and rec.route.driving_distance_km is not None
            else (rec.straight_line_distance_km if rec.straight_line_distance_km is not None else float("inf"))
        )
        return (unreachable_pen, emerg_pen, eta, dist, rec.hospital_name.lower(), rec.hospital_id)

    return min(recommendations, key=_dist_key)


def recommend_hospitals(
    origin: Union[LocationResult, tuple[Any, Any], list[Any], dict[str, Any], None],
    hospital_details: list[dict[str, Any]],
    *,
    routes: Union[list[RouteResult], dict[str, RouteResult], None] = None,
    conn=None,
    fetch_routes: bool = False,
    include_geometry: bool = False,
    session: Optional[requests.Session] = None,
    max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
    weights: Optional[ScoringWeights] = None,
    now: Optional[datetime] = None,
    max_results: Optional[int] = None,
    trusted_hospital_ids: Optional[set[str]] = None,
) -> ReferralRecommendationResult:
    """Rank hospitals using driving distance/ETA, emergency care, ICU, ASV, and freshness."""
    current = _now_utc(now)
    w = weights or ScoringWeights()
    origin_coords = _extract_origin(origin)

    normalized = []
    for item in hospital_details:
        detail = _normalize_detail(item)
        hosp = detail["hospital"]
        hid = str(hosp.get("hospital_id") or "")
        if trusted_hospital_ids is None:
            continue
        if hid not in trusted_hospital_ids:
            continue
        try:
            lat, lon = validate_coordinates(hosp.get("latitude"), hosp.get("longitude"))
        except (TypeError, ValueError, ValidationError):
            continue
        if lat is None or lon is None:
            continue
        normalized.append(detail)

    if not normalized:
        return ReferralRecommendationResult(
            confirmation_status="none_available",
            has_confirmed_suitable_hospital=False,
            summary=(
                "No nearby hospitals are available in the referral list. "
                "Call 108 / 112 immediately for emergency ambulance assistance."
            ),
            emergency_notice=EMERGENCY_SAFETY_NOTICE,
            recommendations=[],
            nearest_emergency_fallback=None,
            used_straight_line_fallback=False,
        )

    route_map: dict[str, RouteResult] = {}
    if isinstance(routes, dict):
        route_map = routes
    elif isinstance(routes, list):
        for r in routes:
            if isinstance(r, RouteResult) and r.hospital_id:
                route_map[r.hospital_id] = r
    elif fetch_routes and origin_coords is not None:
        fetched = route_hospitals(
            origin_coords,
            normalized,
            conn=conn,
            include_geometry=include_geometry,
            session=session,
            now=current,
        )
        route_map = {r.hospital_id: r for r in fetched if r.hospital_id}

    ranked: list[HospitalRecommendation] = []
    any_straight_line_fallback = False

    for detail in normalized:
        hosp = detail["hospital"]
        hid = str(hosp.get("hospital_id") or "")
        name = str(hosp.get("name") or "Unnamed hospital")
        route = route_map.get(hid)

        sl_km: Optional[float] = None
        if origin_coords is not None and hosp.get("latitude") is not None and hosp.get("longitude") is not None:
            try:
                dlat, dlon = validate_coordinates(hosp["latitude"], hosp["longitude"])
                sl_km = round(haversine_km(origin_coords[0], origin_coords[1], dlat, dlon), 2)
            except (TypeError, ValueError, ValidationError):
                sl_km = None

        reasons: list[str] = []
        warnings: list[str] = []
        data_gaps: list[str] = []

        travel_pts, used_sl = _score_travel(route, sl_km, w.travel, reasons, warnings, data_gaps)
        any_straight_line_fallback = any_straight_line_fallback or used_sl

        emerg_pts, emerg_status, verified_emerg_avail = _score_emergency(
            detail.get("emergency_services") or [],
            w.emergency,
            max_age_hours,
            current,
            reasons,
            warnings,
            data_gaps,
        )
        icu_pts, icu_status = _score_icu(
            detail.get("facility"),
            w.icu,
            max_age_hours,
            current,
            reasons,
            warnings,
            data_gaps,
        )
        asv_stock_pts, asv_verify_pts, asv_cat, has_demo_asv, confirmed_real_asv = _evaluate_asv(
            detail.get("asv_stock") or [],
            w.asv_stock,
            w.asv_verification,
            max_age_hours,
            current,
            reasons,
            warnings,
            data_gaps,
        )
        fresh_pts = _score_freshness_completeness(detail, w.freshness_completeness, max_age_hours, current)

        total_pts = round(
            travel_pts + emerg_pts + icu_pts + asv_stock_pts + asv_verify_pts + fresh_pts, 2
        )
        is_unreachable = route is not None and route.status == "unreachable"
        is_confirmed_suitable = bool(verified_emerg_avail and confirmed_real_asv and not is_unreachable)

        if not (detail.get("contacts") or []):
            data_gaps.append("Contact phone number")

        if not reasons:
            reasons.append("Included as a fallback candidate; critical hospital details are unconfirmed.")

        ranked.append(
            HospitalRecommendation(
                rank=0,
                hospital_id=hid,
                hospital_name=name,
                hospital=hosp,
                route=route,
                straight_line_distance_km=sl_km,
                asv_status_category=asv_cat,
                has_demonstration_asv=has_demo_asv,
                emergency_status=emerg_status,
                icu_status=icu_status,
                is_confirmed_suitable=is_confirmed_suitable,
                score=ScoringBreakdown(
                    travel=travel_pts,
                    emergency=emerg_pts,
                    icu_and_critical_care=icu_pts,
                    asv_stock=asv_stock_pts,
                    asv_verification=asv_verify_pts,
                    freshness_and_completeness=fresh_pts,
                    total=total_pts,
                ),
                reasons=reasons,
                warnings=warnings,
                data_gaps=data_gaps,
            )
        )

    ranked.sort(key=_rank_key)
    for idx, rec in enumerate(ranked, start=1):
        rec.rank = idx

    fallback = _select_nearest_emergency_fallback(ranked)
    has_confirmed = any(r.is_confirmed_suitable for r in ranked)

    if has_confirmed:
        status = "confirmed_suitable"
        top_confirmed = next(r for r in ranked if r.is_confirmed_suitable)
        summary = (
            f"Top confirmed hospital: {top_confirmed.hospital_name} "
            f"(score {top_confirmed.score.total:.1f}/100, ASV: {top_confirmed.asv_status_category}). "
            "Always confirm current capacity by phone while arranging immediate emergency transport."
        )
    else:
        status = "fallback_unconfirmed"
        fb_name = fallback.hospital_name if fallback is not None else "nearest emergency hospital"
        summary = (
            "No hospital can currently be confirmed with both verified emergency services "
            f"and verified real ASV stock. Nearest fallback candidate: {fb_name}. "
            "Do not delay care — call 108 / 112 and confirm ASV/ICU availability directly."
        )

    if max_results is not None:
        ranked = ranked[: max(0, int(max_results))]

    return ReferralRecommendationResult(
        confirmation_status=status,
        has_confirmed_suitable_hospital=has_confirmed,
        summary=summary,
        emergency_notice=EMERGENCY_SAFETY_NOTICE,
        recommendations=ranked,
        nearest_emergency_fallback=fallback,
        used_straight_line_fallback=any_straight_line_fallback,
    )


def _radius_bounding_box(lat: float, lon: float, radius_km: float) -> tuple[float, float, float, float]:
    """Return a conservative WGS-84 bounding box enclosing the given radius in km."""
    lat_delta = (radius_km / 110.574) + 1e-4
    max_abs_lat = min(89.9, abs(lat) + lat_delta)
    lon_scale = max(0.1, math.cos(math.radians(max_abs_lat)))
    lon_delta = (radius_km / (111.320 * lon_scale)) + 1e-4
    return (lat - lat_delta, lat + lat_delta, lon - lon_delta, lon + lon_delta)


def recommend_from_repository(
    repo: HospitalReferralRepository,
    origin: Union[LocationResult, tuple[Any, Any], list[Any], dict[str, Any], None],
    *,
    radius_km: Optional[float] = DEFAULT_RADIUS_KM,
    state: Optional[str] = None,
    district: Optional[str] = None,
    fetch_routes: bool = True,
    include_geometry: bool = False,
    session: Optional[requests.Session] = None,
    max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
    weights: Optional[ScoringWeights] = None,
    now: Optional[datetime] = None,
    max_results: Optional[int] = None,
) -> ReferralRecommendationResult:
    """Load hospitals from SQLite repository and rank them for snakebite emergency referral."""
    origin_coords = _extract_origin(origin)
    bbox_kwargs: dict[str, float] = {}
    if radius_km is not None and origin_coords is not None:
        if radius_km < 0:
            return recommend_hospitals(
                origin,
                [],
                conn=repo.conn,
                fetch_routes=False,
                include_geometry=include_geometry,
                session=session,
                max_age_hours=max_age_hours,
                weights=weights,
                now=now,
                max_results=max_results,
            )
        min_lat, max_lat, min_lon, max_lon = _radius_bounding_box(
            origin_coords[0], origin_coords[1], float(radius_km)
        )
        bbox_kwargs = {
            "min_lat": min_lat,
            "max_lat": max_lat,
            "min_lon": min_lon,
            "max_lon": max_lon,
        }

    hospitals = repo.list_hospitals(
        state=state,
        district=district,
        active_only=True,
        max_age_hours=max_age_hours,
        now=now,
        **bbox_kwargs,
    )

    candidate_hospitals: list[dict[str, Any]] = []
    trusted_hospital_ids: set[str] = set()
    for hosp in hospitals:
        lat, lon = hosp.get("latitude"), hosp.get("longitude")
        try:
            dlat, dlon = validate_coordinates(lat, lon)
        except (TypeError, ValueError, ValidationError):
            continue
        if dlat is None or dlon is None:
            continue
        if not repo.is_trusted_canonical_hospital(str(hosp.get("hospital_id") or "")):
            continue
        trusted_hospital_ids.add(str(hosp.get("hospital_id") or ""))
        if radius_km is not None and origin_coords is not None:
            if haversine_km(origin_coords[0], origin_coords[1], dlat, dlon) > radius_km:
                continue
        candidate_hospitals.append(hosp)

    candidate_ids = [h["hospital_id"] for h in candidate_hospitals]
    hospitals_by_id = {h["hospital_id"]: h for h in candidate_hospitals}
    details_map = repo.get_hospital_details_batch(
        candidate_ids,
        hospitals_by_id=hospitals_by_id,
        max_age_hours=max_age_hours,
        now=now,
    )
    selected_details = [details_map[hid] for hid in candidate_ids if hid in details_map]

    return recommend_hospitals(
        origin,
        selected_details,
        conn=repo.conn,
        fetch_routes=fetch_routes,
        include_geometry=include_geometry,
        session=session,
        max_age_hours=max_age_hours,
        weights=weights,
        now=now,
        max_results=max_results,
        trusted_hospital_ids=trusted_hospital_ids,
    )
