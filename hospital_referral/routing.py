"""OSRM driving distance, estimated travel time, route geometry, and SQLite caching."""

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Union

import requests

from .db import transaction
from .discovery import LocationResult
from .models import ValidationError, parse_iso_timestamp, validate_coordinates

OSRM_BASE_URL = "https://router.project-osrm.org"
OSRM_ROUTE_URL = f"{OSRM_BASE_URL}/route/v1/driving"
OSRM_TABLE_URL = f"{OSRM_BASE_URL}/table/v1/driving"
OSRM_PROVIDER = "OSRM"
OSRM_PROFILE = "driving"
OSRM_USER_AGENT = "SerpentID-Hospital-Referral/1.0 (educational prototype)"

DEFAULT_ROUTE_TIMEOUT_SECONDS = 15
DEFAULT_ROUTE_TTL_SECONDS = 3600  # 1 hour for valid routes
UNREACHABLE_ROUTE_TTL_SECONDS = 900  # 15 minutes for unreachable pairs
DEFAULT_TABLE_BATCH_SIZE = 50
CACHE_COORD_PRECISION = 4  # ~11m rounding for stable cache keys

ETA_DISCLAIMER = (
    "Estimated driving time based on OSRM road network data. "
    "It does not account for live traffic, weather, or road closures "
    "and is not a guaranteed travel time."
)


