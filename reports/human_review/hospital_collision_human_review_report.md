# Human Review Report: Hospital Collision Groups

## Scope and status

- Source collision file: `reports/manual_review/name_location_collision_groups.csv`
- Source eligible inventory: `reports/manual_review/eligible_facility_inventory.csv`
- Collision groups: **939**
- Collision rows: **2,228**
- Every human decision in this report is **PENDING**.
- Preliminary recommendations are evidence summaries only and do not approve, merge, delete, or modify any facility.
- Automated joining is limited to exact OSM identifiers in the eligible inventory.

## Categorization summary

- `SAME_LOCATION_UNCERTAIN_IDENTITY`: 1
- `DIFFERENT_BRANCHES_OR_FACILITIES`: 938
- `SIMILAR_NAMES_DIFFERENT_FACILITIES`: 0
- `SAME_PHYSICAL_HOSPITAL`: 0
- `INSUFFICIENT_EVIDENCE`: 0

## Group review guide

Each CSV row contains:

- Group ID and normalized name;
- source names, state, district, and source identifiers;
- coordinates and available address/district evidence;
- matched eligible-inventory record count;
- tags and existing collision classification;
- a preliminary recommendation;
- an explicit PENDING human decision and evidence field.

## Review rules

1. Do not merge records based only on shared normalized names.
2. Compare source identifiers, exact coordinates, district/address evidence, and official evidence where available.
3. Distinguish branches from genuinely separate hospitals and from duplicate OSM representations.
4. A `possible_duplicate` recommendation requires explicit human approval before any database action.
5. A `distinct_facility` or `uncertain` decision remains PENDING until documented evidence is attached.

## Validation

- Review CSV rows: 939
- PENDING decisions: 939
- Collision row count from source file: 2,228
- No database or source workbook was modified.
