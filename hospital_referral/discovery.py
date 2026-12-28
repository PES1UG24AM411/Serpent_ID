"""Location parsing, geocoding, and OpenStreetMap nearby hospital discovery."""

import math
from dataclasses import dataclass, field
from typing import Any, Optional

import requests

from serpent_utils import norm_name

from .models import (
    DuplicateRecordError,
    FacilityType,
    HospitalReferralError,
    OwnershipType,
    ReliabilityLevel,
    SourceType,
    ValidationError,
    VerificationStatus,
    normalize_pincode,
    normalize_state,
    validate_coordinates,
)
from .repository import HospitalReferralRepository

OSM_OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OSM_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OSM_NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"
OSM_USER_AGENT = "SerpentID-Hospital-Referral/1.0 (educational prototype)"
OSM_SOURCE_ID = "src_openstreetmap_overpass"
OSM_SOURCE_NAME = "OpenStreetMap (Overpass API)"

DEFAULT_RADIUS_KM = 15.0
MAX_RADIUS_KM = 100.0
DEFAULT_MAX_RESULTS = 25


class DiscoveryError(HospitalReferralError):
    """Raised when geocoding or OpenStreetMap hospital discovery fails."""


@dataclass
class LocationResult:
    latitude: float
    longitude: float
    source: str
    accuracy_meters: Optional[float] = None
    display_name: str = ""
    state: str = ""
    district: str = ""
    city: str = ""
    pincode: str = ""


@dataclass
class GeolocationParseResult:
    status: str  # "granted" | "denied" | "unavailable" | "timeout" | "invalid" | "pending"
    location: Optional[LocationResult] = None
    message: str = ""