@dataclass
class RouteResult:
    """Normalized driving route result ready for mapping and hospital ranking."""

    hospital_id: str
    origin_lat: Optional[float]
    origin_lon: Optional[float]
    dest_lat: Optional[float]
    dest_lon: Optional[float]
    status: str  # "ok" | "unreachable" | "invalid_coordinates" | "timeout" | "error"
    driving_distance_meters: Optional[float] = None
    driving_distance_km: Optional[float] = None
    duration_seconds: Optional[float] = None
    eta_minutes: Optional[float] = None
    eta_label: str = "Unavailable"
    eta_is_estimate: bool = True
    eta_disclaimer: str = ETA_DISCLAIMER
    geometry: Optional[dict[str, Any]] = None
    provider: str = OSRM_PROVIDER
    profile: str = OSRM_PROFILE
    from_cache: bool = False
    fetched_at: Optional[str] = None
    expires_at: Optional[str] = None
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict for UI, mapping, and ranking consumers."""
        return {
            "hospital_id": self.hospital_id,
            "origin": (
                {"latitude": self.origin_lat, "longitude": self.origin_lon}
                if self.origin_lat is not None and self.origin_lon is not None
                else None
            ),
            "destination": (
                {"latitude": self.dest_lat, "longitude": self.dest_lon}
                if self.dest_lat is not None and self.dest_lon is not None
                else None
            ),
            "status": self.status,
            "driving_distance_meters": self.driving_distance_meters,
            "driving_distance_km": self.driving_distance_km,
            "duration_seconds": self.duration_seconds,
            "eta_minutes": self.eta_minutes,
            "eta_label": self.eta_label,
            "eta_is_estimate": self.eta_is_estimate,
            "eta_disclaimer": self.eta_disclaimer,
            "geometry": self.geometry,
            "provider": self.provider,
            "profile": self.profile,
            "from_cache": self.from_cache,
            "fetched_at": self.fetched_at,
            "expires_at": self.expires_at,
            "error_message": self.error_message,
        }


def format_eta_estimate(duration_seconds: Optional[float]) -> str:
    """Format an estimated travel duration explicitly labelled as an estimate."""
    if duration_seconds is None or not math.isfinite(duration_seconds) or duration_seconds < 0:
        return "Unavailable"
    total_minutes = max(1, int(round(duration_seconds / 60.0))) if duration_seconds > 0 else 0
    if total_minutes < 60:
        return f"~{total_minutes} min (estimated, not guaranteed)"
    hours, minutes = divmod(total_minutes, 60)
    if minutes == 0:
        return f"~{hours} hr (estimated, not guaranteed)"
    return f"~{hours} hr {minutes} min (estimated, not guaranteed)"


def _coerce_finite_float(raw: Any, field_name: str) -> float:
    if raw is None or isinstance(raw, bool):
        raise ValidationError(f"{field_name} is required.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Invalid numeric {field_name}: {raw!r}") from exc
    if not math.isfinite(val):
        raise ValidationError(f"{field_name} must be finite.")
    return val


def _extract_origin_coords(
    origin: Union[LocationResult, tuple[Any, Any], list[Any], dict[str, Any]]
) -> tuple[float, float]:
    if isinstance(origin, LocationResult):
        lat_raw, lon_raw = origin.latitude, origin.longitude
    elif isinstance(origin, dict):
        lat_raw, lon_raw = origin.get("latitude"), origin.get("longitude")
    elif isinstance(origin, (tuple, list)) and len(origin) == 2:
        lat_raw, lon_raw = origin[0], origin[1]
    else:
        raise ValidationError("Origin must be a LocationResult, (lat, lon) tuple, or coordinate dict.")
    lat = _coerce_finite_float(lat_raw, "origin latitude")
    lon = _coerce_finite_float(lon_raw, "origin longitude")
    return validate_coordinates(lat, lon)


def _extract_hospital_target(record: dict[str, Any]) -> tuple[str, Optional[float], Optional[float], str]:
    """Extract (hospital_id, lat, lon, error_msg) from flat or hospital-detail dicts."""
    if not isinstance(record, dict):
        return "", None, None, "Invalid hospital record."
    hosp = record.get("hospital") if isinstance(record.get("hospital"), dict) else record
    hid = str(hosp.get("hospital_id") or "")
    lat_raw = hosp.get("latitude")
    lon_raw = hosp.get("longitude")
    try:
        lat = _coerce_finite_float(lat_raw, "destination latitude")
        lon = _coerce_finite_float(lon_raw, "destination longitude")
        lat, lon = validate_coordinates(lat, lon)
    except ValidationError as exc:
        return hid, None, None, str(exc)
    return hid, lat, lon, ""


def _build_cache_key(
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
    *,
    include_geometry: bool,
    profile: str = OSRM_PROFILE,
    provider: str = OSRM_PROVIDER,
) -> str:
    p = CACHE_COORD_PRECISION
    return (
        f"{provider}:{profile}:{1 if include_geometry else 0}:"
        f"{origin_lat:.{p}f},{origin_lon:.{p}f}->{dest_lat:.{p}f},{dest_lon:.{p}f}"
    )


def _validate_geojson_linestring(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    if raw.get("type") != "LineString":
        return None
    coords = raw.get("coordinates")
    if not isinstance(coords, list) or len(coords) < 2:
        return None
    clean_coords: list[list[float]] = []
    for pt in coords:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            return None
        try:
            lon = float(pt[0])
            lat = float(pt[1])
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(lon) and math.isfinite(lat)):
            return None
        clean_coords.append([lon, lat])
    return {"type": "LineString", "coordinates": clean_coords}


def _now_utc(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _make_ok_result(
    hospital_id: str,
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
    distance_meters: float,
    duration_seconds: float,
    *,
    geometry: Optional[dict[str, Any]] = None,
    from_cache: bool = False,
    fetched_at: Optional[str] = None,
    expires_at: Optional[str] = None,
) -> RouteResult:
    return RouteResult(
        hospital_id=hospital_id,
        origin_lat=origin_lat,
        origin_lon=origin_lon,
        dest_lat=dest_lat,
        dest_lon=dest_lon,
        status="ok",
        driving_distance_meters=round(distance_meters, 1),
        driving_distance_km=round(distance_meters / 1000.0, 2),
        duration_seconds=round(duration_seconds, 1),
        eta_minutes=round(duration_seconds / 60.0, 1),
        eta_label=format_eta_estimate(duration_seconds),
        geometry=geometry,
        from_cache=from_cache,
        fetched_at=fetched_at,
        expires_at=expires_at,
    )


def _make_failure_result(
    hospital_id: str,
    origin_lat: Optional[float],
    origin_lon: Optional[float],
    dest_lat: Optional[float],
    dest_lon: Optional[float],
    status: str,
    error_message: str,
    *,
    from_cache: bool = False,
    fetched_at: Optional[str] = None,
    expires_at: Optional[str] = None,
) -> RouteResult:
    return RouteResult(
        hospital_id=hospital_id,
        origin_lat=origin_lat,
        origin_lon=origin_lon,
        dest_lat=dest_lat,
        dest_lon=dest_lon,
        status=status,
        driving_distance_meters=None,
        driving_distance_km=None,
        duration_seconds=None,
        eta_minutes=None,
        eta_label="Unavailable",
        geometry=None,
        from_cache=from_cache,
        fetched_at=fetched_at,
        expires_at=expires_at,
        error_message=error_message,
    )


def _get_cached_route(
    conn: Optional[sqlite3.Connection],
    hospital_id: str,
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
    *,
    include_geometry: bool,
    now: datetime,
) -> Optional[RouteResult]:
    if conn is None:
        return None
    keys = [
        _build_cache_key(
            origin_lat, origin_lon, dest_lat, dest_lon, include_geometry=include_geometry
        )
    ]
    if not include_geometry:
        # Reuse a cached geometry-bearing route when only distance/ETA are needed.
        keys.append(
            _build_cache_key(
                origin_lat, origin_lon, dest_lat, dest_lon, include_geometry=True
            )
        )
    for key in keys:
        row = conn.execute("SELECT * FROM route_cache WHERE cache_key = ?", (key,)).fetchone()
        if row is None:
            continue
        expires = parse_iso_timestamp(row["expires_at"])
        if expires is None or expires <= now:
            continue
        if row["status"] == "ok":
            dist = row["distance_meters"]
            dur = row["duration_seconds"]
            if dist is None or dur is None:
                continue
            geom = None
            if row["geometry_json"]:
                try:
                    geom = _validate_geojson_linestring(json.loads(row["geometry_json"]))
                except ValueError:
                    geom = None
            return _make_ok_result(
                hospital_id,
                origin_lat,
                origin_lon,
                dest_lat,
                dest_lon,
                float(dist),
                float(dur),
                geometry=geom,
                from_cache=True,
                fetched_at=row["fetched_at"],
                expires_at=row["expires_at"],
            )
        if row["status"] == "unreachable":
            return _make_failure_result(
                hospital_id,
                origin_lat,
                origin_lon,
                dest_lat,
                dest_lon,
                "unreachable",
                "Destination unreachable by road (cached).",
                from_cache=True,
                fetched_at=row["fetched_at"],
                expires_at=row["expires_at"],
            )
    return None


def _store_cached_route(
    conn: Optional[sqlite3.Connection],
    result: RouteResult,
    *,
    include_geometry: bool,
    ttl_seconds: int,
    unreachable_ttl_seconds: int,
    now: datetime,
) -> None:
    if conn is None or result.status not in {"ok", "unreachable"}:
        return
    if (
        result.origin_lat is None
        or result.origin_lon is None
        or result.dest_lat is None
        or result.dest_lon is None
    ):
        return
    ttl = ttl_seconds if result.status == "ok" else unreachable_ttl_seconds
    if ttl <= 0:
        return
    fetched_at = now.isoformat()
    expires_at = (now + timedelta(seconds=ttl)).isoformat()
    result.fetched_at = fetched_at
    result.expires_at = expires_at

    key = _build_cache_key(
        result.origin_lat,
        result.origin_lon,
        result.dest_lat,
        result.dest_lon,
        include_geometry=include_geometry,
    )
    geom_json = json.dumps(result.geometry) if result.geometry is not None else None
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO route_cache (
                cache_key, hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
                profile, include_geometry, status, distance_meters, duration_seconds,
                geometry_json, provider, fetched_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                hospital_id = excluded.hospital_id,
                status = excluded.status,
                distance_meters = excluded.distance_meters,
                duration_seconds = excluded.duration_seconds,
                geometry_json = excluded.geometry_json,
                fetched_at = excluded.fetched_at,
                expires_at = excluded.expires_at
            """,
            (
                key,
                result.hospital_id,
                result.origin_lat,
                result.origin_lon,
                result.dest_lat,
                result.dest_lon,
                result.profile,
                1 if include_geometry else 0,
                result.status,
                result.driving_distance_meters,
                result.duration_seconds,
                geom_json,
                result.provider,
                fetched_at,
                expires_at,
            ),
        )


