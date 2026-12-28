"""SQLite connection management, initialization, and versioned migrations."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

from .models import DEMONSTRATION_DATA_LABEL, utc_now_iso

APP_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = APP_DIR / "data" / "hospital_referral.db"


def _migration_001_initial_schema(conn: sqlite3.Connection) -> None:
    """Create initial Hospital Referral System tables, constraints, and indexes."""
    demo = DEMONSTRATION_DATA_LABEL
    conn.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS data_sources (
            source_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            name_norm TEXT NOT NULL UNIQUE,
            source_type TEXT NOT NULL CHECK (
                source_type IN (
                    'government', 'hospital_direct', 'ngo',
                    'community_verified', 'synthetic_demo', 'other'
                )
            ),
            url TEXT NOT NULL DEFAULT '',
            contact_info TEXT NOT NULL DEFAULT '',
            reliability_level TEXT NOT NULL DEFAULT 'unverified' CHECK (
                reliability_level IN (
                    'official', 'verified', 'community', 'synthetic', 'unverified'
                )
            ),
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS hospitals (
            hospital_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            name_norm TEXT NOT NULL,
            facility_type TEXT NOT NULL DEFAULT 'other' CHECK (
                facility_type IN (
                    'government_medical_college', 'district_hospital',
                    'community_health_centre', 'primary_health_centre',
                    'sub_district_hospital', 'private_hospital',
                    'trust_hospital', 'military_hospital', 'other'
                )
            ),
            ownership TEXT NOT NULL DEFAULT 'unknown' CHECK (
                ownership IN ('government', 'private', 'trust', 'public_private', 'unknown')
            ),
            address_line TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            district TEXT NOT NULL DEFAULT '',
            district_norm TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL,
            state_norm TEXT NOT NULL,
            state_code TEXT NOT NULL,
            pincode TEXT NOT NULL DEFAULT '' CHECK (
                pincode = '' OR (length(pincode) = 6 AND pincode NOT GLOB '*[^0-9]*')
            ),
            latitude REAL CHECK (latitude IS NULL OR (latitude >= 6.0 AND latitude <= 37.6)),
            longitude REAL CHECK (longitude IS NULL OR (longitude >= 68.0 AND longitude <= 97.5)),
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            verification_status TEXT NOT NULL DEFAULT 'unavailable' CHECK (
                verification_status IN ('verified', 'simulated', 'unavailable', 'outdated')
            ),
            data_label TEXT NOT NULL DEFAULT '' CHECK (
                verification_status != 'simulated' OR data_label = '{demo}'
            ),
            source_id TEXT REFERENCES data_sources(source_id) ON DELETE SET NULL,
            external_id TEXT NOT NULL DEFAULT '',
            last_verified_at TEXT,
            last_updated_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            UNIQUE (name_norm, state_norm, district_norm, pincode)
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_hospitals_source_ext
            ON hospitals(source_id, external_id)
            WHERE source_id IS NOT NULL AND external_id != '';
        CREATE INDEX IF NOT EXISTS idx_hospitals_location
            ON hospitals(state_norm, district_norm);
        CREATE INDEX IF NOT EXISTS idx_hospitals_status
            ON hospitals(is_active, verification_status);
        CREATE INDEX IF NOT EXISTS idx_hospitals_coords
            ON hospitals(latitude, longitude);

        CREATE TABLE IF NOT EXISTS hospital_contacts (
            contact_id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
            contact_type TEXT NOT NULL CHECK (
                contact_type IN (
                    'emergency', 'casualty', 'icu', 'ambulance', 'reception',
                    'pharmacy', 'poison_control', 'email', 'website', 'other'
                )
            ),
            value TEXT NOT NULL,
            value_norm TEXT NOT NULL,
            label TEXT NOT NULL DEFAULT '',
            is_primary INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
            verification_status TEXT NOT NULL DEFAULT 'unavailable' CHECK (
                verification_status IN ('verified', 'simulated', 'unavailable', 'outdated')
            ),
            data_label TEXT NOT NULL DEFAULT '' CHECK (
                verification_status != 'simulated' OR data_label = '{demo}'
            ),
            source_id TEXT REFERENCES data_sources(source_id) ON DELETE SET NULL,
            last_verified_at TEXT,
            last_updated_at TEXT NOT NULL,
            UNIQUE (hospital_id, contact_type, value_norm)
        );
        CREATE INDEX IF NOT EXISTS idx_contacts_hospital
            ON hospital_contacts(hospital_id, contact_type);

        CREATE TABLE IF NOT EXISTS hospital_emergency_services (
            service_id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
            service_code TEXT NOT NULL,
            service_name TEXT NOT NULL,
            is_available INTEGER CHECK (is_available IS NULL OR is_available IN (0, 1)),
            is_24x7 INTEGER CHECK (is_24x7 IS NULL OR is_24x7 IN (0, 1)),
            verification_status TEXT NOT NULL DEFAULT 'unavailable' CHECK (
                verification_status IN ('verified', 'simulated', 'unavailable', 'outdated')
            ),
            data_label TEXT NOT NULL DEFAULT '' CHECK (
                verification_status != 'simulated' OR data_label = '{demo}'
            ),
            source_id TEXT REFERENCES data_sources(source_id) ON DELETE SET NULL,
            last_verified_at TEXT,
            last_updated_at TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            UNIQUE (hospital_id, service_code)
        );
        CREATE INDEX IF NOT EXISTS idx_services_hospital
            ON hospital_emergency_services(hospital_id, service_code);

        CREATE TABLE IF NOT EXISTS hospital_facilities (
            hospital_id TEXT PRIMARY KEY REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
            has_icu INTEGER CHECK (has_icu IS NULL OR has_icu IN (0, 1)),
            icu_beds_total INTEGER CHECK (icu_beds_total IS NULL OR icu_beds_total >= 0),
            icu_beds_available INTEGER CHECK (icu_beds_available IS NULL OR icu_beds_available >= 0),
            has_ventilator INTEGER CHECK (has_ventilator IS NULL OR has_ventilator IN (0, 1)),
            ventilators_total INTEGER CHECK (ventilators_total IS NULL OR ventilators_total >= 0),
            has_dialysis INTEGER CHECK (has_dialysis IS NULL OR has_dialysis IN (0, 1)),
            has_blood_bank INTEGER CHECK (has_blood_bank IS NULL OR has_blood_bank IN (0, 1)),
            has_20wbct_lab INTEGER CHECK (has_20wbct_lab IS NULL OR has_20wbct_lab IN (0, 1)),
            has_ambulance INTEGER CHECK (has_ambulance IS NULL OR has_ambulance IN (0, 1)),
            has_oxygen_supply INTEGER CHECK (has_oxygen_supply IS NULL OR has_oxygen_supply IN (0, 1)),
            has_picu_nicu INTEGER CHECK (has_picu_nicu IS NULL OR has_picu_nicu IN (0, 1)),
            verification_status TEXT NOT NULL DEFAULT 'unavailable' CHECK (
                verification_status IN ('verified', 'simulated', 'unavailable', 'outdated')
            ),
            data_label TEXT NOT NULL DEFAULT '' CHECK (
                verification_status != 'simulated' OR data_label = '{demo}'
            ),
            source_id TEXT REFERENCES data_sources(source_id) ON DELETE SET NULL,
            last_verified_at TEXT,
            last_updated_at TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            CHECK (
                icu_beds_available IS NULL
                OR icu_beds_total IS NULL
                OR icu_beds_available <= icu_beds_total
            )
        );

        CREATE TABLE IF NOT EXISTS asv_stock_records (
            stock_id INTEGER PRIMARY KEY AUTOINCREMENT,
            hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
            asv_type TEXT NOT NULL CHECK (asv_type IN ('polyvalent', 'monovalent', 'unspecified')),
            manufacturer TEXT NOT NULL DEFAULT '',
            batch_number TEXT NOT NULL DEFAULT '',
            quantity_vials INTEGER CHECK (quantity_vials IS NULL OR quantity_vials >= 0),
            min_threshold_vials INTEGER CHECK (min_threshold_vials IS NULL OR min_threshold_vials >= 0),
            availability_status TEXT NOT NULL DEFAULT 'unknown' CHECK (
                availability_status IN ('in_stock', 'low_stock', 'out_of_stock', 'unknown')
            ),
            expiry_date TEXT NOT NULL DEFAULT '',
            is_synthetic INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1)),
            verification_status TEXT NOT NULL DEFAULT 'unavailable' CHECK (
                verification_status IN ('verified', 'simulated', 'unavailable', 'outdated')
            ),
            data_label TEXT NOT NULL DEFAULT '',
            source_id TEXT REFERENCES data_sources(source_id) ON DELETE SET NULL,
            verified_by TEXT NOT NULL DEFAULT '',
            last_verified_at TEXT,
            last_updated_at TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            CHECK (is_synthetic = 0 OR data_label = '{demo}'),
            CHECK (is_synthetic = 0 OR verification_status != 'verified'),
            CHECK (
                verification_status != 'simulated'
                OR (is_synthetic = 1 AND data_label = '{demo}')
            ),
            UNIQUE (hospital_id, asv_type, manufacturer, batch_number)
        );
        CREATE INDEX IF NOT EXISTS idx_asv_hospital_status
            ON asv_stock_records(hospital_id, availability_status, verification_status);

        CREATE TABLE IF NOT EXISTS update_history (
            history_id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL CHECK (
                entity_type IN (
                    'data_source', 'hospital', 'contact',
                    'emergency_service', 'facility', 'asv_stock'
                )
            ),
            entity_id TEXT NOT NULL,
            hospital_id TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL CHECK (action IN ('create', 'update', 'verify', 'delete')),
            changed_by TEXT NOT NULL DEFAULT 'system',
            source_id TEXT REFERENCES data_sources(source_id) ON DELETE SET NULL,
            previous_json TEXT,
            new_json TEXT,
            summary TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_history_hospital
            ON update_history(hospital_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_history_entity
            ON update_history(entity_type, entity_id);
        """
    )