@dataclass
class DiscoveryResult:
    origin: LocationResult
    hospitals: list[dict[str, Any]] = field(default_factory=list)
    created_count: int = 0
    updated_count: int = 0
    unchanged_count: int = 0
    warnings: list[str] = field(default_factory=list)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in kilometers between two WGS-84 coordinates."""
    r = 6371.0088
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _parse_finite_float(raw: Any, field_name: str) -> float:
    if raw is None or isinstance(raw, bool):
        raise ValidationError(f"{field_name} is required.")
    text = str(raw).strip()
    if not text:
        raise ValidationError(f"{field_name} is required.")
    try:
        val = float(text)
    except ValueError as exc:
        raise ValidationError(f"Invalid numeric {field_name}: {raw!r}") from exc
    if not math.isfinite(val):
        raise ValidationError(f"{field_name} must be a finite number.")
    return val


def parse_manual_coordinates(lat_raw: Any, lon_raw: Any) -> LocationResult:
    """Parse and validate manually entered Indian coordinates."""
    lat = _parse_finite_float(lat_raw, "latitude")
    lon = _parse_finite_float(lon_raw, "longitude")
    lat, lon = validate_coordinates(lat, lon)
    return LocationResult(
        latitude=lat,
        longitude=lon,
        source="manual_coordinates",
        display_name=f"{lat:.5f}, {lon:.5f}",
    )


def parse_browser_geolocation(payload: Any) -> GeolocationParseResult:
    """Parse a browser Geolocation API payload returned by streamlit-js-eval."""
    if payload is None or payload == "":
        return GeolocationParseResult(
            status="pending",
            message="Waiting for browser GPS permission response.",
        )
    if not isinstance(payload, dict):
        return GeolocationParseResult(
            status="invalid",
            message="Unexpected browser geolocation payload.",
        )

    error = payload.get("error")
    if isinstance(error, dict) and error:
        code = error.get("code")
        msg = str(error.get("message") or "").strip()
        if code == 1:
            return GeolocationParseResult(
                status="denied",
                message=(
                    "Location permission was denied. Re-enable location access in your "
                    "browser site settings or use the manual PIN code / city / coordinates fallback."
                ),
            )
        if code == 2:
            return GeolocationParseResult(
                status="unavailable",
                message=msg or "Browser could not determine your GPS position. Use manual fallback.",
            )
        if code == 3:
            return GeolocationParseResult(
                status="timeout",
                message=msg or "Location request timed out. Try again or use manual fallback.",
            )
        return GeolocationParseResult(
            status="unavailable",
            message=msg or "Browser geolocation failed. Use manual fallback.",
        )

    coords = payload.get("coords")
    if not isinstance(coords, dict):
        return GeolocationParseResult(
            status="unavailable",
            message="Browser returned no coordinates. Use manual fallback.",
        )

    try:
        lat = _parse_finite_float(coords.get("latitude"), "latitude")
        lon = _parse_finite_float(coords.get("longitude"), "longitude")
        lat, lon = validate_coordinates(lat, lon)
    except ValidationError as exc:
        return GeolocationParseResult(
            status="invalid",
            message=f"Browser returned invalid or out-of-India coordinates: {exc}",
        )

    accuracy = None
    if coords.get("accuracy") is not None:
        try:
            acc = float(coords["accuracy"])
            if math.isfinite(acc) and acc >= 0:
                accuracy = acc
        except (TypeError, ValueError):
            accuracy = None

    return GeolocationParseResult(
        status="granted",
        location=LocationResult(
            latitude=lat,
            longitude=lon,
            source="gps",
            accuracy_meters=accuracy,
            display_name=f"{lat:.5f}, {lon:.5f}",
        ),
        message="GPS location acquired.",
    )


def _extract_address_parts(address: dict[str, Any]) -> dict[str, str]:
    state_raw = str(address.get("state") or address.get("state_district") or "").strip()
    state = ""
    if state_raw:
        try:
            state, _, _ = normalize_state(state_raw)
        except ValidationError:
            state = ""

    district = str(
        address.get("state_district") or address.get("county") or address.get("district") or ""
    ).strip()
    city = str(
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("suburb")
        or ""
    ).strip()
    raw_pin = str(address.get("postcode") or "").strip()
    pincode = ""
    if raw_pin:
        try:
            pincode = normalize_pincode(raw_pin)
        except ValidationError:
            pincode = ""

    return {
        "state": state,
        "district": district,
        "city": city,
        "pincode": pincode,
    }


def geocode_indian_location(
    query: str,
    *,
    mode: str = "auto",
    session: Optional[requests.Session] = None,
    timeout: int = 15,
) -> LocationResult:
    """Resolve an Indian PIN code or city/district query via OpenStreetMap Nominatim."""
    clean = str(query or "").strip()
    if not clean:
        raise ValidationError("Please enter a PIN code or city/district name.")

    source = "manual_city"
    params: dict[str, Any] = {
        "format": "jsonv2",
        "addressdetails": 1,
        "countrycodes": "in",
        "limit": 1,
    }
    if mode == "pincode":
        pin = normalize_pincode(clean)
        if not pin:
            raise ValidationError("Please enter a valid 6-digit Indian PIN code.")
        params["postalcode"] = pin
        source = "manual_pincode"
    elif mode == "city":
        params["q"] = f"{clean}, India"
        source = "manual_city"
    else:
        if clean.isdigit() and len(clean) == 6:
            params["postalcode"] = clean
            source = "manual_pincode"
        else:
            params["q"] = f"{clean}, India"
            source = "manual_city"

    client = session or requests
    headers = {"User-Agent": OSM_USER_AGENT}
    try:
        resp = client.get(OSM_NOMINATIM_URL, params=params, headers=headers, timeout=timeout)
        if resp.status_code == 429:
            raise DiscoveryError("OpenStreetMap geocoding rate limit reached. Please wait and retry.")
        resp.raise_for_status()
        data = resp.json()
    except DiscoveryError:
        raise
    except (requests.RequestException, ValueError) as exc:
        raise DiscoveryError(f"Geocoding request failed: {exc}") from exc

    if not isinstance(data, list) or not data:
        raise DiscoveryError(f"No location found in India for {clean!r}.")

    first = data[0]
    if not isinstance(first, dict):
        raise DiscoveryError("Unexpected geocoding response format.")

    try:
        lat = _parse_finite_float(first.get("lat"), "latitude")
        lon = _parse_finite_float(first.get("lon"), "longitude")
        lat, lon = validate_coordinates(lat, lon)
    except ValidationError as exc:
        raise DiscoveryError(f"Geocoded location is invalid or outside India: {exc}") from exc

    addr = _extract_address_parts(first.get("address") or {})
    return LocationResult(
        latitude=lat,
        longitude=lon,
        source=source,
        display_name=str(first.get("display_name") or clean).strip(),
        state=addr["state"],
        district=addr["district"],
        city=addr["city"],
        pincode=addr["pincode"] or (clean if source == "manual_pincode" else ""),
    )


def reverse_geocode_location(
    latitude: float,
    longitude: float,
    *,
    session: Optional[requests.Session] = None,
    timeout: int = 15,
) -> dict[str, str]:
    """Best-effort reverse geocoding for state/district enrichment. Returns {} on failure."""
    lat, lon = validate_coordinates(latitude, longitude)
    client = session or requests
    headers = {"User-Agent": OSM_USER_AGENT}
    params = {"lat": lat, "lon": lon, "format": "jsonv2", "addressdetails": 1}
    try:
        resp = client.get(OSM_NOMINATIM_REVERSE_URL, params=params, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return {}
        data = resp.json()
        if not isinstance(data, dict):
            return {}
        parts = _extract_address_parts(data.get("address") or {})
        parts["display_name"] = str(data.get("display_name") or "").strip()
        return parts
    except (requests.RequestException, ValueError):
        return {}


def build_overpass_query(latitude: float, longitude: float, radius_meters: int) -> str:
    """Build an Overpass QL query for nearby hospitals around (lat, lon)."""
    return (
        "[out:json][timeout:25];"
        "("
        f'node["amenity"="hospital"](around:{radius_meters},{latitude},{longitude});'
        f'way["amenity"="hospital"](around:{radius_meters},{latitude},{longitude});'
        f'relation["amenity"="hospital"](around:{radius_meters},{latitude},{longitude});'
        ");"
        "out center tags;"
    )


def _infer_ownership_from_tags(tags: dict[str, Any]) -> str:
    raw = str(tags.get("operator:type") or tags.get("ownership") or "").strip().lower()
    if raw in {"government", "public", "state", "municipal", "national"}:
        return OwnershipType.GOVERNMENT.value
    if raw in {"private"}:
        return OwnershipType.PRIVATE.value
    if raw in {"ngo", "trust", "charity", "religious", "community"}:
        return OwnershipType.TRUST.value
    return OwnershipType.UNKNOWN.value


def _infer_facility_type_from_tags(tags: dict[str, Any], ownership: str) -> str:
    name_low = str(tags.get("name") or "").lower()
    if "medical college" in name_low and ownership == OwnershipType.GOVERNMENT.value:
        return FacilityType.GOVERNMENT_MEDICAL_COLLEGE.value
    if "district hospital" in name_low:
        return FacilityType.DISTRICT_HOSPITAL.value
    if "community health centre" in name_low or "community health center" in name_low:
        return FacilityType.COMMUNITY_HEALTH_CENTRE.value
    if "primary health centre" in name_low or "primary health center" in name_low:
        return FacilityType.PRIMARY_HEALTH_CENTRE.value
    if ownership == OwnershipType.PRIVATE.value:
        return FacilityType.PRIVATE_HOSPITAL.value
    if ownership == OwnershipType.TRUST.value:
        return FacilityType.TRUST_HOSPITAL.value
    return FacilityType.OTHER.value


def _parse_osm_element(element: dict[str, Any], origin_lat: float, origin_lon: float) -> Optional[dict[str, Any]]:
    elem_type = str(element.get("type") or "").strip().lower()
    elem_id = element.get("id")
    tags = element.get("tags")
    if elem_type not in {"node", "way", "relation"} or elem_id is None or not isinstance(tags, dict):
        return None

    name = str(tags.get("name") or tags.get("name:en") or "").strip()
    if not name or not norm_name(name):
        return None

    if elem_type == "node":
        lat_raw, lon_raw = element.get("lat"), element.get("lon")
    else:
        center = element.get("center") or {}
        lat_raw, lon_raw = center.get("lat"), center.get("lon")

    try:
        lat = _parse_finite_float(lat_raw, "latitude")
        lon = _parse_finite_float(lon_raw, "longitude")
        lat, lon = validate_coordinates(lat, lon)
    except ValidationError:
        return None

    addr_parts = [
        str(tags.get("addr:housenumber") or "").strip(),
        str(tags.get("addr:street") or "").strip(),
        str(tags.get("addr:suburb") or "").strip(),
        str(tags.get("addr:full") or "").strip(),
    ]
    address_line = ", ".join(p for p in addr_parts if p)

    city = str(tags.get("addr:city") or tags.get("addr:town") or tags.get("addr:village") or "").strip()
    district = str(tags.get("addr:district") or "").strip()

    state = ""
    raw_state = str(tags.get("addr:state") or "").strip()
    if raw_state:
        try:
            state, _, _ = normalize_state(raw_state)
        except ValidationError:
            state = ""

    pincode = ""
    raw_pin = str(tags.get("addr:postcode") or "").strip()
    if raw_pin:
        try:
            pincode = normalize_pincode(raw_pin)
        except ValidationError:
            pincode = ""

    contacts: list[tuple[str, str]] = []
    for key, ctype in (
        ("phone", "reception"),
        ("contact:phone", "reception"),
        ("emergency:phone", "emergency"),
        ("phone:emergency", "emergency"),
        ("email", "email"),
        ("contact:email", "email"),
        ("website", "website"),
        ("contact:website", "website"),
    ):
        val = str(tags.get(key) or "").strip()
        if val:
            contacts.append((ctype, val))

    emergency_tag = str(tags.get("emergency") or "").strip().lower()
    emergency_available: Optional[bool] = None
    if emergency_tag == "yes":
        emergency_available = True
    elif emergency_tag == "no":
        emergency_available = False

    ownership = _infer_ownership_from_tags(tags)
    facility_type = _infer_facility_type_from_tags(tags, ownership)

    return {
        "external_id": f"osm:{elem_type}/{elem_id}",
        "name": name,
        "facility_type": facility_type,
        "ownership": ownership,
        "address_line": address_line,
        "city": city,
        "district": district,
        "state": state,
        "pincode": pincode,
        "latitude": lat,
        "longitude": lon,
        "contacts": contacts,
        "emergency_available": emergency_available,
        "distance_km": round(haversine_km(origin_lat, origin_lon, lat, lon), 2),
    }


def fetch_osm_hospitals(
    latitude: float,
    longitude: float,
    radius_km: float = DEFAULT_RADIUS_KM,
    *,
    session: Optional[requests.Session] = None,
    timeout: int = 25,
) -> list[dict[str, Any]]:
    """Query OpenStreetMap Overpass API for nearby hospitals."""
    lat, lon = validate_coordinates(latitude, longitude)
    if not (0 < radius_km <= MAX_RADIUS_KM):
        raise ValidationError(f"Search radius must be between 0 and {MAX_RADIUS_KM} km.")

    radius_m = int(round(radius_km * 1000))
    query = build_overpass_query(lat, lon, radius_m)
    client = session or requests
    headers = {"User-Agent": OSM_USER_AGENT}
    try:
        resp = client.post(OSM_OVERPASS_URL, data={"data": query}, headers=headers, timeout=timeout)
        if resp.status_code == 429:
            raise DiscoveryError("OpenStreetMap Overpass API rate limit reached. Please retry shortly.")
        resp.raise_for_status()
        payload = resp.json()
    except DiscoveryError:
        raise
    except (requests.RequestException, ValueError) as exc:
        raise DiscoveryError(f"OpenStreetMap hospital search failed: {exc}") from exc

    elements = payload.get("elements") if isinstance(payload, dict) else None
    if not isinstance(elements, list):
        raise DiscoveryError("Unexpected OpenStreetMap response format.")

    seen_ids: set[str] = set()
    parsed: list[dict[str, Any]] = []
    for elem in elements:
        if not isinstance(elem, dict):
            continue
        item = _parse_osm_element(elem, lat, lon)
        if item is None or item["external_id"] in seen_ids:
            continue
        seen_ids.add(item["external_id"])
        parsed.append(item)

    parsed.sort(key=lambda h: (h["distance_km"], h["name"].lower()))
    return parsed


def ensure_osm_data_source(repo: HospitalReferralRepository) -> dict[str, Any]:
    """Ensure the OpenStreetMap Overpass data source record exists."""
    try:
        return repo.get_data_source(OSM_SOURCE_ID)
    except HospitalReferralError:
        return repo.create_data_source(
            OSM_SOURCE_NAME,
            source_type=SourceType.OTHER.value,
            source_id=OSM_SOURCE_ID,
            url="https://www.openstreetmap.org",
            reliability_level=ReliabilityLevel.UNVERIFIED.value,
            notes=(
                "Crowdsourced locations discovered via OpenStreetMap Overpass API. "
                "Details require independent verification before clinical reliance."
            ),
            changed_by="osm_discovery",
            _system_authorized=True,
        )


def save_discovered_hospitals(
    repo: HospitalReferralRepository,
    raw_hospitals: list[dict[str, Any]],
    *,
    fallback_state: str = "",
    fallback_district: str = "",
    changed_by: str = "osm_discovery",
) -> tuple[list[dict[str, Any]], int, int, int, list[str]]:
    """Persist discovered OSM hospitals in SQLite without duplicating existing records."""
    source = ensure_osm_data_source(repo)
    sid = source["source_id"]

    created_count = 0
    updated_count = 0
    unchanged_count = 0
    warnings: list[str] = []
    saved_results: list[dict[str, Any]] = []

    clean_fallback_state = ""
    if fallback_state:
        try:
            clean_fallback_state, _, _ = normalize_state(fallback_state)
        except ValidationError:
            clean_fallback_state = ""

    for item in raw_hospitals:
        state = item["state"] or clean_fallback_state
        if not state:
            warnings.append(
                f"Skipped '{item['name']}' ({item['external_id']}): state/UT unavailable from OpenStreetMap."
            )
            continue

        district = item["district"] or fallback_district
        inferred_note = ""
        if not item["state"] and clean_fallback_state:
            inferred_note = " State inferred from search location."

        existing = repo.find_hospital_by_source_external_id(sid, item["external_id"])
        if existing is None:
            existing = repo.find_hospital_by_identity(
                item["name"], state, district=district, pincode=item["pincode"]
            )

        if existing is not None:
            hid = existing["hospital_id"]
            updates: dict[str, Any] = {}
            # Fill only missing fields; never overwrite verified/curated data.
            if existing.get("verification_status") != VerificationStatus.VERIFIED.value:
                for field_name in ("address_line", "city", "district", "pincode"):
                    if not existing.get(field_name) and item.get(field_name):
                        updates[field_name] = item[field_name]
                if not existing.get("external_id") and not existing.get("source_id"):
                    updates["source_id"] = sid
                    updates["external_id"] = item["external_id"]
            if existing.get("latitude") is None and item.get("latitude") is not None:
                updates["latitude"] = item["latitude"]
                updates["longitude"] = item["longitude"]

            if updates:
                try:
                    repo.update_hospital(
                        hid, changed_by=changed_by,
                        _system_authorized=True, **updates
                    )
                    updated_count += 1
                except DuplicateRecordError:
                    unchanged_count += 1
            else:
                unchanged_count += 1
        else:
            note = (
                "Discovered via OpenStreetMap Overpass API; details unverified. "
                "Confirm emergency services, ICU, and ASV stock directly."
                + inferred_note
            )
            try:
                existing = repo.create_hospital(
                    item["name"],
                    state,
                    facility_type=item["facility_type"],
                    ownership=item["ownership"],
                    address_line=item["address_line"],
                    city=item["city"],
                    district=district,
                    pincode=item["pincode"],
                    latitude=item["latitude"],
                    longitude=item["longitude"],
                    verification_status=VerificationStatus.UNAVAILABLE.value,
                    source_id=sid,
                    external_id=item["external_id"],
                    notes=note,
                    changed_by=changed_by,
                    _system_authorized=True,
                )
                hid = existing["hospital_id"]
                created_count += 1
            except DuplicateRecordError:
                existing = repo.find_hospital_by_identity(
                    item["name"], state, district=district, pincode=item["pincode"]
                )
                if existing is None:
                    warnings.append(f"Skipped duplicate hospital '{item['name']}'.")
                    continue
                hid = existing["hospital_id"]
                unchanged_count += 1

        # Add contacts only if explicitly present in OSM (avoid duplicates)
        for ctype, value in item.get("contacts", []):
            try:
                repo.add_contact(
                    hid,
                    ctype,
                    value,
                    verification_status=VerificationStatus.UNAVAILABLE.value,
                    source_id=sid,
                    changed_by=changed_by,
                    _system_authorized=True,
                )
            except (DuplicateRecordError, ValidationError):
                continue

        # Record emergency department tag only if OSM explicitly specifies yes/no
        if item.get("emergency_available") is not None:
            existing_services = {
                s["service_code"]: s for s in repo.list_emergency_services(hid)
            }
            if "emergency_department" not in existing_services:
                repo.upsert_emergency_service(
                    hid,
                    "emergency_department",
                    "Emergency Department",
                    is_available=item["emergency_available"],
                    verification_status=VerificationStatus.UNAVAILABLE.value,
                    source_id=sid,
                    notes="From OpenStreetMap emergency=* tag; unverified.",
                    changed_by=changed_by,
                    _system_authorized=True,
                )

        detail = repo.get_hospital_detail(hid)
        detail["distance_km"] = item["distance_km"]
        detail["osm_external_id"] = item["external_id"]
        saved_results.append(detail)

    saved_results.sort(key=lambda d: (d["distance_km"], d["hospital"]["name"].lower()))
    return saved_results, created_count, updated_count, unchanged_count, warnings


def discover_nearby_hospitals(
    repo: HospitalReferralRepository,
    location: LocationResult,
    radius_km: float = DEFAULT_RADIUS_KM,
    *,
    max_results: int = DEFAULT_MAX_RESULTS,
    session: Optional[requests.Session] = None,
    enrich_missing_state: bool = True,
) -> DiscoveryResult:
    """Discover nearby hospitals via OpenStreetMap and persist them into SQLite."""
    lat, lon = validate_coordinates(location.latitude, location.longitude)
    fallback_state = location.state
    fallback_district = location.district

    if enrich_missing_state and not fallback_state:
        enriched = reverse_geocode_location(lat, lon, session=session)
        fallback_state = enriched.get("state", "")
        if not fallback_district:
            fallback_district = enriched.get("district", "")
        if not location.display_name and enriched.get("display_name"):
            location.display_name = enriched["display_name"]

    raw = fetch_osm_hospitals(lat, lon, radius_km=radius_km, session=session)
    saved, created, updated, unchanged, warnings = save_discovered_hospitals(
        repo,
        raw,
        fallback_state=fallback_state,
        fallback_district=fallback_district,
    )
    return DiscoveryResult(
        origin=location,
        hospitals=saved[:max_results],
        created_count=created,
        updated_count=updated,
        unchanged_count=unchanged,
        warnings=warnings,
    )
