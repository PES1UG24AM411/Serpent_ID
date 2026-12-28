# Manual Review: Ambiguous Hospital Facilities

## Scope and provenance

Read-only reconciliation using `evaluate_facility_stream()` and actual importer normalization/classification functions against the complete 52,584-row Hospital Master workbook. No source workbook or database was modified.

## Fresh verified importer counts

These counts come from a fresh in-memory run of `evaluate_facility_stream()`:

- Eligible/include: **35,708**
- Excluded: **5,910**
- Quarantined: **10,966**
- Accounting: **52,584/52,584**
- Eligible inventory rows exported: **35,708**

## Task 3.6 reconciliation

The Task 3.6 counts were **35,708 eligible / 5,910 excluded / 10,966 quarantined**. The fresh run reproduces those same counts exactly: **35,708 / 5,910 / 10,966**, with **0 difference** in all three classifications.

The earlier reported 35,722 / 5,899 / 10,963 reconciliation was incorrect. A fresh `evaluate_facility_stream()` run is authoritative and confirms no Task 3.6 classification change.

## Collision reconciliation

- Importer collision groups: **939**
- Importer collision rows: **2,228**
- Collision CSV groups: **939**
- Collision CSV rows: **2,228**

## Automated recommendations vs human decisions

`ambiguous_facility_records.csv` contains only a keyword-priority subset of ambiguous records. The recommendation field is `preliminary_automated_recommendation`; it is not human-reviewed. Every row has `human_review_status=pending`. The separate `eligible_facility_inventory.csv` contains all importer-eligible records and must not be inferred as excluded or quarantined.

## Jammu & Kashmir and Ladakh coverage

### Source workbook findings

The source-state alias check examined all distinct raw values in both complete workbooks and searched reasonable aliases: Jammu, Kashmir, Ladakh, J&K, JK, Jammu and Kashmir, and spelling variants (ASCII/NFKD-normalized and case-insensitive).

- Hospital Master raw-state values with a match: **none**.
- Health Facilities raw `adm1_name` values with a match: **none**.
- Normalized eligible-state values with a match: **none**.
- Eligible records matching these aliases: **0**.

**Finding:** This is **absence from the source state values**, not merely zero eligible facilities. The two source inventories contain no raw or normalized Jammu/Kashmir/Ladakh aliases. This data does not prove that facilities do not exist in Jammu & Kashmir or Ladakh; it proves that neither supplied workbook covers those source state values. No aliases or coordinates were inferred.

## Geographic findings

Polygon-only geometry, including IG Hospital, Kavaratti, remains separate from point routing. Polygon centroid feasibility was assessed from source geometry, but no centroid is being used as a source coordinate.

## Unresolved human decisions

1. Approve whether the Task 3.6 classification difference requires a row-level audit.
2. Review each preliminary ambiguous recommendation.
3. Resolve collision identity and merge decisions.
4. Decide approved polygon centroid methodology.
5. Independently assess Jammu & Kashmir/Ladakh coverage completeness.

## Artifacts

- `eligible_facility_inventory.csv`: every fresh importer-eligible Hospital Master record
- `ambiguous_facility_records.csv`: preliminary subset only
- `name_location_collision_groups.csv`: exact importer collision groups
- `manual_review_report.md`: this report

## Validation

- Eligible + excluded + quarantined = 52,584 = 52,584
- Eligible inventory rows = 35,708 = fresh importer eligible count
- Collision CSV = 939 groups / 2,228 rows
- Every human review status in ambiguous CSV = pending
