# SerpentID Safe Hospital Data Import Specification

## Executive summary

This specification defines a future, human-approved workflow for importing hospital identity and capability data into the existing SerpentID SQLite data model. It is a design document only: no import, migration, database write, source-workbook edit, recommendation-scoring change, or approval is performed here.

The **primary hospital identity source should be `India_Hospital_Synthetic_Resource_Dataset.xlsx`, `Hospital Master` sheet**. It is the repository's complete hospital-master workbook and is already supported by `hospital_referral/importer.py`. `health_facilities_converted.xlsx` is more complete as a geometry source for 139,664 rows and supplies polygon geometry, but it is a health-facility conversion and is not the same reviewed hospital-master import source. The snake workbook is not a hospital source and must not enter hospital identity or facility tables.

Fresh `evaluate_facility_stream()` verification for the Hospital Master is:

- Total rows: **52,584**
- Eligible: **35,708**
- Excluded: **5,910**
- Quarantined: **10,966**
- Accounting: **52,584**

These values reproduce the Task 3.6 audit and are authoritative for this specification. They are not import approval.

## Source assessment

### Primary source: Hospital Master

The importer reads `facility_id`, `facility_name`, `facility_name_latin`, `country`, `state_or_UT`, `district_or_area`, `subdistrict_or_block`, `latitude`, `longitude`, `osm_amenity_tag`, and `osm_healthcare_tag` through `iter_hospital_master_rows()`.

Strengths:

- Explicit OSM-style facility identifiers.
- State, district, subdistrict, coordinate, amenity, and healthcare fields.
- Existing exact normalization and eligibility logic.
- Existing audit, collision, synthetic, and accounting reporting.

Limitations:

- The workbook is described in its own documentation as synthetic-resource demonstration data.
- Availability and capability sheets are demonstration scenarios, not verified stock.
- 10,963 rows are quarantined and 5,899 or 5,910 rows are excluded depending on the exact audit baseline; the fresh baseline is 5,910.
- 939 eligible name/location collision groups cover 2,228 rows.
- The source contains no raw or normalized Jammu/Kashmir/Ladakh state aliases in the inspected state column.

### Geometry source: Health Facilities

`health_facilities_converted.xlsx` is the only specified source workbook inspected here that contains explicit geometry metadata and polygon coordinate strings. It includes `Point`, `Polygon`, `MultiPolygon`, and `LineString` values; `geometry_coordinates` can be preserved for audit, but the existing database `hospitals` table stores only latitude and longitude.

IG Hospital, Kavaratti is `way/638704816`, `Polygon`, with no latitude/longitude fields. Source geometry is sufficient to calculate a centroid, but no centroid is currently approved. A diagnostic planar centroid must not be inserted as an invented or authoritative facility point.

### Synthetic and ASV source

The Synthetic Capabilities and Synthetic Resources sheets in `India_Hospital_Synthetic_Resource_Dataset.xlsx` must never be imported as real hospital capability or ASV stock. They are audited only and must remain labelled `DEMONSTRATION DATA` / `simulated` if represented for testing or demos.

The Indian Snake workbook has species and reference data only. It must never determine hospital clinical suitability and must not be joined to hospital records as evidence of ASV formulation, capability, or emergency readiness.

## Import eligibility rules

### Eligible

A Hospital Master record is eligible only when `normalize_facility_row()` and `classify_facility()` produce `eligible`.

Fresh output is **35,708 eligible records**. Eligibility requires, in the current implementation:

- Recognized or normalizable OSM external ID.
- A hospital tag present and conflicting excluded tags absent.
- A usable primary or Latin name.
- No active quarantine reason, including unreliable name, missing coordinates, missing state/district, duplicate external ID, ambiguous mixed tags, or excluded facility-name patterns.
- Valid recognized Indian state normalization.
- Valid coordinate rules for coordinates that are present.

Because an eligible audit row is a source eligibility decision, it may still have `verification_status='unavailable'`. Eligibility does not mean operational verification.

