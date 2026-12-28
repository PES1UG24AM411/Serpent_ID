# Final Hospital Dataset Quality Report

## Scope

This report summarizes the read-only audit of the hospital source workbooks. No source workbook, database, or audit evidence was modified.

## Source inventory

- `India_Hospital_Synthetic_Resource_Dataset.xlsx`
  - Sheets: `Hospital Master`, `Synthetic Capabilities`, `Synthetic Resources`, `State Summary`, `README & Limitations`
- `health_facilities_converted.xlsx`
  - Sheets: `Health Facilities`, `Summary`
- `Indian_Snakes_Identification_and_ASV_Reference.xlsx`
  - Not a hospital identity or operational hospital resource source; excluded from the hospital import audit.

## Verified fresh dry-run baseline

### Hospital Master

- Source rows: 52,584
- Eligible: 35,708
- Excluded: 5,910
- Quarantined: 10,966
- Accounting: 52,584 / 52,584
- Missing names: 1,097
- Missing coordinates: 5,084
- Incomplete coordinates: 0
- Invalid/out-of-India coordinates: 0
- Missing state: 350
- Missing district: 350
- Missing subdistrict: 350
- Name/location collision groups: 939
- Collision rows: 2,228

### Health Facilities

- Source rows: 139,664
- Eligible: 35,708
- Excluded: 89,330
- Quarantined: 14,626
- Name/location collision groups: 939
- Collision rows: 2,228

## Duplicate and identity findings

- 939 collision groups contain 2,228 rows.
- The collision inventory does not prove merge, branch, or duplicate identity.
- The corrected human-review artifacts classify all 939 groups as insufficient evidence and PENDING.
- Existing exact OSM identifiers must remain source aliases; they are not automatically canonical identities.

## Resource and synthetic findings

- Synthetic capability and resource sheets contain 52,584 rows each.
- Synthetic values are excluded from real import and clinical scoring.
- Contradictory synthetic ASV/capability values are counted for audit only and are not repaired or converted into real resource facts.

## Data-quality disposition

- Eligible records are technically review candidates; eligible does not mean human-approved canonical import.
- Excluded records remain excluded by documented conservative rules.
- Quarantined records remain quarantined because of missing fields, ambiguity, duplicates, or coordinate/name/state issues.
- No source record was silently deleted or overwritten.

## Validation

- Dry-run mode: `DRY_RUN_ONLY`
- Database modified: `False`
- Synthetic resources imported: `False`