def purge_expired_routes(
    conn: sqlite3.Connection, *, now: Optional[datetime] = None
) -> int:
    """Delete expired route cache entries and return the number of rows removed."""
    cutoff = _now_utc(now).isoformat()
    with transaction(conn):
        cur = conn.execute("DELETE FROM route_cache WHERE expires_at <= ?", (cutoff,))
    return int(cur.rowcount or 0)


def _fetch_osrm_single_route(
    hospital_id: str,
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
    *,
    include_geometry: bool,
    session: Optional[requests.Session],
    timeout: int,
) -> RouteResult:
    url = f"{OSRM_ROUTE_URL}/{origin_lon},{origin_lat};{dest_lon},{dest_lat}"
    params = {
        "overview": "full" if include_geometry else "false",
        "geometries": "geojson",
        "steps": "false",
    }
    client = session or requests
    headers = {"User-Agent": OSRM_USER_AGENT}
    try:
        resp = client.get(url, params=params, headers=headers, timeout=timeout)
        if resp.status_code == 429:
            return _make_failure_result(
                hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
                "error", "OSRM routing rate limit reached.",
            )
        resp.raise_for_status()
        payload = resp.json()
    except requests.Timeout as exc:
        return _make_failure_result(
            hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
            "timeout", f"OSRM route request timed out: {exc}",
        )
    except (requests.RequestException, ValueError) as exc:
        return _make_failure_result(
            hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
            "error", f"OSRM route request failed: {exc}",
        )

    if not isinstance(payload, dict):
        return _make_failure_result(
            hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
            "error", "Malformed OSRM route response (expected JSON object).",
        )

    code = payload.get("code")
    if code in {"NoRoute", "NoSegment"}:
        return _make_failure_result(
            hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
            "unreachable", f"Hospital is unreachable by road ({code}).",
        )
    if code != "Ok":
        return _make_failure_result(
            hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
            "error", f"OSRM returned unexpected code: {code!r}",
        )

    routes = payload.get("routes")
    if not isinstance(routes, list) or not routes or not isinstance(routes[0], dict):
        return _make_failure_result(
            hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
            "error", "Malformed OSRM route response (missing routes[0]).",
        )

    route = routes[0]
    try:
        dist_m = _coerce_finite_float(route.get("distance"), "distance")
        dur_s = _coerce_finite_float(route.get("duration"), "duration")
    except ValidationError as exc:
        return _make_failure_result(
            hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
            "error", f"Malformed OSRM route metrics: {exc}",
        )
    if dist_m < 0 or dur_s < 0:
        return _make_failure_result(
            hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
            "error", "Malformed OSRM route metrics (negative distance or duration).",
        )

    geometry = _validate_geojson_linestring(route.get("geometry")) if include_geometry else None
    return _make_ok_result(
        hospital_id, origin_lat, origin_lon, dest_lat, dest_lon,
        dist_m, dur_s, geometry=geometry,
    )