### Excluded

Excluded rows remain absent from import. The existing exporter has 5,910 excluded rows under the fresh audit. Exclusion reasons include unsuitable OSM tags, clinic/doctor names, eye-only, dental, diagnostic, pharmacy, veterinary, rehabilitation/hospice, AYUSH, and other conservative exclusion rules.

Excluded rows should be retained in the audit issue report and optionally in a future review table. They must not be silently treated as historical deletions from an existing database.

### Quarantined

Quarantined rows remain absent from import until human review. The fresh audit has 10,966 quarantined rows. Quarantine reasons include missing coordinates, missing name/state/district data, ambiguous specialty or mixed tags, duplicate external IDs, invalid IDs, and unreliable names.

Quarantine is not exclusion and must not be inferred from missing rows in an issue CSV.

## Identity and deduplication strategy

### Existing identity fields

The database already has:

- `hospitals.hospital_id`: primary key.
- `hospitals.external_id`: normalized OSM-style identifier.
- `hospitals.source_id`: source provenance.
- `hospitals.name_norm`, `district_norm`, `state_norm`, and `pincode`.
- Unique index on `(source_id, external_id)` where external ID is non-empty.
- UNIQUE constraint on `(name_norm, state_norm, district_norm, pincode)`.

No external source mapping table or provenance ledger is currently present beyond `data_sources`, `source_id`, `external_id`, and `update_history`.

### Canonical hospital identity

Before import, use the existing `generate_hospital_id()` algorithm to derive deterministic IDs from normalized name, canonical state, normalized district, and normalized PIN. However, this deterministic ID must not merge records when source evidence is conflicting. It is an insert key candidate, not conclusive identity proof.

For each approved source row:

1. Normalize the OSM facility ID to `osm:{node|way|relation}/{id}`.
2. Query exact `(source_id, external_id)` before insert/update.
3. Resolve exact duplicate external IDs before generating or assigning a hospital ID.
4. If no external-ID match exists, apply the existing name/state/district/PIN uniqueness and collision policy.
5. Preserve original and normalized names separately.
6. Never change coordinates or PIN merely to satisfy uniqueness.

### OSM duplicates across source IDs

If the same OSM external ID appears under another source ID, it is not an automatic duplicate merge. The importer must compare source provenance and normalized identity fields. It may resolve to the same canonical facility only after an explicit approval step; no silent cross-source overwrite is allowed.

### 939 name/location collisions

The 939 groups cover 2,228 eligible source rows using importer `name_norm + state_norm + district_norm` collision logic. They require manual identity resolution:

- **Likely duplicate:** keep one candidate but do not merge unless OSM IDs, geometry, and names establish the same facility.
- **Genuinely separate:** preserve separate records.
- **Uncertain:** quarantine and leave no import decision.

Do not insert inferred Pincodes to separate the database unique key. The existing hospital UNIQUE key includes PIN, so missing PIN remains `''`; each collision must be handled through approved identity or quarantine, not fabricated location data.

## Geographic handling

### Missing coordinates

The database permits `latitude` and `longitude` to be both NULL, but repository `validate_coordinates()` rejects incomplete pairs. Import should preserve both as NULL only when the row is otherwise approved. Missing-coordinate facilities must not receive routing targets or straight-line/distance ranking as if coordinates were verified.

### Polygon-only facilities

Polygon and MultiPolygon records should not be auto-centroided. They may be retained only if a future schema gains geometry provenance or if a source-approved point is human/geospatially authorized. The routing module consumes one latitude/longitude destination and would otherwise treat an unapproved centroid as a real point.

IG Hospital, Kavaratti demonstrates the issue:

- OSM ID: `way/638704816`
- Geometry: Polygon
- Source has no point latitude/longitude
- A diagnostic planar ring centroid exists only for feasibility and must not be inserted.

## Field preservation

Preserve in existing fields where possible:

