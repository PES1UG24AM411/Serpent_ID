"""Repository CRUD layer for the SerpentID Hospital Referral System."""

import json
import sqlite3
from datetime import datetime
from typing import Any, Optional

from serpent_utils import norm_name

from .db import transaction
from .models import (
    DEFAULT_STALE_AFTER_HOURS,
    DEMONSTRATION_DATA_LABEL,
    AsvType,
    ContactType,
    AuthorisationError,
    DuplicateRecordError,
    FacilityType,
    NotFoundError,
    OwnershipType,
    ReliabilityLevel,
    SourceType,
    StockAvailability,
    ValidationError,
    VerificationStatus,
    compute_effective_status,
    generate_hospital_id,
    normalize_contact_value,
    normalize_pincode,
    normalize_state,
    parse_iso_timestamp,
    utc_now_iso,
    validate_bool_optional,
    validate_coordinates,
    validate_enum,
    validate_non_negative_int,
    validate_verification_and_label,
)


def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    return dict(row) if row is not None else None


def _derive_availability(
    quantity_vials: Optional[int],
    min_threshold_vials: Optional[int],
) -> str:
    if quantity_vials is None:
        return StockAvailability.UNKNOWN.value
    if quantity_vials == 0:
        return StockAvailability.OUT_OF_STOCK.value
    if min_threshold_vials is not None and quantity_vials <= min_threshold_vials:
        return StockAvailability.LOW_STOCK.value
    return StockAvailability.IN_STOCK.value


def _handle_integrity_error(exc: sqlite3.IntegrityError, context: str) -> None:
    msg = str(exc).lower()
    if "unique constraint" in msg:
        raise DuplicateRecordError(f"Duplicate record ({context}): {exc}") from exc
    raise ValidationError(f"Database constraint violation ({context}): {exc}") from exc


