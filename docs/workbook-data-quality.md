# Workbook migration data-quality report

Source: `ResourceHeatMap-Project.xlsx`, worksheet `Project Allocation`.

## Parsed structure

- 189 allocation rows
- 18 client names after merged-cell resolution
- 35 distinct client/project combinations
- 107 normalized employee-name keys (identity not deduplicated beyond normalization)
- 104 weekly date columns, 2026-01-05 through 2027-12-27
- 3,728 nonzero numeric weekly allocation entries

## Validation findings

| Finding | Count | Treatment |
|---|---:|---|
| Missing contractual allocation commitment | 65 | Warning; retain null, do not convert to 0% |
| Missing project end date | 53 | Warning; retain null |
| Missing project start date | 40 | Warning; retain null |
| Missing Billable / Non-Billable classification | 32 | Warning; do not infer |
| Missing or placeholder employee name | 12 | Blocking; exclude row from commit pending correction |
| Missing project status | 10 | Warning; retain null |
| Potential duplicate client/project/employee/role assignment | 2 | Blocking; resolve before commit |
| Missing client | 1 | Blocking; resolve before commit |
| Invalid weekly hours | 0 | No invalid numeric hour values found after treating whitespace-only cells as blank |

Total: 215 validation flags (200 warnings, 15 blocking). Blocking rows must not be imported by `import_excel.py --commit`.

## Important interpretation notes

- Excel column I stores fractional percentages (for example, `0.5`); the application stores the equivalent percentage as `50.0`.
- Column J contains formulas and is not used as the source of truth. Planned totals are recalculated from weekly records.
- The formula in sample rows sums K:BJ (52 weeks), while the sheet contains K:DJ (104 weeks). Application totals use all dated weekly values; the formula discrepancy should be reconciled with the workbook owner.
- Non-breaking-space-only cells in weekly columns are treated as blank cells, not as zero-hour numeric entries.
- The source workbook has no actual-hours records. Actual utilization must remain empty until separately entered/imported.