- `hospitals.name`: original display name
- `hospitals.name_norm`: importer normalized name
- `hospitals.name_latin`: repository parameter, but no current normalized separate-column storage; use `name_latin` argument or preserve it in notes/audit pending a demonstrated field need
- `hospitals.state`, `hospitals.state_norm`, `hospitals.state_code`: normalized state data
- `hospitals.district`, `hospitals.district_norm`: district data
- `hospitals.latitude`, `hospitals.longitude`: point coordinates only
- `hospitals.external_id`: normalized external OSM ID
- `hospitals.source_id`: data source
- `hospitals.verification_status`: real-source status, initially `unavailable` unless evidence exists
- `hospitals.last_updated_at` and `created_at`: repository-generated timestamps
- `hospitals.notes`: documented audit qualifiers and no clinical claim

Preserve raw source name, raw state, raw district, source row number, raw tags, and geometry string in the import audit artifacts or future provenance record. The existing `hospitals.notes` is free text and is not a substitute for a structured provenance ledger unless migration is approved.

## Database mapping

### Existing reusable tables

| Proposed import value | Existing destination |
|---|---|
| Source registration | `data_sources` |
| Hospital name/original name | `hospitals.name` |
| Normalized name | `hospitals.name_norm` |
| State/display/code/normalized | `hospitals.state`, `state_norm`, `state_code` |
| District/display/normalized | `hospitals.district`, `district_norm` |
| Subdistrict | No dedicated hospital column; do not silently place it in district |
| PIN code | `hospitals.pincode` only; missing remains `''` |
| Point coordinate | `hospitals.latitude`, `hospitals.longitude` |
| Hospital type | `hospitals.facility_type` |
| Active/imported status | `hospitals.is_active` |
| Verification | `hospitals.verification_status`, `last_verified_at`, `last_updated_at` |
| Source OSM ID | `hospitals.source_id`, `hospitals.external_id` |
| Hospital notes | `hospitals.notes` |
| Emergency services | `hospital_emergency_services` |
| ICU/facilities | `hospital_facilities` |
| Synthetic ASV/demo stock | `asv_stock_records` only in demo mode |
| Source/operation audit | `update_history` plus import run artifacts |
| Route cache | `route_cache`; not imported hospital data |

### Existing constraints

- `hospitals` primary key: `hospital_id`.
- Unique `(source_id, external_id)` for a non-empty external ID.
- Unique `(name_norm, state_norm, district_norm, pincode)`.
- `pincode` is exactly 6 digits or empty.
- Coordinates must be valid in India or both NULL.
- Facility type and verification status are enum constrained.
- Synthetic ASV records require `is_synthetic=1`, `verification_status='simulated'`, and `data_label='DEMONSTRATION DATA'`.

### Migration decision

No schema migration is demonstrated for the first import. Existing fields can hold approved identity and provenance at a basic level. Missing items such as source row number, raw geometry, raw source tags, and collision/manual-review status are audit metadata, not necessarily database fields. The existing `notes` field and `update_history` JSON are insufficient if structured, durable provenance is required, but a migration should not be proposed until that requirement is accepted.

## Synthetic data and ASV safeguards

### Import boundary

- Synthetic Capabilities and Synthetic Resources sheets are never included in the first hospital import.
- Synthetic records may be created only in explicit demo databases or demo-only workflows.
- Real hospitals must not inherit synthetic facility flags or capacity values from an identifier match.
- Synthetic ASV quantity must never be imported as real stock.

### Availability semantics

Use the existing schema states:

- `verified`: verified real availability.
- `unavailable`: unknown/no evidence.
- `outdated`: previously verified but stale.
- `simulated`: demo-only stock.
- `in_stock`, `low_stock`, `out_of_stock`, `unknown`: ASV stock category; derived by existing repository logic.

Unknown quantity means `unknown`, not zero or unlimited. A zero quantity means out of stock only for a value that is independently supplied as verified; in a synthetic sheet it remains demo stock only.

### ASV formulation