def _fetch_osrm_table_batch(
    origin_lat: float,
    origin_lon: float,
    targets: list[tuple[int, str, float, float]],
    *,
    session: Optional[requests.Session],
    timeout: int,
) -> dict[int, RouteResult]:
    coords = [f"{origin_lon},{origin_lat}"] + [f"{lon},{lat}" for _, _, lat, lon in targets]
    dest_indices = ";".join(str(i) for i in range(1, len(targets) + 1))
    url = f"{OSRM_TABLE_URL}/{';'.join(coords)}"
    params = {
        "sources": "0",
        "destinations": dest_indices,
        "annotations": "distance,duration",
    }
    client = session or requests
    headers = {"User-Agent": OSRM_USER_AGENT}

    def _batch_fail(status: str, message: str) -> dict[int, RouteResult]:
        return {
            idx: _make_failure_result(hid, origin_lat, origin_lon, dlat, dlon, status, message)
            for idx, hid, dlat, dlon in targets
        }

    try:
        resp = client.get(url, params=params, headers=headers, timeout=timeout)
        if resp.status_code == 429:
            return _batch_fail("error", "OSRM table rate limit reached.")
        resp.raise_for_status()
        payload = resp.json()
    except requests.Timeout as exc:
        return _batch_fail("timeout", f"OSRM table request timed out: {exc}")
    except (requests.RequestException, ValueError) as exc:
        return _batch_fail("error", f"OSRM table request failed: {exc}")

    if not isinstance(payload, dict):
        return _batch_fail("error", "Malformed OSRM table response (expected JSON object).")

    code = payload.get("code")
    if code != "Ok":
        return _batch_fail("error", f"OSRM table returned unexpected code: {code!r}")

    distances = payload.get("distances")
    durations = payload.get("durations")
    if (
        not isinstance(distances, list)
        or not isinstance(durations, list)
        or not distances
        or not durations
        or not isinstance(distances[0], list)
        or not isinstance(durations[0], list)
        or len(distances[0]) != len(targets)
        or len(durations[0]) != len(targets)
    ):
        return _batch_fail("error", "Malformed OSRM table matrix dimensions.")

    dist_row = distances[0]
    dur_row = durations[0]
    results: dict[int, RouteResult] = {}
    for pos, (idx, hid, dlat, dlon) in enumerate(targets):
        raw_d = dist_row[pos]
        raw_t = dur_row[pos]
        if raw_d is None or raw_t is None:
            results[idx] = _make_failure_result(
                hid, origin_lat, origin_lon, dlat, dlon,
                "unreachable", "Hospital is unreachable by road.",
            )
            continue
        try:
            dist_m = _coerce_finite_float(raw_d, "distance")
            dur_s = _coerce_finite_float(raw_t, "duration")
        except ValidationError as exc:
            results[idx] = _make_failure_result(
                hid, origin_lat, origin_lon, dlat, dlon,
                "error", f"Malformed OSRM table entry: {exc}",
            )
            continue
        if dist_m < 0 or dur_s < 0:
            results[idx] = _make_failure_result(
                hid, origin_lat, origin_lon, dlat, dlon,
                "error", "Malformed OSRM table entry (negative distance or duration).",
            )
            continue
        results[idx] = _make_ok_result(hid, origin_lat, origin_lon, dlat, dlon, dist_m, dur_s)
    return results


