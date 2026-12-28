# SerpentID Hospital Dataset Import — Dry-Run Report

- **Generated (UTC):** `2026-12-27T05:03:35+00:00`
- **Mode:** `DRY_RUN_ONLY`
- **Database modified:** `False`
- **Synthetic resources imported:** `False`

> DRY RUN ONLY: No SQLite database was opened, migrated, inserted into, or updated.
> All synthetic capability and resource sheets are audited strictly as DEMONSTRATION DATA and excluded from import.
> Possible name+location duplicates are flagged for review and NEVER automatically merged.
> Excluded and quarantined rows from Hospital Master are preserved in the accompanying issues CSV.

## Hospital Master Evaluation

- **Source:** `India_Hospital_Synthetic_Resource_Dataset.xlsx` → `Hospital Master` (`source_id`: `src_osm_india_hospital_master`)
- **Total source rows:** 52,584
- **Eligible hospital rows:** 35,722
- **Excluded rows:** 5,899
- **Quarantined rows:** 10,963
- **Duplicate OSM IDs (quarantined):** 0
- **Possible name+location duplicate groups (NOT merged):** 939 groups (2,228 rows)

### Data Quality Indicators

| Metric | Count |
| :--- | ---: |
| Missing name (both primary and latin) | 1,097 |
| Missing coordinates (both lat & lon empty) | 5,084 |
| Incomplete coordinates (only one present) | 0 |
| Invalid / out-of-India coordinates | 0 |
| Missing state / UT | 350 |
| Invalid state / UT | 0 |
| Missing district | 350 |
| Missing subdistrict / block | 350 |

### Excluded Rows by Reason

| Reason | Count |
| :--- | ---: |
| `excluded_eye_only_name` | 2,456 |
| `excluded_ayush_alternative_name` | 1,457 |
| `excluded_dental_name` | 566 |
| `excluded_doctor_or_clinic_name` | 448 |
| `excluded_ambiguous_specialty_name` | 349 |
| `excluded_diagnostic_lab_name` | 284 |
| `excluded_veterinary_name` | 120 |
| `excluded_rehab_hospice_name` | 118 |
| `excluded_pharmacy_name` | 43 |
| `excluded_ayush_alternative_tag` | 18 |
| `excluded_rehab_hospice_tag` | 12 |
| `excluded_diagnostic_lab_tag` | 9 |
| `excluded_pharmacy_tag` | 7 |
| `excluded_eye_tag` | 4 |
| `excluded_non_hospital_poi_tag` | 3 |
| `excluded_dental_tag` | 3 |
| `excluded_veterinary_tag` | 2 |

### Quarantined Rows by Reason

| Reason | Count |
| :--- | ---: |
| `quarantined_ambiguous_specialty_name` | 5,644 |
| `quarantined_missing_coordinates` | 3,647 |
| `quarantined_missing_name` | 1,090 |
| `quarantined_missing_state` | 274 |
| `quarantined_ambiguous_mixed_tag` | 194 |
| `quarantined_unreliable_name` | 114 |

### Eligible Facilities by Inferred Type

| Facility Type | Count |
| :--- | ---: |
| `other` | 34,674 |
| `primary_health_centre` | 453 |
| `community_health_centre` | 234 |
| `district_hospital` | 178 |
| `sub_district_hospital` | 141 |
| `government_medical_college` | 42 |

### State-wise Eligible Hospital Counts

| State / UT | Eligible Hospitals |
| :--- | ---: |
| Maharashtra | 5,559 |
| Tamil Nadu | 4,380 |
| Gujarat | 3,334 |
| Uttar Pradesh | 2,778 |
| Andhra Pradesh | 2,423 |
| Karnataka | 2,308 |
| Rajasthan | 2,156 |
| Punjab | 2,148 |
| Telangana | 1,749 |
| Kerala | 1,623 |
| Madhya Pradesh | 1,569 |
| Haryana | 925 |
| Odisha | 768 |
| West Bengal | 738 |
| Bihar | 631 |
| Jharkhand | 515 |
| Chhattisgarh | 470 |
| Delhi | 356 |
| Uttarakhand | 321 |
| Assam | 291 |
| Himachal Pradesh | 252 |
| Goa | 93 |
| Manipur | 57 |
| Nagaland | 50 |
| Mizoram | 44 |
| Meghalaya | 41 |
| Tripura | 33 |
| Puducherry | 31 |
| Dadra and Nagar Haveli and Daman and Diu | 28 |
| Chandigarh | 16 |
| Sikkim | 13 |
| Andaman and Nicobar Islands | 11 |
| Arunachal Pradesh | 11 |

### Example Normalized Eligible Records