The synthetic sheet's `antivenom_vials_available_simulated` field is not a formulation. First import must map it only to an ASV record where a human-approved demo import explicitly sets `asv_type='unspecified'` and never to polyvalent or monovalent by inference.

No synthetic ASV record may use `verification_status='verified'`. The repository rejects that combination and requires `DEMONSTRATION DATA`.

### Recommender safeguards

The existing recommender ranks simulated ASV at the lowest ASV tier and excludes simulated-only stock from confirmed suitability. The import must preserve `is_synthetic`, `verification_status`, `data_label`, `source_id`, and timestamps. The recommender must continue to require real verification for confirmed suitability.

Snake-image/species predictions must not enter the import or change hospital capability. Species prediction can remain a user-facing research aid only and must not determine ASV formulation or facility suitability.

## Geographic coverage limitations

Jammu & Kashmir and Ladakh were absent from the raw state values and normalized aliases in both complete source workbooks. Therefore:

- No source coverage evidence exists for these regions in the supplied workbooks.
- There are no matching source values and no matching eligible facilities to count.
- This is not a claim that the regions have no hospitals.
- No importable record count should be claimed for them until a reviewed source is supplied.

Polygon, missing-coordinate, and missing-state records should remain separate from point-level recommendation coverage.

## Safe import workflow

### 1. Source validation

Acceptance:

- Workbooks exist, hashes are recorded, required sheets/columns are present.
- Header names and workbook row counts match the reviewed baseline.
- Synthetic sheet is explicitly separated.
- Source IDs and state aliases are validated.

### 2. Dry-run

Acceptance:

- `evaluate_facility_stream()` runs entirely in memory.
- Total accounting equals 52,584.
- Fresh counts are 35,708 eligible, 5,910 excluded, 10,966 quarantined.
- Collision count is 939 groups / 2,228 rows.
- Issue CSV and eligible inventory reconcile independently.
- No SQLite file is opened for mutation.

### 3. Human approval

Acceptance:

- Collision resolutions are approved one by one.
- Each ambiguous, missing-coordinate, polygon, or conflicting record has an explicit status.
- Every record slated for import has source/verification evidence.
- Synthetic sheet remains out of the real-import manifest.

### 4. Duplicate resolution

Acceptance:

- Exact `(source_id, external_id)` matches are mapped.
- Existing database external IDs are compared.
- No collision is merged solely because names and district coincide.
- 939 groups are either resolved, quarantined, or rejected, with audit reasons.

### 5. Transactional import

Acceptance:

- Use an explicit SQLite transaction and foreign-key enforcement.
- Register `data_sources` before hospitals.
- Insert hospitals first, then facilities/contacts/services only with evidence.
- Existing hospital external-ID matches may be updated only through approved field-level rules.
- Synthetic ASV data is not in this transaction.
- Every mutation is logged through `update_history` or equivalent approved audit artifacts.

### 6. Post-import validation

Acceptance:

- Imported row count equals the approved manifest.
- No excluded/quarantined record appears in the hospital table without an explicit approved exception.
- Repeat-run does not increase hospital or facility row counts.
- No synthetic ASV record influences real recommendation status.
- Pincodes remain empty or valid six-digit values.
- Point coordinates are valid in India or NULL.
- Source/row/ID uniqueness checks pass.

### 7. Audit logging

Acceptance:

- Import run ID, timestamps, actor, source hashes, manifest hash, dry-run summary, and rollback token are retained.
- `update_history` contains previous/new JSON for mutations.
- Exclusion/quarantine/collision decisions remain reproducible.

### 8. Rollback procedure

Before import:

- Record database backup or file-level snapshot.
- Save `schema_migrations` and source counts.
- Record import manifest and generated hospital IDs.

During import:

- Transaction rollback on any constraint or validation error.

After import:

- Restore the pre-import database snapshot or use an approved compensating delete/update manifest.
- Re-run post-import counts and verify no synthetic or unapproved rows remain.

### 9. Idempotency verification

Acceptance:

- A second run creates no duplicate hospitals because `(source_id, external_id)` and the existing name/state/district/PIN key are checked before insert.
- Facilities and services use their existing conflict/upsert behavior without duplicating rows.
- ASV and contacts use their existing uniqueness constraints.
- The same source row cannot create a second hospital or overwrite verified real data.

## Validation and rollback plan

### Pre-import

- Source workbook hashes.
- Required sheet/header validation.
- Fresh dry-run summary and issue/eligible inventories.
- Collision and ambiguity manifests.
- Backup and migration-state capture.

### During import

- Transactional source batch.
- Source, external ID, name, state, district, coordinate, and enum validation.
- Integrity-error and duplicate rejection.
- Admin-actor authorization where repository mutation APIs require it.

### Post-import

- Row/accounting reconciliation.
- Zero unapproved excluded/quarantined imports.
- Zero synthetic ASV in real recommendations.
- Idempotency rerun.
- Recommender regression tests.

Rollback triggers:

- Any source count mismatch.
- Any unapproved collision merge.
- Any source row missing required provenance.
- Any unexpected constraint violation.
- Any duplicate hospital row or external-ID conflict.
- Any synthetic stock flagged as real or verified.

## Task 4.2 refinement — Candidate identity, OSM canonicalization, coordinate manifest, and provenance

### 1. Candidate identity versus independently verified hospitals

Hospital Master rows must be treated as **candidate identities** at import planning time, not as independently verified operational hospitals. `candidate_identity_status` is therefore an import-manifest classification, not a current database column:

- `approved_candidate_valid_point`: the identity was human-approved and has a verified source point coordinate.
- `approved_candidate_no_point`: the identity was human-approved but has no approved routing point.
- `quarantined_candidate`: identity, coordinate, collision, or operational evidence remains unresolved.
- `excluded_candidate`: a row is excluded by current dry-run rules and is not in the import manifest.

Candidate status is separate from `hospitals.verification_status`. Creating a hospital row as a candidate must default the database verification status to `unavailable` unless separate evidence already exists. A candidate row must never be relabeled `verified` merely because it was eligible by the dry-run importer or has an OSM ID.

The existing `hospitals.is_active`, `verification_status`, and `data_label` fields can represent real-row availability only after an approved source record is inserted. They cannot represent every collision-resolution state. The collision/approval state belongs in the import manifest and durable provenance ledger until a demonstrated schema migration introduces it.

### 2. Genuinely separate hospitals under name/location uniqueness

The current `UNIQUE (name_norm, state_norm, district_norm, pincode)` is too narrow to prove identity: names and locations can legitimately repeat, and missing or unknown pincodes are represented as `''`. It must not be weakened by removing uniqueness entirely, because that could permit repeated imports and accidental duplicates.

Recommended schema-level solution, to be implemented only after owner approval:

1. Replace the current broad `UNIQUE` constraint with a partial or explicit canonical-identity uniqueness rule in a future migration.
2. Add a canonical identity table, for example a future `hospital_identity` or `hospital_aliases` table, with one canonical hospital row, immutable canonical ID, identity status, and approval metadata.
3. Retain `hospitals` as the operational record. Once canonical identity is resolved, a genuinely separate facility must have a distinct canonical ID or a distinct approved identity key, while repeated source aliases map to that canonical ID through provenance instead of creating a second hospital.
4. Keep a source/external-ID unique index, and add one approved canonical external alias index for active aliases.
5. Do not use `pincode=''` or a fabricated coordinate to make two genuinely separate hospitals unique.

Concrete migration option: add a `canonical_hospital_id` column with a foreign key to `hospitals(hospital_id)`, plus a migration that first resolves or quarantines all collision candidates and leaves the old unique constraint unchanged until data has been reconciled. Only after backfill and validation should a subsequent migration drop the broad name/state/district/PIN UNIQUE constraint and replace it with an approved canonical-key constraint. Dropping it before an approved canonical mapping exists is not recommended.

### 3. Canonical OSM identity and node/way/relation changes