def _enrich_status(
    record: dict[str, Any],
    max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    record["effective_status"] = compute_effective_status(
        record.get("verification_status", VerificationStatus.UNAVAILABLE.value),
        last_verified_at=record.get("last_verified_at"),
        last_updated_at=record.get("last_updated_at"),
        max_age_hours=max_age_hours,
        now=now,
    )
    record["is_demonstration_data"] = bool(
        record.get("is_synthetic", 0)
        or record.get("data_label") == DEMONSTRATION_DATA_LABEL
        or record.get("verification_status") == VerificationStatus.SIMULATED.value
    )
    return record


class HospitalReferralRepository:
    """Data-access layer for Indian hospitals, facilities, ASV stock, and audit logs."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    @staticmethod
    def _require_admin_actor(actor: Optional[dict[str, Any]]) -> str:
        """Require an authenticated, admin/administrator actor for mutations."""
        if not isinstance(actor, dict):
            raise AuthorisationError("Administrator authentication is required.")
        identity = str(actor.get("identity") or actor.get("username") or "").strip()
        role = str(actor.get("role") or "").strip().lower()
        if not identity:
            raise AuthorisationError("Authenticated administrator identity is required.")
        if role not in {"admin", "administrator"}:
            raise AuthorisationError("Administrator role is required.")
        return identity

    def _resolve_mutation_actor(
        self,
        admin_actor: Optional[dict[str, Any]],
        *,
        _system_authorized: bool = False,
        changed_by: str = "system",
    ) -> str:
        if _system_authorized:
            if changed_by == "system":
                return "system"
            return str(changed_by).strip() or "system"
        return self._require_admin_actor(admin_actor)

    def _log_history(
        self,
        *,
        entity_type: str,
        entity_id: Any,
        action: str,
        hospital_id: str = "",
        changed_by: str = "system",
        source_id: Optional[str] = None,
        previous: Optional[dict[str, Any]] = None,
        new: Optional[dict[str, Any]] = None,
        summary: str = "",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO update_history (
                entity_type, entity_id, hospital_id, action, changed_by,
                source_id, previous_json, new_json, summary, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity_type,
                str(entity_id),
                hospital_id,
                action,
                str(changed_by or "system"),
                source_id,
                json.dumps(previous, sort_keys=True) if previous is not None else None,
                json.dumps(new, sort_keys=True) if new is not None else None,
                summary,
                utc_now_iso(),
            ),
        )

    def _validate_source_exists(self, source_id: Optional[str]) -> Optional[str]:
        if source_id is None:
            return None
        sid = str(source_id).strip()
        if not sid:
            return None
        row = self.conn.execute(
            "SELECT source_id FROM data_sources WHERE source_id = ?", (sid,)
        ).fetchone()
        if row is None:
            raise ValidationError(f"Unknown data source_id: {sid!r}")
        return sid

    def _ensure_hospital_exists(self, hospital_id: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM hospitals WHERE hospital_id = ?", (hospital_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Hospital not found: {hospital_id!r}")
        return dict(row)

    # ------------------------------------------------------------------
    # Data Sources CRUD
    # ------------------------------------------------------------------
    def create_data_source(
        self,
        name: str,
        source_type: str = SourceType.OTHER.value,
        *,
        source_id: Optional[str] = None,
        url: str = "",
        contact_info: str = "",
        reliability_level: str = ReliabilityLevel.UNVERIFIED.value,
        notes: str = "",
        changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
        _system_authorized: bool = False,
    ) -> dict[str, Any]:
        changed_by = self._resolve_mutation_actor(
            admin_actor, _system_authorized=_system_authorized, changed_by=changed_by
        )
        clean_name = str(name or "").strip()
        name_norm = norm_name(clean_name)
        if not name_norm:
            raise ValidationError("Data source name is required.")
        sid = norm_name(source_id) if source_id else f"src_{name_norm}"
        stype = validate_enum(source_type, SourceType, "source_type")
        reliability = validate_enum(reliability_level, ReliabilityLevel, "reliability_level")
        now_ts = utc_now_iso()

        with transaction(self.conn):
            try:
                self.conn.execute(
                    """
                    INSERT INTO data_sources (
                        source_id, name, name_norm, source_type, url, contact_info,
                        reliability_level, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid, clean_name, name_norm, stype, str(url or "").strip(),
                        str(contact_info or "").strip(), reliability,
                        str(notes or "").strip(), now_ts, now_ts,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                _handle_integrity_error(exc, "create_data_source")
            created = self.get_data_source(sid)
            self._log_history(
                entity_type="data_source",
                entity_id=sid,
                action="create",
                changed_by=changed_by,
                source_id=sid,
                new=created,
                summary=f"Created data source {clean_name}",
            )
        return created

    def get_data_source(self, source_id: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM data_sources WHERE source_id = ?", (source_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Data source not found: {source_id!r}")
        return dict(row)

    def list_data_sources(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM data_sources ORDER BY name ASC").fetchall()
        return [dict(r) for r in rows]

    def update_data_source(
        self, source_id: str, changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None, **fields: Any
    ) -> dict[str, Any]:
        changed_by = self._resolve_mutation_actor(admin_actor, changed_by=changed_by)
        previous = self.get_data_source(source_id)
        allowed = {"name", "source_type", "url", "contact_info", "reliability_level", "notes"}
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                raise ValidationError(f"Unsupported data_source field: {key!r}")
            if key == "name":
                clean = str(value or "").strip()
                nm = norm_name(clean)
                if not nm:
                    raise ValidationError("Data source name cannot be empty.")
                updates["name"] = clean
                updates["name_norm"] = nm
            elif key == "source_type":
                updates["source_type"] = validate_enum(value, SourceType, "source_type")
            elif key == "reliability_level":
                updates["reliability_level"] = validate_enum(
                    value, ReliabilityLevel, "reliability_level"
                )
            else:
                updates[key] = str(value or "").strip()

        if not updates:
            return previous
        updates["updated_at"] = utc_now_iso()
        set_sql = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [source_id]
        with transaction(self.conn):
            try:
                self.conn.execute(f"UPDATE data_sources SET {set_sql} WHERE source_id = ?", params)
            except sqlite3.IntegrityError as exc:
                _handle_integrity_error(exc, "update_data_source")
            updated = self.get_data_source(source_id)
            self._log_history(
                entity_type="data_source",
                entity_id=source_id,
                action="update",
                changed_by=changed_by,
                source_id=source_id,
                previous=previous,
                new=updated,
                summary=f"Updated data source {source_id}",
            )
        return updated

    def delete_data_source(
        self, source_id: str, changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
    ) -> None:
        changed_by = self._resolve_mutation_actor(admin_actor, changed_by=changed_by)
        previous = self.get_data_source(source_id)
        with transaction(self.conn):
            self.conn.execute("DELETE FROM data_sources WHERE source_id = ?", (source_id,))
            self._log_history(
                entity_type="data_source",
                entity_id=source_id,
                action="delete",
                changed_by=changed_by,
                previous=previous,
                summary=f"Deleted data source {source_id}",
            )

    # ------------------------------------------------------------------
    # Hospitals CRUD
    # ------------------------------------------------------------------
    def create_hospital(
        self,
        name: str,
        state: str,
        *,
        hospital_id: Optional[str] = None,
        facility_type: str = FacilityType.OTHER.value,
        ownership: str = OwnershipType.UNKNOWN.value,
        address_line: str = "",
        city: str = "",
        district: str = "",
        pincode: str = "",
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        is_active: bool = True,
        verification_status: str = VerificationStatus.UNAVAILABLE.value,
        data_label: str = "",
        source_id: Optional[str] = None,
        external_id: str = "",
        last_verified_at: Optional[str] = None,
        notes: str = "",
        changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
        _system_authorized: bool = False,
    ) -> dict[str, Any]:
        changed_by = self._resolve_mutation_actor(
            admin_actor, _system_authorized=_system_authorized, changed_by=changed_by
        )
        clean_name = str(name or "").strip()
        name_norm = norm_name(clean_name)
        if not name_norm:
            raise ValidationError("Hospital name is required.")

        state_display, state_norm, state_code = normalize_state(state)
        clean_district = str(district or "").strip()
        district_norm = norm_name(clean_district)
        clean_pin = normalize_pincode(pincode)
        lat, lon = validate_coordinates(latitude, longitude)
        ftype = validate_enum(facility_type, FacilityType, "facility_type")
        own = validate_enum(ownership, OwnershipType, "ownership")
        active_flag = validate_bool_optional(is_active, "is_active")
        v_status, _, label = validate_verification_and_label(
            verification_status, data_label=data_label
        )
        sid = self._validate_source_exists(source_id)
        verified_ts = (
            parse_iso_timestamp(last_verified_at).isoformat()
            if last_verified_at
            else (utc_now_iso() if v_status == VerificationStatus.VERIFIED.value else None)
        )
        hid = (
            str(hospital_id).strip()
            if hospital_id is not None and str(hospital_id).strip()
            else generate_hospital_id(state_display, clean_name, clean_district, clean_pin)
        )
        now_ts = utc_now_iso()

        with transaction(self.conn):
            try:
                self.conn.execute(
                    """
                    INSERT INTO hospitals (
                        hospital_id, name, name_norm, facility_type, ownership,
                        address_line, city, district, district_norm,
                        state, state_norm, state_code, pincode,
                        latitude, longitude, is_active,
                        verification_status, data_label, source_id, external_id,
                        last_verified_at, last_updated_at, created_at, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        hid, clean_name, name_norm, ftype, own,
                        str(address_line or "").strip(), str(city or "").strip(),
                        clean_district, district_norm,
                        state_display, state_norm, state_code, clean_pin,
                        lat, lon, active_flag,
                        v_status, label, sid, str(external_id or "").strip(),
                        verified_ts, now_ts, now_ts, str(notes or "").strip(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                _handle_integrity_error(exc, "create_hospital")
            created = _row_to_dict(
                self.conn.execute("SELECT * FROM hospitals WHERE hospital_id = ?", (hid,)).fetchone()
            )
            self._log_history(
                entity_type="hospital",
                entity_id=hid,
                hospital_id=hid,
                action="create",
                changed_by=changed_by,
                source_id=sid,
                new=created,
                summary=f"Created hospital {clean_name} ({state_display})",
            )
        return _enrich_status(created)

    def get_hospital(
        self,
        hospital_id: str,
        *,
        max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        record = self._ensure_hospital_exists(hospital_id)
        return _enrich_status(record, max_age_hours=max_age_hours, now=now)

    def find_hospital_by_source_external_id(
        self, source_id: str, external_id: str
    ) -> Optional[dict[str, Any]]:
        sid = str(source_id or "").strip()
        ext_id = str(external_id or "").strip()
        if not sid or not ext_id:
            return None
        row = self.conn.execute(
            "SELECT * FROM hospitals WHERE source_id = ? AND external_id = ?",
            (sid, ext_id),
        ).fetchone()
        return _enrich_status(dict(row)) if row is not None else None

    def find_hospital_by_identity(
        self, name: str, state: str, district: str = "", pincode: str = ""
    ) -> Optional[dict[str, Any]]:
        name_norm = norm_name(name)
        if not name_norm:
            return None
        try:
            _, state_norm, _ = normalize_state(state)
            pin = normalize_pincode(pincode)
        except ValidationError:
            return None
        district_norm = norm_name(district)
        row = self.conn.execute(
            """
            SELECT * FROM hospitals
            WHERE name_norm = ? AND state_norm = ? AND district_norm = ? AND pincode = ?
            """,
            (name_norm, state_norm, district_norm, pin),
        ).fetchone()
        return _enrich_status(dict(row)) if row is not None else None

    def get_hospital_detail(
        self,
        hospital_id: str,
        *,
        max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        hospital = self.get_hospital(hospital_id, max_age_hours=max_age_hours, now=now)
        return {
            "hospital": hospital,
            "contacts": self.list_contacts(hospital_id, max_age_hours=max_age_hours, now=now),
            "emergency_services": self.list_emergency_services(
                hospital_id, max_age_hours=max_age_hours, now=now
            ),
            "facility": self.get_facility(hospital_id, max_age_hours=max_age_hours, now=now),
            "asv_stock": self.list_asv_stock(
                hospital_id=hospital_id, max_age_hours=max_age_hours, now=now
            ),
        }

    def list_hospitals(
        self,
        *,
        state: Optional[str] = None,
        district: Optional[str] = None,
        city: Optional[str] = None,
        query: Optional[str] = None,
        facility_type: Optional[str] = None,
        verification_status: Optional[str] = None,
        active_only: bool = True,
        has_icu: Optional[bool] = None,
        has_asv_stock: Optional[bool] = None,
        max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
        now: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if active_only:
            clauses.append("h.is_active = 1")
        if state:
            _, st_norm, _ = normalize_state(state)
            clauses.append("h.state_norm = ?")
            params.append(st_norm)
        if district:
            clauses.append("h.district_norm = ?")
            params.append(norm_name(district))
        if city:
            clauses.append("LOWER(h.city) LIKE ?")
            params.append(f"%{city.strip().lower()}%")
        if query:
            like = f"%{query.strip().lower()}%"
            clauses.append("(LOWER(h.name) LIKE ? OR LOWER(h.city) LIKE ? OR LOWER(h.district) LIKE ?)")
            params.extend([like, like, like])
        if facility_type:
            clauses.append("h.facility_type = ?")
            params.append(validate_enum(facility_type, FacilityType, "facility_type"))
        if has_icu is True:
            clauses.append(
                "EXISTS (SELECT 1 FROM hospital_facilities f "
                "WHERE f.hospital_id = h.hospital_id AND f.has_icu = 1)"
            )
        if has_asv_stock is True:
            clauses.append(
                "EXISTS (SELECT 1 FROM asv_stock_records a "
                "WHERE a.hospital_id = h.hospital_id "
                "AND a.availability_status IN ('in_stock', 'low_stock'))"
            )

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT h.* FROM hospitals h {where_sql} ORDER BY h.state ASC, h.name ASC",
            params,
        ).fetchall()
        results = [_enrich_status(dict(r), max_age_hours=max_age_hours, now=now) for r in rows]

        if verification_status:
            wanted = validate_enum(verification_status, VerificationStatus, "verification_status")
            results = [r for r in results if r["effective_status"] == wanted]
        return results

    def update_hospital(
        self, hospital_id: str, changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
        _system_authorized: bool = False, **fields: Any
    ) -> dict[str, Any]:
        changed_by = self._resolve_mutation_actor(
            admin_actor, _system_authorized=_system_authorized, changed_by=changed_by
        )
        previous = self._ensure_hospital_exists(hospital_id)
        allowed = {
            "name", "facility_type", "ownership", "address_line", "city", "district",
            "state", "pincode", "latitude", "longitude", "is_active",
            "verification_status", "data_label", "source_id", "external_id",
            "last_verified_at", "notes",
        }
        updates: dict[str, Any] = {}
        for key in fields:
            if key not in allowed:
                raise ValidationError(f"Unsupported hospital field: {key!r}")

        if "name" in fields:
            clean = str(fields["name"] or "").strip()
            nm = norm_name(clean)
            if not nm:
                raise ValidationError("Hospital name cannot be empty.")
            updates["name"] = clean
            updates["name_norm"] = nm
        if "state" in fields:
            st_display, st_norm, st_code = normalize_state(fields["state"])
            updates["state"] = st_display
            updates["state_norm"] = st_norm
            updates["state_code"] = st_code
        if "district" in fields:
            clean_dist = str(fields["district"] or "").strip()
            updates["district"] = clean_dist
            updates["district_norm"] = norm_name(clean_dist)
        if "pincode" in fields:
            updates["pincode"] = normalize_pincode(fields["pincode"])
        if "latitude" in fields or "longitude" in fields:
            lat = fields.get("latitude", previous["latitude"])
            lon = fields.get("longitude", previous["longitude"])
            lat, lon = validate_coordinates(lat, lon)
            updates["latitude"] = lat
            updates["longitude"] = lon
        if "facility_type" in fields:
            updates["facility_type"] = validate_enum(
                fields["facility_type"], FacilityType, "facility_type"
            )
        if "ownership" in fields:
            updates["ownership"] = validate_enum(
                fields["ownership"], OwnershipType, "ownership"
            )
        if "is_active" in fields:
            updates["is_active"] = validate_bool_optional(fields["is_active"], "is_active")
        if "source_id" in fields:
            updates["source_id"] = self._validate_source_exists(fields["source_id"])
        for text_field in ("address_line", "city", "external_id", "notes"):
            if text_field in fields:
                updates[text_field] = str(fields[text_field] or "").strip()

        if "verification_status" in fields or "data_label" in fields:
            v_status, _, label = validate_verification_and_label(
                fields.get("verification_status", previous["verification_status"]),
                data_label=fields.get("data_label", previous["data_label"]),
            )
            updates["verification_status"] = v_status
            updates["data_label"] = label
        if "last_verified_at" in fields:
            raw_ts = fields["last_verified_at"]
            updates["last_verified_at"] = (
                parse_iso_timestamp(raw_ts).isoformat() if raw_ts else None
            )

        if not updates:
            return _enrich_status(previous)
        updates["last_updated_at"] = utc_now_iso()
        set_sql = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [hospital_id]
        with transaction(self.conn):
            try:
                self.conn.execute(f"UPDATE hospitals SET {set_sql} WHERE hospital_id = ?", params)
            except sqlite3.IntegrityError as exc:
                _handle_integrity_error(exc, "update_hospital")
            updated = self._ensure_hospital_exists(hospital_id)
            self._log_history(
                entity_type="hospital",
                entity_id=hospital_id,
                hospital_id=hospital_id,
                action="update",
                changed_by=changed_by,
                source_id=updated.get("source_id"),
                previous=previous,
                new=updated,
                summary=f"Updated hospital {hospital_id}",
            )
        return _enrich_status(updated)

    def delete_hospital(
        self, hospital_id: str, changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
    ) -> None:
        changed_by = self._resolve_mutation_actor(admin_actor, changed_by=changed_by)
        previous = self._ensure_hospital_exists(hospital_id)
        with transaction(self.conn):
            self.conn.execute("DELETE FROM hospitals WHERE hospital_id = ?", (hospital_id,))
            self._log_history(
                entity_type="hospital",
                entity_id=hospital_id,
                hospital_id=hospital_id,
                action="delete",
                changed_by=changed_by,
                source_id=previous.get("source_id"),
                previous=previous,
                summary=f"Deleted hospital {previous['name']} ({hospital_id})",
            )

    # ------------------------------------------------------------------
    # Contacts CRUD
    # ------------------------------------------------------------------
    def add_contact(
        self,
        hospital_id: str,
        contact_type: str,
        value: str,
        *,
        label: str = "",
        is_primary: bool = False,
        verification_status: str = VerificationStatus.UNAVAILABLE.value,
        data_label: str = "",
        source_id: Optional[str] = None,
        last_verified_at: Optional[str] = None,
        changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
        _system_authorized: bool = False,
    ) -> dict[str, Any]:
        changed_by = self._resolve_mutation_actor(
            admin_actor, _system_authorized=_system_authorized, changed_by=changed_by
        )
        self._ensure_hospital_exists(hospital_id)
        ctype = validate_enum(contact_type, ContactType, "contact_type")
        clean_value = str(value or "").strip()
        value_norm = normalize_contact_value(ctype, clean_value)
        primary_flag = validate_bool_optional(is_primary, "is_primary")
        v_status, _, d_label = validate_verification_and_label(
            verification_status, data_label=data_label
        )
        sid = self._validate_source_exists(source_id)
        verified_ts = (
            parse_iso_timestamp(last_verified_at).isoformat()
            if last_verified_at
            else (utc_now_iso() if v_status == VerificationStatus.VERIFIED.value else None)
        )
        now_ts = utc_now_iso()

        with transaction(self.conn):
            try:
                cur = self.conn.execute(
                    """
                    INSERT INTO hospital_contacts (
                        hospital_id, contact_type, value, value_norm, label, is_primary,
                        verification_status, data_label, source_id, last_verified_at, last_updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        hospital_id, ctype, clean_value, value_norm, str(label or "").strip(),
                        primary_flag, v_status, d_label, sid, verified_ts, now_ts,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                _handle_integrity_error(exc, "add_contact")
            cid = cur.lastrowid
            created = _row_to_dict(
                self.conn.execute(
                    "SELECT * FROM hospital_contacts WHERE contact_id = ?", (cid,)
                ).fetchone()
            )
            self._log_history(
                entity_type="contact",
                entity_id=cid,
                hospital_id=hospital_id,
                action="create",
                changed_by=changed_by,
                source_id=sid,
                new=created,
                summary=f"Added {ctype} contact for {hospital_id}",
            )
        return _enrich_status(created)

    def list_contacts(
        self,
        hospital_id: str,
        *,
        max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
        now: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM hospital_contacts
            WHERE hospital_id = ?
            ORDER BY is_primary DESC, contact_type ASC, contact_id ASC
            """,
            (hospital_id,),
        ).fetchall()
        return [_enrich_status(dict(r), max_age_hours=max_age_hours, now=now) for r in rows]

    def update_contact(
        self, contact_id: int, changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None, **fields: Any
    ) -> dict[str, Any]:
        changed_by = self._resolve_mutation_actor(admin_actor, changed_by=changed_by)
        row = self.conn.execute(
            "SELECT * FROM hospital_contacts WHERE contact_id = ?", (contact_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Contact not found: {contact_id}")
        previous = dict(row)
        allowed = {
            "contact_type", "value", "label", "is_primary",
            "verification_status", "data_label", "source_id", "last_verified_at",
        }
        updates: dict[str, Any] = {}
        for key in fields:
            if key not in allowed:
                raise ValidationError(f"Unsupported contact field: {key!r}")

        ctype = validate_enum(
            fields.get("contact_type", previous["contact_type"]), ContactType, "contact_type"
        )
        if "contact_type" in fields:
            updates["contact_type"] = ctype
        if "value" in fields or "contact_type" in fields:
            clean_val = str(fields.get("value", previous["value"]) or "").strip()
            updates["value"] = clean_val
            updates["value_norm"] = normalize_contact_value(ctype, clean_val)
        if "label" in fields:
            updates["label"] = str(fields["label"] or "").strip()
        if "is_primary" in fields:
            updates["is_primary"] = validate_bool_optional(fields["is_primary"], "is_primary")
        if "source_id" in fields:
            updates["source_id"] = self._validate_source_exists(fields["source_id"])
        if "verification_status" in fields or "data_label" in fields:
            v_status, _, d_label = validate_verification_and_label(
                fields.get("verification_status", previous["verification_status"]),
                data_label=fields.get("data_label", previous["data_label"]),
            )
            updates["verification_status"] = v_status
            updates["data_label"] = d_label
        if "last_verified_at" in fields:
            raw_ts = fields["last_verified_at"]
            updates["last_verified_at"] = (
                parse_iso_timestamp(raw_ts).isoformat() if raw_ts else None
            )

        if not updates:
            return _enrich_status(previous)
        updates["last_updated_at"] = utc_now_iso()
        set_sql = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [contact_id]
        with transaction(self.conn):
            try:
                self.conn.execute(
                    f"UPDATE hospital_contacts SET {set_sql} WHERE contact_id = ?", params
                )
            except sqlite3.IntegrityError as exc:
                _handle_integrity_error(exc, "update_contact")
            updated = _row_to_dict(
                self.conn.execute(
                    "SELECT * FROM hospital_contacts WHERE contact_id = ?", (contact_id,)
                ).fetchone()
            )
            self._log_history(
                entity_type="contact",
                entity_id=contact_id,
                hospital_id=previous["hospital_id"],
                action="update",
                changed_by=changed_by,
                source_id=updated.get("source_id"),
                previous=previous,
                new=updated,
                summary=f"Updated contact {contact_id}",
            )
        return _enrich_status(updated)

    def delete_contact(
        self, contact_id: int, changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
    ) -> None:
        changed_by = self._resolve_mutation_actor(admin_actor, changed_by=changed_by)
        row = self.conn.execute(
            "SELECT * FROM hospital_contacts WHERE contact_id = ?", (contact_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Contact not found: {contact_id}")
        previous = dict(row)
        with transaction(self.conn):
            self.conn.execute("DELETE FROM hospital_contacts WHERE contact_id = ?", (contact_id,))
            self._log_history(
                entity_type="contact",
                entity_id=contact_id,
                hospital_id=previous["hospital_id"],
                action="delete",
                changed_by=changed_by,
                source_id=previous.get("source_id"),
                previous=previous,
                summary=f"Deleted contact {contact_id}",
            )

    # ------------------------------------------------------------------
    # Emergency Services CRUD
    # ------------------------------------------------------------------
    def upsert_emergency_service(
        self,
        hospital_id: str,
        service_code: str,
        service_name: str,
        *,
        is_available: Optional[bool] = None,
        is_24x7: Optional[bool] = None,
        verification_status: str = VerificationStatus.UNAVAILABLE.value,
        data_label: str = "",
        source_id: Optional[str] = None,
        last_verified_at: Optional[str] = None,
        notes: str = "",
        changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
        _system_authorized: bool = False,
    ) -> dict[str, Any]:
        changed_by = self._resolve_mutation_actor(
            admin_actor, _system_authorized=_system_authorized, changed_by=changed_by
        )
        self._ensure_hospital_exists(hospital_id)
        code = norm_name(service_code)
        if not code:
            raise ValidationError("service_code is required.")
        clean_name = str(service_name or "").strip()
        if not clean_name:
            raise ValidationError("service_name is required.")
        avail = validate_bool_optional(is_available, "is_available")
        h24 = validate_bool_optional(is_24x7, "is_24x7")
        v_status, _, d_label = validate_verification_and_label(
            verification_status, data_label=data_label
        )
        sid = self._validate_source_exists(source_id)
        verified_ts = (
            parse_iso_timestamp(last_verified_at).isoformat()
            if last_verified_at
            else (utc_now_iso() if v_status == VerificationStatus.VERIFIED.value else None)
        )
        now_ts = utc_now_iso()

        existing_row = self.conn.execute(
            "SELECT * FROM hospital_emergency_services WHERE hospital_id = ? AND service_code = ?",
            (hospital_id, code),
        ).fetchone()
        previous = dict(existing_row) if existing_row else None

        with transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO hospital_emergency_services (
                    hospital_id, service_code, service_name, is_available, is_24x7,
                    verification_status, data_label, source_id, last_verified_at,
                    last_updated_at, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(hospital_id, service_code) DO UPDATE SET
                    service_name = excluded.service_name,
                    is_available = excluded.is_available,
                    is_24x7 = excluded.is_24x7,
                    verification_status = excluded.verification_status,
                    data_label = excluded.data_label,
                    source_id = excluded.source_id,
                    last_verified_at = excluded.last_verified_at,
                    last_updated_at = excluded.last_updated_at,
                    notes = excluded.notes
                """,
                (
                    hospital_id, code, clean_name, avail, h24,
                    v_status, d_label, sid, verified_ts, now_ts, str(notes or "").strip(),
                ),
            )
            saved = _row_to_dict(
                self.conn.execute(
                    "SELECT * FROM hospital_emergency_services "
                    "WHERE hospital_id = ? AND service_code = ?",
                    (hospital_id, code),
                ).fetchone()
            )
            self._log_history(
                entity_type="emergency_service",
                entity_id=saved["service_id"],
                hospital_id=hospital_id,
                action="update" if previous else "create",
                changed_by=changed_by,
                source_id=sid,
                previous=previous,
                new=saved,
                summary=f"{'Updated' if previous else 'Added'} emergency service {code}",
            )
        return _enrich_status(saved)

    def list_emergency_services(
        self,
        hospital_id: str,
        *,
        max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
        now: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM hospital_emergency_services WHERE hospital_id = ? ORDER BY service_code ASC",
            (hospital_id,),
        ).fetchall()
        return [_enrich_status(dict(r), max_age_hours=max_age_hours, now=now) for r in rows]

    def delete_emergency_service(
        self, hospital_id: str, service_code: str, changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
    ) -> None:
        changed_by = self._resolve_mutation_actor(admin_actor, changed_by=changed_by)
        code = norm_name(service_code)
        row = self.conn.execute(
            "SELECT * FROM hospital_emergency_services WHERE hospital_id = ? AND service_code = ?",
            (hospital_id, code),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Emergency service {code!r} not found for {hospital_id}")
        previous = dict(row)
        with transaction(self.conn):
            self.conn.execute(
                "DELETE FROM hospital_emergency_services WHERE service_id = ?",
                (previous["service_id"],),
            )
            self._log_history(
                entity_type="emergency_service",
                entity_id=previous["service_id"],
                hospital_id=hospital_id,
                action="delete",
                changed_by=changed_by,
                source_id=previous.get("source_id"),
                previous=previous,
                summary=f"Deleted emergency service {code}",
            )

    # ------------------------------------------------------------------
    # ICU & Other Facilities CRUD
    # ------------------------------------------------------------------
    def upsert_facility(
        self,
        hospital_id: str,
        *,
        has_icu: Optional[bool] = None,
        icu_beds_total: Optional[int] = None,
        icu_beds_available: Optional[int] = None,
        has_ventilator: Optional[bool] = None,
        ventilators_total: Optional[int] = None,
        has_dialysis: Optional[bool] = None,
        has_blood_bank: Optional[bool] = None,
        has_20wbct_lab: Optional[bool] = None,
        has_ambulance: Optional[bool] = None,
        has_oxygen_supply: Optional[bool] = None,
        has_picu_nicu: Optional[bool] = None,
        verification_status: str = VerificationStatus.UNAVAILABLE.value,
        data_label: str = "",
        source_id: Optional[str] = None,
        last_verified_at: Optional[str] = None,
        notes: str = "",
        changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        changed_by = self._resolve_mutation_actor(admin_actor, changed_by=changed_by)
        self._ensure_hospital_exists(hospital_id)
        icu_total = validate_non_negative_int(icu_beds_total, "icu_beds_total")
        icu_avail = validate_non_negative_int(icu_beds_available, "icu_beds_available")
        vent_total = validate_non_negative_int(ventilators_total, "ventilators_total")
        if icu_total is not None and icu_avail is not None and icu_avail > icu_total:
            raise ValidationError("icu_beds_available cannot exceed icu_beds_total.")

        v_status, _, d_label = validate_verification_and_label(
            verification_status, data_label=data_label
        )
        sid = self._validate_source_exists(source_id)
        verified_ts = (
            parse_iso_timestamp(last_verified_at).isoformat()
            if last_verified_at
            else (utc_now_iso() if v_status == VerificationStatus.VERIFIED.value else None)
        )
        now_ts = utc_now_iso()

        existing_row = self.conn.execute(
            "SELECT * FROM hospital_facilities WHERE hospital_id = ?", (hospital_id,)
        ).fetchone()
        previous = dict(existing_row) if existing_row else None

        values = (
            hospital_id,
            validate_bool_optional(has_icu, "has_icu"),
            icu_total,
            icu_avail,
            validate_bool_optional(has_ventilator, "has_ventilator"),
            vent_total,
            validate_bool_optional(has_dialysis, "has_dialysis"),
            validate_bool_optional(has_blood_bank, "has_blood_bank"),
            validate_bool_optional(has_20wbct_lab, "has_20wbct_lab"),
            validate_bool_optional(has_ambulance, "has_ambulance"),
            validate_bool_optional(has_oxygen_supply, "has_oxygen_supply"),
            validate_bool_optional(has_picu_nicu, "has_picu_nicu"),
            v_status,
            d_label,
            sid,
            verified_ts,
            now_ts,
            str(notes or "").strip(),
        )
        with transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO hospital_facilities (
                    hospital_id, has_icu, icu_beds_total, icu_beds_available,
                    has_ventilator, ventilators_total, has_dialysis, has_blood_bank,
                    has_20wbct_lab, has_ambulance, has_oxygen_supply, has_picu_nicu,
                    verification_status, data_label, source_id, last_verified_at,
                    last_updated_at, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(hospital_id) DO UPDATE SET
                    has_icu = excluded.has_icu,
                    icu_beds_total = excluded.icu_beds_total,
                    icu_beds_available = excluded.icu_beds_available,
                    has_ventilator = excluded.has_ventilator,
                    ventilators_total = excluded.ventilators_total,
                    has_dialysis = excluded.has_dialysis,
                    has_blood_bank = excluded.has_blood_bank,
                    has_20wbct_lab = excluded.has_20wbct_lab,
                    has_ambulance = excluded.has_ambulance,
                    has_oxygen_supply = excluded.has_oxygen_supply,
                    has_picu_nicu = excluded.has_picu_nicu,
                    verification_status = excluded.verification_status,
                    data_label = excluded.data_label,
                    source_id = excluded.source_id,
                    last_verified_at = excluded.last_verified_at,
                    last_updated_at = excluded.last_updated_at,
                    notes = excluded.notes
                """,
                values,
            )
            saved = _row_to_dict(
                self.conn.execute(
                    "SELECT * FROM hospital_facilities WHERE hospital_id = ?", (hospital_id,)
                ).fetchone()
            )
            self._log_history(
                entity_type="facility",
                entity_id=hospital_id,
                hospital_id=hospital_id,
                action="update" if previous else "create",
                changed_by=changed_by,
                source_id=sid,
                previous=previous,
                new=saved,
                summary=f"{'Updated' if previous else 'Added'} facilities for {hospital_id}",
            )
        return _enrich_status(saved)

    def get_facility(
        self,
        hospital_id: str,
        *,
        max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
        now: Optional[datetime] = None,
    ) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM hospital_facilities WHERE hospital_id = ?", (hospital_id,)
        ).fetchone()
        if row is None:
            return None
        return _enrich_status(dict(row), max_age_hours=max_age_hours, now=now)

    def delete_facility(
        self, hospital_id: str, changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
    ) -> None:
        changed_by = self._resolve_mutation_actor(admin_actor, changed_by=changed_by)
        row = self.conn.execute(
            "SELECT * FROM hospital_facilities WHERE hospital_id = ?", (hospital_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Facility record not found for {hospital_id}")
        previous = dict(row)
        with transaction(self.conn):
            self.conn.execute(
                "DELETE FROM hospital_facilities WHERE hospital_id = ?", (hospital_id,)
            )
            self._log_history(
                entity_type="facility",
                entity_id=hospital_id,
                hospital_id=hospital_id,
                action="delete",
                changed_by=changed_by,
                source_id=previous.get("source_id"),
                previous=previous,
                summary=f"Deleted facility record for {hospital_id}",
            )

    # ------------------------------------------------------------------
    # ASV Stock Records CRUD
    # ------------------------------------------------------------------
    def add_asv_stock(
        self,
        hospital_id: str,
        asv_type: str = AsvType.POLYVALENT.value,
        *,
        manufacturer: str = "",
        batch_number: str = "",
        quantity_vials: Optional[int] = None,
        min_threshold_vials: Optional[int] = None,
        availability_status: Optional[str] = None,
        expiry_date: str = "",
        is_synthetic: bool = False,
        verification_status: str = VerificationStatus.UNAVAILABLE.value,
        data_label: str = "",
        source_id: Optional[str] = None,
        verified_by: str = "",
        last_verified_at: Optional[str] = None,
        notes: str = "",
        changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
        _system_authorized: bool = False,
    ) -> dict[str, Any]:
        changed_by = self._resolve_mutation_actor(
            admin_actor, _system_authorized=_system_authorized, changed_by=changed_by
        )
        self._ensure_hospital_exists(hospital_id)
        atype = validate_enum(asv_type, AsvType, "asv_type")
        qty = validate_non_negative_int(quantity_vials, "quantity_vials")
        threshold = validate_non_negative_int(min_threshold_vials, "min_threshold_vials")
        avail = (
            validate_enum(availability_status, StockAvailability, "availability_status")
            if availability_status is not None
            else _derive_availability(qty, threshold)
        )
        v_status, synthetic_flag, d_label = validate_verification_and_label(
            verification_status, data_label=data_label, is_synthetic=is_synthetic
        )
        sid = self._validate_source_exists(source_id)
        verified_ts = (
            parse_iso_timestamp(last_verified_at).isoformat()
            if last_verified_at
            else (utc_now_iso() if v_status == VerificationStatus.VERIFIED.value else None)
        )
        now_ts = utc_now_iso()

        with transaction(self.conn):
            try:
                cur = self.conn.execute(
                    """
                    INSERT INTO asv_stock_records (
                        hospital_id, asv_type, manufacturer, batch_number,
                        quantity_vials, min_threshold_vials, availability_status,
                        expiry_date, is_synthetic, verification_status, data_label,
                        source_id, verified_by, last_verified_at, last_updated_at, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        hospital_id, atype, str(manufacturer or "").strip(),
                        str(batch_number or "").strip(), qty, threshold, avail,
                        str(expiry_date or "").strip(), synthetic_flag, v_status,
                        d_label, sid, str(verified_by or "").strip(),
                        verified_ts, now_ts, str(notes or "").strip(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                _handle_integrity_error(exc, "add_asv_stock")
            stock_id = cur.lastrowid
            created = _row_to_dict(
                self.conn.execute(
                    "SELECT * FROM asv_stock_records WHERE stock_id = ?", (stock_id,)
                ).fetchone()
            )
            self._log_history(
                entity_type="asv_stock",
                entity_id=stock_id,
                hospital_id=hospital_id,
                action="create",
                changed_by=changed_by,
                source_id=sid,
                new=created,
                summary=f"Added {atype} ASV stock record ({v_status}) for {hospital_id}",
            )
        return _enrich_status(created)

    def get_asv_stock(
        self,
        stock_id: int,
        *,
        max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM asv_stock_records WHERE stock_id = ?", (stock_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"ASV stock record not found: {stock_id}")
        return _enrich_status(dict(row), max_age_hours=max_age_hours, now=now)

    def list_asv_stock(
        self,
        *,
        hospital_id: Optional[str] = None,
        asv_type: Optional[str] = None,
        effective_status: Optional[str] = None,
        include_synthetic: bool = True,
        include_outdated: bool = True,
        max_age_hours: int = DEFAULT_STALE_AFTER_HOURS,
        now: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if hospital_id:
            clauses.append("hospital_id = ?")
            params.append(hospital_id)
        if asv_type:
            clauses.append("asv_type = ?")
            params.append(validate_enum(asv_type, AsvType, "asv_type"))
        if not include_synthetic:
            clauses.append("is_synthetic = 0")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM asv_stock_records {where_sql} ORDER BY last_updated_at DESC, stock_id DESC",
            params,
        ).fetchall()
        results = [_enrich_status(dict(r), max_age_hours=max_age_hours, now=now) for r in rows]

        if not include_outdated:
            results = [r for r in results if r["effective_status"] != VerificationStatus.OUTDATED.value]
        if effective_status:
            wanted = validate_enum(effective_status, VerificationStatus, "effective_status")
            results = [r for r in results if r["effective_status"] == wanted]
        return results

    def update_asv_stock(
        self, stock_id: int, changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None, **fields: Any
    ) -> dict[str, Any]:
        changed_by = self._resolve_mutation_actor(admin_actor, changed_by=changed_by)
        row = self.conn.execute(
            "SELECT * FROM asv_stock_records WHERE stock_id = ?", (stock_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"ASV stock record not found: {stock_id}")
        previous = dict(row)
        allowed = {
            "asv_type", "manufacturer", "batch_number", "quantity_vials",
            "min_threshold_vials", "availability_status", "expiry_date",
            "is_synthetic", "verification_status", "data_label", "source_id",
            "verified_by", "last_verified_at", "notes",
        }
        for key in fields:
            if key not in allowed:
                raise ValidationError(f"Unsupported asv_stock field: {key!r}")

        updates: dict[str, Any] = {}
        if "asv_type" in fields:
            updates["asv_type"] = validate_enum(fields["asv_type"], AsvType, "asv_type")
        for text_field in ("manufacturer", "batch_number", "expiry_date", "verified_by", "notes"):
            if text_field in fields:
                updates[text_field] = str(fields[text_field] or "").strip()

        qty = (
            validate_non_negative_int(fields["quantity_vials"], "quantity_vials")
            if "quantity_vials" in fields
            else previous["quantity_vials"]
        )
        threshold = (
            validate_non_negative_int(fields["min_threshold_vials"], "min_threshold_vials")
            if "min_threshold_vials" in fields
            else previous["min_threshold_vials"]
        )
        if "quantity_vials" in fields:
            updates["quantity_vials"] = qty
        if "min_threshold_vials" in fields:
            updates["min_threshold_vials"] = threshold
        if "availability_status" in fields:
            updates["availability_status"] = validate_enum(
                fields["availability_status"], StockAvailability, "availability_status"
            )
        elif "quantity_vials" in fields or "min_threshold_vials" in fields:
            updates["availability_status"] = _derive_availability(qty, threshold)

        if "source_id" in fields:
            updates["source_id"] = self._validate_source_exists(fields["source_id"])

        if any(k in fields for k in ("is_synthetic", "verification_status", "data_label")):
            v_status, synthetic_flag, d_label = validate_verification_and_label(
                fields.get("verification_status", previous["verification_status"]),
                data_label=fields.get("data_label", previous["data_label"]),
                is_synthetic=bool(fields.get("is_synthetic", previous["is_synthetic"])),
            )
            updates["verification_status"] = v_status
            updates["is_synthetic"] = synthetic_flag
            updates["data_label"] = d_label

        if "last_verified_at" in fields:
            raw_ts = fields["last_verified_at"]
            updates["last_verified_at"] = (
                parse_iso_timestamp(raw_ts).isoformat() if raw_ts else None
            )

        if not updates:
            return _enrich_status(previous)
        updates["last_updated_at"] = utc_now_iso()
        set_sql = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [stock_id]
        with transaction(self.conn):
            try:
                self.conn.execute(
                    f"UPDATE asv_stock_records SET {set_sql} WHERE stock_id = ?", params
                )
            except sqlite3.IntegrityError as exc:
                _handle_integrity_error(exc, "update_asv_stock")
            updated = _row_to_dict(
                self.conn.execute(
                    "SELECT * FROM asv_stock_records WHERE stock_id = ?", (stock_id,)
                ).fetchone()
            )
            self._log_history(
                entity_type="asv_stock",
                entity_id=stock_id,
                hospital_id=previous["hospital_id"],
                action="update",
                changed_by=changed_by,
                source_id=updated.get("source_id"),
                previous=previous,
                new=updated,
                summary=f"Updated ASV stock record {stock_id}",
            )
        return _enrich_status(updated)

    def verify_asv_stock(
        self,
        stock_id: int,
        *,
        verified_by: str = "",
        quantity_vials: Optional[int] = None,
        source_id: Optional[str] = None,
        verified_at: Optional[str] = None,
        notes: Optional[str] = None,
        admin_actor: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        verifier = self._resolve_mutation_actor(admin_actor, changed_by=verified_by)
        row = self.conn.execute(
            "SELECT * FROM asv_stock_records WHERE stock_id = ?", (stock_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"ASV stock record not found: {stock_id}")
        previous = dict(row)
        if previous["is_synthetic"]:
            raise ValidationError("Synthetic / DEMONSTRATION DATA ASV stock cannot be marked verified.")

        ts = parse_iso_timestamp(verified_at).isoformat() if verified_at else utc_now_iso()
        qty = (
            validate_non_negative_int(quantity_vials, "quantity_vials")
            if quantity_vials is not None
            else previous["quantity_vials"]
        )
        avail = _derive_availability(qty, previous["min_threshold_vials"])
        sid = (
            self._validate_source_exists(source_id)
            if source_id is not None
            else previous["source_id"]
        )
        new_notes = previous["notes"] if notes is None else str(notes).strip()

        with transaction(self.conn):
            self.conn.execute(
                """
                UPDATE asv_stock_records
                SET quantity_vials = ?, availability_status = ?,
                    verification_status = ?, data_label = '',
                    source_id = ?, verified_by = ?, last_verified_at = ?,
                    last_updated_at = ?, notes = ?
                WHERE stock_id = ?
                """,
                (
                    qty, avail, VerificationStatus.VERIFIED.value,
                    sid, verifier, ts, ts, new_notes, stock_id,
                ),
            )
            updated = _row_to_dict(
                self.conn.execute(
                    "SELECT * FROM asv_stock_records WHERE stock_id = ?", (stock_id,)
                ).fetchone()
            )
            self._log_history(
                entity_type="asv_stock",
                entity_id=stock_id,
                hospital_id=previous["hospital_id"],
                action="verify",
                changed_by=verifier,
                source_id=sid,
                previous=previous,
                new=updated,
                summary=f"Verified ASV stock record {stock_id} by {verifier}",
            )
        return _enrich_status(updated)

    def delete_asv_stock(
        self, stock_id: int, changed_by: str = "system",
        admin_actor: Optional[dict[str, Any]] = None,
    ) -> None:
        changed_by = self._resolve_mutation_actor(admin_actor, changed_by=changed_by)
        row = self.conn.execute(
            "SELECT * FROM asv_stock_records WHERE stock_id = ?", (stock_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"ASV stock record not found: {stock_id}")
        previous = dict(row)
        with transaction(self.conn):
            self.conn.execute("DELETE FROM asv_stock_records WHERE stock_id = ?", (stock_id,))
            self._log_history(
                entity_type="asv_stock",
                entity_id=stock_id,
                hospital_id=previous["hospital_id"],
                action="delete",
                changed_by=changed_by,
                source_id=previous.get("source_id"),
                previous=previous,
                summary=f"Deleted ASV stock record {stock_id}",
            )

    # ------------------------------------------------------------------
    # Audit / Update History (read-only)
    # ------------------------------------------------------------------
    def list_update_history(
        self,
        *,
        entity_type: Optional[str] = None,
        entity_id: Optional[Any] = None,
        hospital_id: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if entity_type:
            clauses.append("entity_type = ?")
            params.append(str(entity_type).strip())
        if entity_id is not None:
            clauses.append("entity_id = ?")
            params.append(str(entity_id))
        if hospital_id is not None:
            clauses.append("hospital_id = ?")
            params.append(str(hospital_id))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"SELECT * FROM update_history {where_sql} ORDER BY history_id DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]