def route_to_hospital(
    origin: Union[LocationResult, tuple[Any, Any], list[Any], dict[str, Any]],
    hospital: dict[str, Any],
    *,
    conn: Optional[sqlite3.Connection] = None,
    include_geometry: bool = True,
    ttl_seconds: int = DEFAULT_ROUTE_TTL_SECONDS,
    unreachable_ttl_seconds: int = UNREACHABLE_ROUTE_TTL_SECONDS,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_ROUTE_TIMEOUT_SECONDS,
    now: Optional[datetime] = None,
) -> RouteResult:
    """Calculate driving route distance, estimated travel time, and geometry to one hospital."""
    current = _now_utc(now)
    hid, dlat, dlon, dest_err = _extract_hospital_target(hospital)
    try:
        olat, olon = _extract_origin_coords(origin)
    except ValidationError as exc:
        return _make_failure_result(hid, None, None, dlat, dlon, "invalid_coordinates", str(exc))

    if dlat is None or dlon is None:
        return _make_failure_result(
            hid, olat, olon, None, None, "invalid_coordinates", dest_err
        )

    cached = _get_cached_route(
        conn, hid, olat, olon, dlat, dlon, include_geometry=include_geometry, now=current
    )
    if cached is not None:
        return cached

    result = _fetch_osrm_single_route(
        hid, olat, olon, dlat, dlon,
        include_geometry=include_geometry,
        session=session,
        timeout=timeout,
    )
    _store_cached_route(
        conn,
        result,
        include_geometry=include_geometry,
        ttl_seconds=ttl_seconds,
        unreachable_ttl_seconds=unreachable_ttl_seconds,
        now=current,
    )
    return result