The existing `hospitals.external_id` can store one normalized primary OSM ID, but it is not sufficient for node/way/relation aliases or historical OSM changes. No OSM alias or merger should overwrite the primary record automatically.

Recommended design:

- Keep the approved hospital in `hospitals.hospital_id` as the canonical internal identity.
- Preserve the approved primary OSM ID in `hospitals.external_id` and `hospitals.source_id`.
- Add a future alias/provenance table containing `canonical_hospital_id`, `source_id`, `raw_source_id`, `normalized_external_id`, `source_type`, `role` (`primary`, `historical`, `cross-reference`), `active`, `first_seen_at`, `last_seen_at`, `approval_actor`, and `approval_timestamp`.
- Normalize OSM IDs with a type and numeric/validated identifier, such as `osm:node/123`, `osm:way/456`, or `osm:relation/789`.
- Map node/way/relation changes only through an approved alias mapping. Never infer that a changed type or new ID means the same or a different hospital based on name alone.
- Duplicate exact `(source_id, normalized_external_id)` remains a strong identity match.
- Conflicting aliases require human collision review and must remain candidates until approved.
- Preserve the old source OSM ID as a historical alias and never delete the provenance of a superseded ID.

This uses existing `source_id`/`external_id` for compatibility while avoiding loss of provenance when OSM objects are replaced or retagged.

### 4. Import-manifest coordinate statuses

Add three explicit manifest statuses before any database import:

- `approved_identity_valid_point`: canonical candidate approved; source or human-approved point coordinates are finite and inside India's existing coordinate bounds.
- `approved_identity_no_point`: canonical candidate approved; no routing point exists or no approved point exists. Insert the identity only if owner-approved. Store both coordinates as NULL and mark routing eligibility false.
- `quarantined_identity`: not safe to insert or not safe to create an operational routing candidate.

The manifest must also distinguish `point_source` (`source`, `approved_geospatial_review`, or `absent`) and `routing_destination_eligible` (`true`/`false`).

Rules:

- Valid points may become `hospitals.latitude` and `longitude` only after validation by the existing `validate_coordinates()` pair rule.
- Approved identities with no point must remain NULL/NULL and must not enter OSRM route calls or straight-line ranking destinations.
- Polygon/MultiPolygon geometry is not a routing point by itself; a future geometry field or approved representative point is required.
- `quarantined_identity` records remain outside the import manifest.
- A source point that is missing, incomplete, invalid, or out of bounds is not corrected by a district centroid or invented PIN.

The routing module currently validates a hospital destination and returns invalid-coordinate status. The import workflow must exclude coordinate-less records earlier, so they cannot be passed as routing destinations or treated as inferred distances.

### 5. Minimum durable import-run and per-record provenance

The existing repository has `update_history` and source fields, but no `import_run` table or complete raw-source provenance table. The minimum design should be supported as import-run artifacts immediately and migrated only if the project owner requires database-durable provenance.

Minimum import-run structure:

- `import_run_id`
- Source workbook path/name and SHA-256 source hash
- Sheet name
- Importer version or commit-independent specification version
- Dry-run timestamp and UTC timestamp
- Counts: 52,584 total, 35,708 eligible, 5,910 excluded, 10,966 quarantined
- Collision summary: 939 groups / 2,228 rows
- Approval actor and approval timestamp
- Approved manifest hash
- Transaction/rollback identifier
- Status: dry-run, approved, executing, completed, rolled-back, or failed
- Result counts and post-import validation digest

Minimum per-record provenance structure:

- Import run ID
- Workbook and sheet name
- Source row number
- Raw source ID and normalized OSM external ID
- Raw facility name and Latin name
- Raw and normalized name
- Raw state, normalized state, state code
- Raw district, normalized district
- Raw subdistrict and district geography fields
- Raw latitude and raw longitude
- Raw amenity and healthcare tags
- Raw geometry type and geometry payload hash or string reference
- Import eligibility status and reason
- Candidate identity status
- Coordinate manifest status and coordinate source
- Collision-group ID and resolution decision
- Canonical hospital ID, if one was approved
- Approval actor, approval reason, and timestamp
- Data-source ID and verification status
- Import operation, previous state, and result