def _migration_002_route_cache(conn: sqlite3.Connection) -> None:
    """Create persistent expiring cache table for OSRM driving routes."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS route_cache (
            cache_key TEXT PRIMARY KEY,
            hospital_id TEXT NOT NULL DEFAULT '',
            origin_lat REAL NOT NULL,
            origin_lon REAL NOT NULL,
            dest_lat REAL NOT NULL,
            dest_lon REAL NOT NULL,
            profile TEXT NOT NULL DEFAULT 'driving',
            include_geometry INTEGER NOT NULL DEFAULT 0 CHECK (include_geometry IN (0, 1)),
            status TEXT NOT NULL CHECK (status IN ('ok', 'unreachable')),
            distance_meters REAL CHECK (distance_meters IS NULL OR distance_meters >= 0),
            duration_seconds REAL CHECK (duration_seconds IS NULL OR duration_seconds >= 0),
            geometry_json TEXT,
            provider TEXT NOT NULL DEFAULT 'OSRM',
            fetched_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_route_cache_expires
            ON route_cache(expires_at);
        CREATE INDEX IF NOT EXISTS idx_route_cache_hospital
            ON route_cache(hospital_id);
        """
    )


def _migration_004_hospital_identity_architecture(conn: sqlite3.Connection) -> None:
    """Add conservative canonical identity, alias, name, and duplicate-candidate tables."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS hospital_identity_records (
            canonical_hospital_id TEXT PRIMARY KEY,
            primary_hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE RESTRICT,
            identity_status TEXT NOT NULL DEFAULT 'PENDING' CHECK (
                identity_status IN ('PENDING', 'APPROVED', 'REJECTED')
            ),
            coordinate_status TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK (
                coordinate_status IN ('VALID', 'NO_POINT_APPROVED', 'UNKNOWN')
            ),
            identity_evidence TEXT NOT NULL DEFAULT '',
            decided_by TEXT NOT NULL DEFAULT '',
            decided_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT ''
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_hospital_identity_primary
            ON hospital_identity_records(primary_hospital_id);

        CREATE TABLE IF NOT EXISTS hospital_aliases (
            alias_id INTEGER PRIMARY KEY AUTOINCREMENT,
            canonical_hospital_id TEXT NOT NULL
                REFERENCES hospital_identity_records(canonical_hospital_id) ON DELETE CASCADE,
            source_id TEXT NOT NULL REFERENCES data_sources(source_id) ON DELETE RESTRICT,
            external_id TEXT NOT NULL,
            alias_status TEXT NOT NULL DEFAULT 'PENDING' CHECK (
                alias_status IN ('PENDING', 'APPROVED', 'REJECTED', 'HISTORICAL')
            ),
            is_primary INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
            evidence TEXT NOT NULL DEFAULT '',
            decided_by TEXT NOT NULL DEFAULT '',
            decided_at TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            UNIQUE (source_id, external_id)
        );

        CREATE INDEX IF NOT EXISTS idx_hospital_alias_canonical
            ON hospital_aliases(canonical_hospital_id, alias_status);
        CREATE INDEX IF NOT EXISTS idx_hospital_alias_source_external
            ON hospital_aliases(source_id, external_id);

        CREATE TABLE IF NOT EXISTS hospital_alternate_names (
            alternate_name_id INTEGER PRIMARY KEY AUTOINCREMENT,
            canonical_hospital_id TEXT NOT NULL
                REFERENCES hospital_identity_records(canonical_hospital_id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            name_norm TEXT NOT NULL,
            name_type TEXT NOT NULL DEFAULT 'ALTERNATE' CHECK (
                name_type IN ('PRIMARY', 'ALTERNATE', 'LATIN', 'LEGACY')
            ),
            status TEXT NOT NULL DEFAULT 'PENDING' CHECK (
                status IN ('PENDING', 'APPROVED', 'REJECTED')
            ),
            evidence TEXT NOT NULL DEFAULT '',
            decided_by TEXT NOT NULL DEFAULT '',
            decided_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (canonical_hospital_id, name_norm, name_type)
        );

        CREATE TABLE IF NOT EXISTS hospital_duplicate_candidates (
            candidate_id INTEGER PRIMARY KEY AUTOINCREMENT,
            left_hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
            right_hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
            candidate_status TEXT NOT NULL DEFAULT 'PENDING' CHECK (
                candidate_status IN ('PENDING', 'APPROVED', 'REJECTED')
            ),
            candidate_reason TEXT NOT NULL DEFAULT '',
            evidence TEXT NOT NULL DEFAULT '',
            decided_by TEXT NOT NULL DEFAULT '',
            decided_at TEXT,
            created_at TEXT NOT NULL,
            CHECK (left_hospital_id != right_hospital_id),
            UNIQUE (left_hospital_id, right_hospital_id)
        );

        CREATE INDEX IF NOT EXISTS idx_hospital_duplicate_status
            ON hospital_duplicate_candidates(candidate_status);
        """
    )