- `osm:node/14072044535` — **Sunshine Hospital** (Karnataka, district: Bangalore, type: `other`, coords: 13.059585, 77.648516, raw state: `Karnātaka`, status: `unavailable`)
- `osm:node/11407254183` — **MEDSTAR Speciality Hospital** (Karnataka, district: Bangalore, type: `other`, coords: 13.058128, 77.5860405, raw state: `Karnātaka`, status: `unavailable`)
- `osm:node/5520252375` — **Care Health** (Karnataka, district: Bangalore, type: `other`, coords: 13.0552027, 77.6028234, raw state: `Karnātaka`, status: `unavailable`)
- `osm:node/9527967835` — **Shree Manyata Hospitals** (Karnataka, district: Bangalore, type: `other`, coords: 13.0544507, 77.6316369, raw state: `Karnātaka`, status: `unavailable`)
- `osm:node/7577248224` — **Icon Hospital** (Karnataka, district: Bangalore, type: `other`, coords: 13.0528211, 77.6041042, raw state: `Karnātaka`, status: `unavailable`)

### Sample Possible Name+Location Duplicates (NOT Merged)

- **Government Hospital** (Tamil Nadu / Salem): 16 distinct records (`osm:node/7840647161, osm:node/7840647206, osm:node/7840647151, osm:node/7840647180, osm:node/7840647212`)
- **Government Hospital** (Karnataka / Bangalore): 12 distinct records (`osm:node/7576958066, osm:node/7576958052, osm:node/8188038473, osm:node/8188038457, osm:node/8188038786`)
- **Government Hospital** (Andhra Pradesh / Kurnool): 11 distinct records (`osm:node/7813105712, osm:node/7812993644, osm:node/7812993630, osm:node/7813207096, osm:node/7813207082`)
- **Government Hospital** (Tamil Nadu / Erode): 11 distinct records (`osm:node/7843845296, osm:node/7843519109, osm:node/7843519060, osm:node/7257346778, osm:node/7843845268`)
- **Government Hospital** (Tamil Nadu / Thanjavur): 10 distinct records (`osm:node/7836402179, osm:node/7830060159, osm:node/7836402149, osm:node/7836402153, osm:node/7836402203`)

## Synthetic Resources Audit (DEMONSTRATION DATA — EXCLUDED FROM IMPORT)

- **Source:** `India_Hospital_Synthetic_Resource_Dataset.xlsx`
- **Label:** `DEMONSTRATION DATA` | **Status:** `simulated` | **Imported:** `False`
- **Synthetic Capabilities rows:** 52,584
- **Synthetic Resources rows:** 52,584
- **ASV capability scenario counts:** `{'Yes': 23679, 'Unknown': 10492, 'No': 18413}`
- **Emergency dept scenario counts:** `{'Unknown': 7826, 'Yes': 39481, 'No': 5277}`
- **Blood bank scenario counts:** `{'Unknown': 10417, 'Yes': 14898, 'No': 27269}`
- **ICU scenario counts:** `{'True': 52139, 'False': 445}`
- **Simulated ASV vials > 0:** 45,742 | **= 0:** 6,842

### Cross-Sheet Synthetic Contradictions Detected

| Contradiction | Count |
| :--- | ---: |
| `asv_no_but_vials_gt_0` | 16,075 |
| `asv_unknown_but_vials_gt_0` | 9,116 |
| `asv_yes_but_vials_eq_0` | 3,128 |
| `blood_bank_no_but_units_gt_0` | 27,121 |
| `ed_no_but_spaces_gt_0` | 5,277 |

*All synthetic capabilities, beds, ICU, emergency, blood, and ASV values are DEMONSTRATION DATA only. They are excluded from import and clinical scoring.*

## Health Facilities Full Workbook Audit

- **Source:** `health_facilities_converted.xlsx` → `Health Facilities` (`source_id`: `src_osm_india_health_facilities`)
- **Total source rows:** 139,664
- **Eligible hospital rows:** 35,722
- **Excluded rows:** 89,319
- **Quarantined rows:** 14,623
- **Duplicate OSM IDs (quarantined):** 3,660
- **Possible name+location duplicate groups (NOT merged):** 939 groups (2,228 rows)

### Data Quality Indicators

| Metric | Count |
| :--- | ---: |
| Missing name (both primary and latin) | 3,017 |
| Missing coordinates (both lat & lon empty) | 8,856 |
| Incomplete coordinates (only one present) | 0 |
| Invalid / out-of-India coordinates | 0 |
| Missing state / UT | 1,292 |
| Invalid state / UT | 0 |
| Missing district | 1,292 |
| Missing subdistrict / block | 1,292 |

### Excluded Rows by Reason