The first implementation should use an immutable import manifest and append-only audit export. The repository's `update_history` JSON may record database mutations, but it does not replace structured source-row provenance. A future migration may add `import_runs` and `source_record_provenance` tables plus an alias table if database-durable replay and audit are required.

## Revised name/location uniqueness recommendation

The existing `(name_norm, state_norm, district_norm, pincode)` UNIQUE constraint should remain in place for the current schema until collision resolution is complete. It should not be removed in isolation.

The future-safe sequence is:

1. Create and human-approve canonical identity mappings for the 939 collision groups.
2. Add canonical identity and source-alias tables.
3. Backfill existing hospitals and source provenance.
4. Enforce new canonical identity uniqueness and preserve source/external-ID uniqueness.
5. Only then drop or replace the broad legacy name/location/PIN UNIQUE constraint.

This prevents genuine facilities from being merged while preventing repeated alias imports from creating duplicates.

## Revised unresolved Task 4.2 decisions requiring owner approval

1. Whether canonical identity becomes a new table or a `canonical_hospital_id` relation on `hospitals`.
2. Which OSM object remains primary when a node/way/relation has changed.
3. Whether approved identities without coordinates may be inserted as non-routing records.
4. Whether collision review is stored in database tables or remains manifest-only for the first import.
5. Whether `import_runs` and `source_record_provenance` migrations are required immediately or after the first approved import.
6. How independently verified operational status is obtained; OSM eligibility and collision approval do not establish clinical verification.

## Risks and unresolved decisions

1. The Hospital Master is a synthetic-resource dataset; identity data should not be represented as verified real data without an external evidence process.
2. 939 collision groups / 2,228 rows remain unresolved.
3. Missing coordinates and polygon-only facilities must not be silently converted to routing points.
4. No Jammu/Kashmir/Ladakh source coverage exists in the supplied workbooks.
5. Existing schema has no dedicated raw geometry or subdistrict/source-row/provenance field.
6. The current database's name/state/district/PIN uniqueness may collide even after a human resolution if PIN remains empty.
7. The synthetic capability/resource sheets must remain isolated from real recommendations.
8. The snake workbook is not clinical evidence and must not influence ASV or suitability fields.
9. The importer baseline count is stable, but the actual database may already contain live, OSM, or admin-curated records requiring merge policy.
10. No approval authority or clinical verification source is specified.

## Go/no-go criteria

### GO only if all are true

- A named human approver accepts the eligible, excluded, quarantined, and collision manifests.
- Source hashes and a fresh dry-run summary are approved.
- Every row in the import manifest has a valid source, external ID, normalized state, and approved identity decision.
- Missing-coordinate and polygon records are explicitly excluded or assigned an approved source point; none are invented.
- Duplicate resolution covers all 939 groups and 2,228 rows.
- Existing database data has been inventoried and exact external-ID conflicts have been approved.
- No synthetic sheet or snake-reference row enters the real hospital, facility, or ASV tables.
- A restorable database backup exists and migration state is recorded.
- Transaction, post-import validation, and rollback procedures are tested on a throwaway copy.
- Complete tests pass after a prospective import implementation, but no import implementation is authorized by this specification alone.

### NO-GO if any are true

- The source is considered verified real data without independent evidence.
- Any synthetic capability or resource is mapped to real availability.
- Synthetic ASV quantity is inferred as a specific antivenom formulation.
- Any collision is merged without human approval.
- Missing coordinates or polygon geometry are converted into fabricated routing destinations.
- Jammu & Kashmir or Ladakh are claimed covered without a supplied source.
- Backup, transaction, audit, or idempotency validation cannot be demonstrated.
- Existing database uniqueness or external-ID conflicts are unresolved.
- Clinical suitability is derived from snake species/image predictions.
- The first database import is not separately authorized by the project owner.