def _migration_003_active_coords_index(conn: sqlite3.Connection) -> None:
    """Add composite index supporting active bounding-box hospital queries."""
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_hospitals_active_coords
            ON hospitals(is_active, latitude, longitude)
        """
    )


MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
    (1, "initial_hospital_referral_schema", _migration_001_initial_schema),
    (2, "add_route_cache", _migration_002_route_cache),
    (3, "add_active_coords_index", _migration_003_active_coords_index),
    (4, "add_hospital_identity_architecture", _migration_004_hospital_identity_architecture),
]


def connect_db(db_path: Optional[Path | str] = None) -> sqlite3.Connection:
    """Open a configured SQLite connection with foreign keys and Row factory."""
    path_str = str(DEFAULT_DB_PATH if db_path is None else db_path)
    if path_str != ":memory:":
        Path(path_str).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path_str, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    if path_str != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run SQLite operations atomically, rolling back on error."""
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def get_schema_version(conn: sqlite3.Connection) -> int:
    """Return the highest applied migration version, or 0 if uninitialized."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    if row is None:
        return 0
    ver = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations").fetchone()
    return int(ver["v"]) if ver is not None else 0


def run_migrations(
    conn: sqlite3.Connection,
    migrations: Optional[list[tuple[int, str, Callable[[sqlite3.Connection], None]]]] = None,
) -> list[int]:
    """Apply pending schema migrations idempotently and return newly applied versions."""
    migration_list = MIGRATIONS if migrations is None else migrations
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    applied_rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
    applied_versions = {int(r["version"]) for r in applied_rows}

    newly_applied: list[int] = []
    for version, name, migrate_fn in sorted(migration_list, key=lambda item: item[0]):
        if version in applied_versions:
            continue
        with transaction(conn):
            migrate_fn(conn)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, utc_now_iso()),
            )
        newly_applied.append(version)
    return newly_applied


def init_db(db_path: Optional[Path | str] = None) -> sqlite3.Connection:
    """Connect to the SQLite database and apply all pending migrations."""
    conn = connect_db(db_path)
    run_migrations(conn)
    return conn