| Reason | Count |
| :--- | ---: |
| `excluded_non_hospital_health_post_or_centre` | 40,113 |
| `excluded_doctor_or_clinic_tag` | 25,072 |
| `excluded_pharmacy_tag` | 7,471 |
| `excluded_dental_tag` | 5,913 |
| `excluded_eye_only_name` | 2,456 |
| `excluded_ayush_alternative_name` | 1,457 |
| `excluded_ayush_alternative_tag` | 1,436 |
| `excluded_non_hospital_tag` | 1,422 |
| `excluded_diagnostic_lab_tag` | 1,168 |
| `excluded_rehab_hospice_tag` | 735 |
| `excluded_dental_name` | 566 |
| `excluded_doctor_or_clinic_name` | 448 |
| `excluded_ambiguous_specialty_name` | 349 |
| `excluded_diagnostic_lab_name` | 284 |
| `excluded_veterinary_name` | 120 |
| `excluded_rehab_hospice_name` | 118 |
| `excluded_eye_tag` | 87 |
| `excluded_non_hospital_poi_tag` | 55 |
| `excluded_pharmacy_name` | 43 |
| `excluded_veterinary_tag` | 6 |

### Quarantined Rows by Reason

| Reason | Count |
| :--- | ---: |
| `quarantined_ambiguous_specialty_name` | 5,644 |
| `quarantined_duplicate_external_id` | 3,660 |
| `quarantined_missing_coordinates` | 3,647 |
| `quarantined_missing_name` | 1,090 |
| `quarantined_missing_state` | 274 |
| `quarantined_ambiguous_mixed_tag` | 194 |
| `quarantined_unreliable_name` | 114 |

### Eligible Facilities by Inferred Type

| Facility Type | Count |
| :--- | ---: |
| `other` | 34,674 |
| `primary_health_centre` | 453 |
| `community_health_centre` | 234 |
| `district_hospital` | 178 |
| `sub_district_hospital` | 141 |
| `government_medical_college` | 42 |

### State-wise Eligible Hospital Counts

| State / UT | Eligible Hospitals |
| :--- | ---: |
| Maharashtra | 5,559 |
| Tamil Nadu | 4,380 |
| Gujarat | 3,334 |
| Uttar Pradesh | 2,778 |
| Andhra Pradesh | 2,423 |
| Karnataka | 2,308 |
| Rajasthan | 2,156 |
| Punjab | 2,148 |
| Telangana | 1,749 |
| Kerala | 1,623 |
| Madhya Pradesh | 1,569 |
| Haryana | 925 |
| Odisha | 768 |
| West Bengal | 738 |
| Bihar | 631 |
| Jharkhand | 515 |
| Chhattisgarh | 470 |
| Delhi | 356 |
| Uttarakhand | 321 |
| Assam | 291 |
| Himachal Pradesh | 252 |
| Goa | 93 |
| Manipur | 57 |
| Nagaland | 50 |
| Mizoram | 44 |
| Meghalaya | 41 |
| Tripura | 33 |
| Puducherry | 31 |
| Dadra and Nagar Haveli and Daman and Diu | 28 |
| Chandigarh | 16 |
| Sikkim | 13 |
| Andaman and Nicobar Islands | 11 |
| Arunachal Pradesh | 11 |

### Example Normalized Eligible Records

- `osm:node/14072044535` — **Sunshine Hospital** (Karnataka, district: Bangalore, type: `other`, coords: 13.059585, 77.648516, raw state: `Karnātaka`, status: `unavailable`)
- `osm:node/11407254183` — **MEDSTAR Speciality Hospital** (Karnataka, district: Bangalore, type: `other`, coords: 13.058128, 77.5860405, raw state: `Karnātaka`, status: `unavailable`)
- `osm:node/5520252375` — **Care Health** (Karnataka, district: Bangalore, type: `other`, coords: 13.0552027, 77.6028234, raw state: `Karnātaka`, status: `unavailable`)
- `osm:node/9527967835` — **Shree Manyata Hospitals** (Karnataka, district: Bangalore, type: `other`, coords: 13.0544507, 77.6316369, raw state: `Karnātaka`, status: `unavailable`)
- `osm:node/7577248224` — **Icon Hospital** (Karnataka, district: Bangalore, type: `other`, coords: 13.0528211, 77.6041042, raw state: `Karnātaka`, status: `unavailable`)

### Sample Possible Name+Location Duplicates (NOT Merged)

- **Government Hospital** (Tamil Nadu / Salem): 16 distinct records (`osm:node/7840647161, osm:node/7840647206, osm:node/7840647151, osm:node/7840647180, osm:node/7840647212`)
- **Government Hospital** (Karnataka / Bangalore): 12 distinct records (`osm:node/7576958066, osm:node/7576958052, osm:node/8188038473, osm:node/8188038457, osm:node/8188038786`)
- **Government Hospital** (Andhra Pradesh / Kurnool): 11 distinct records (`osm:node/7813105712, osm:node/7812993644, osm:node/7812993630, osm:node/7813207096, osm:node/7813207082`)
- **Government Hospital** (Tamil Nadu / Erode): 11 distinct records (`osm:node/7843845296, osm:node/7843519109, osm:node/7843519060, osm:node/7257346778, osm:node/7843845268`)
- **Government Hospital** (Tamil Nadu / Thanjavur): 10 distinct records (`osm:node/7836402179, osm:node/7830060159, osm:node/7836402149, osm:node/7836402153, osm:node/7836402203`)