def route_hospitals(
    origin: Union[LocationResult, tuple[Any, Any], list[Any], dict[str, Any]],
    hospitals: list[dict[str, Any]],
    *,
    conn: Optional[sqlite3.Connection] = None,
    include_geometry: bool = False,
    max_geometry_routes: Optional[int] = None,
    batch_size: int = DEFAULT_TABLE_BATCH_SIZE,
    ttl_seconds: int = DEFAULT_ROUTE_TTL_SECONDS,
    unreachable_ttl_seconds: int = UNREACHABLE_ROUTE_TTL_SECONDS,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_ROUTE_TIMEOUT_SECONDS,
    now: Optional[datetime] = None,
) -> list[RouteResult]:
    """Calculate driving distance and estimated ETA to multiple hospitals efficiently.

    Uses OSRM's Table API in batches for distance/duration, and optionally fetches
    full GeoJSON route geometries via the Route API (all reachable destinations or
    up to max_geometry_routes fastest reachable destinations).
    """
    if not hospitals:
        return []
    current = _now_utc(now)
    try:
        olat, olon = _extract_origin_coords(origin)
    except ValidationError as exc:
        out: list[RouteResult] = []
        for rec in hospitals:
            hid, dlat, dlon, _ = _extract_hospital_target(rec)
            out.append(
                _make_failure_result(hid, None, None, dlat, dlon, "invalid_coordinates", str(exc))
            )
        return out

    results: dict[int, RouteResult] = {}
    uncached_targets: list[tuple[int, str, float, float]] = []

    for idx, rec in enumerate(hospitals):
        hid, dlat, dlon, dest_err = _extract_hospital_target(rec)
        if dlat is None or dlon is None:
            results[idx] = _make_failure_result(
                hid, olat, olon, None, None, "invalid_coordinates", dest_err
            )
            continue
        cached = _get_cached_route(
            conn, hid, olat, olon, dlat, dlon, include_geometry=include_geometry, now=current
        )
        if cached is not None:
            results[idx] = cached
            continue
        uncached_targets.append((idx, hid, dlat, dlon))

    step = max(1, int(batch_size))
    for start in range(0, len(uncached_targets), step):
        batch = uncached_targets[start : start + step]
        batch_results = _fetch_osrm_table_batch(
            olat, olon, batch, session=session, timeout=timeout
        )
        for idx, res in batch_results.items():
            results[idx] = res
            if not include_geometry:
                _store_cached_route(
                    conn,
                    res,
                    include_geometry=False,
                    ttl_seconds=ttl_seconds,
                    unreachable_ttl_seconds=unreachable_ttl_seconds,
                    now=current,
                )
            elif res.status == "unreachable":
                _store_cached_route(
                    conn,
                    res,
                    include_geometry=True,
                    ttl_seconds=ttl_seconds,
                    unreachable_ttl_seconds=unreachable_ttl_seconds,
                    now=current,
                )

    if include_geometry:
        ok_indices = [
            idx
            for idx, _, _, _ in uncached_targets
            if results[idx].status == "ok" and results[idx].geometry is None
        ]
        ok_indices.sort(
            key=lambda i: (
                results[i].duration_seconds if results[i].duration_seconds is not None else float("inf")
            )
        )
        if max_geometry_routes is not None:
            geom_targets = ok_indices[: max(0, int(max_geometry_routes))]
            non_geom_targets = ok_indices[max(0, int(max_geometry_routes)) :]
        else:
            geom_targets = ok_indices
            non_geom_targets = []

        for idx in geom_targets:
            base = results[idx]
            detailed = _fetch_osrm_single_route(
                base.hospital_id, olat, olon, base.dest_lat, base.dest_lon,
                include_geometry=True,
                session=session,
                timeout=timeout,
            )
            if detailed.status == "ok":
                results[idx] = detailed
                _store_cached_route(
                    conn,
                    detailed,
                    include_geometry=True,
                    ttl_seconds=ttl_seconds,
                    unreachable_ttl_seconds=unreachable_ttl_seconds,
                    now=current,
                )
            elif detailed.status == "unreachable":
                results[idx] = detailed
                _store_cached_route(
                    conn,
                    detailed,
                    include_geometry=True,
                    ttl_seconds=ttl_seconds,
                    unreachable_ttl_seconds=unreachable_ttl_seconds,
                    now=current,
                )
            else:
                # Preserve valid table distance/ETA with geometry=None; do not invent geometry.
                base.error_message = detailed.error_message
                _store_cached_route(
                    conn,
                    base,
                    include_geometry=False,
                    ttl_seconds=ttl_seconds,
                    unreachable_ttl_seconds=unreachable_ttl_seconds,
                    now=current,
                )

        for idx in non_geom_targets:
            _store_cached_route(
                conn,
                results[idx],
                include_geometry=False,
                ttl_seconds=ttl_seconds,
                unreachable_ttl_seconds=unreachable_ttl_seconds,
                now=current,
            )

    return [results[i] for i in range(len(hospitals))]
