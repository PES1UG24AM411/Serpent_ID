# Corrected Human Review Report: Hospital Collision Groups

## Scope and status

- Source collision file: `reports/manual_review/name_location_collision_groups.csv`
- Source eligible inventory: `reports/manual_review/eligible_facility_inventory.csv`
- Original human-review artifacts remain unchanged.
- Corrected review groups: **939**
- Collision rows represented: **2,228**
- Every human decision and review status is **PENDING**.

## Evidence-based category

- `INSUFFICIENT_EVIDENCE`: **939**
- `SAME_PHYSICAL_HOSPITAL`: **0**
- `DIFFERENT_BRANCHES`: **0**
- `SIMILAR_NAMES_DIFFERENT_FACILITIES`: **0**
- `SAME_LOCATION_UNCERTAIN_IDENTITY`: **0**

The available inventory does not contain enough evidence to assign a same-hospital, branch, duplicate, or distinct-facility conclusion. Coordinate differences, normalized names, and separate OSM IDs are observations, not identity proof.

## Observed evidence

- Source OSM identifiers: 2,228 unique identifiers represented across 939 groups.
- Names, state, district, coordinates, tags, and collision classification are preserved.
- Eligible inventory matches: all IDs matched in 939 groups; some or no IDs matched in the remaining groups.
- Missing coordinates in source groups: 0.

## Missing evidence

Every group should be treated as official-source verification pending. Missing evidence may include:

- street address or postal address;
- official hospital registration or licensing identifier;
- operator or ownership information;
- telephone or website identity confirmation;
- official branch/site maps or lists;
- historical OSM geometry or node/way/relation replacement evidence;
- cross-source record linkage with a canonical official ID.

## Preliminary recommendations

- All 939 groups: `UNCERTAIN` / `INSUFFICIENT_EVIDENCE`.
- No group is classified as a possible same-hospital merge or a proven distinct facility.
- No database action is recommended.

## Official-source verification

All 939 groups need official-source verification or another authoritative identity record before a human decision can be made. No group is approved or resolved by this artifact.

## Validation

- Corrected CSV rows: 939
- Unique collision group IDs: 939
- PENDING human decisions: 939
- PENDING human-review statuses: 939
- Collision row count preserved: 2,228
- Source audit and workbook files were not modified.
