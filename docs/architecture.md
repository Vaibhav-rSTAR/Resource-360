# Resource360 – Architecture & Stage 1 Design

## 1. Product boundaries
The PRD is authoritative. The Excel workbook is an initial migration source, not the future system of record. PostgreSQL is the system of record after cutover.

## 2. Core data dictionary

| Entity / field | Type | Meaning / rule | Source / validation |
|---|---|---|---|
| Client.name | varchar | Customer/account name | Excel A; merged cells are forward-filled only across their merged range |
| Project.name | varchar | Project name within client | Excel B; uniqueness scoped to client |
| Project.status | varchar | Source project status | Excel C; preserve source text |
| Project.start_date | date nullable | Project start | Excel D; blank remains null |
| Project.end_date | date nullable | Project end | Excel E; blank remains null |
| Resource.employee_name | varchar | Display name | Excel G; retain original source spelling |
| Resource.normalized_name | varchar | Match/search key | Unicode NFKC, whitespace collapsed, case-folded; never replace display name |
| Resource.primary_role | varchar nullable | Role on imported assignment / initial primary role | Excel F; role can vary by assignment, so assignment.role_name is authoritative for project role |
| Assignment.billable_classification | enum-like varchar | Billable / Non-Billable classification | Excel H; unknown values flagged, not inferred |
| Commitment.commitment_pct | numeric nullable | Contractual / SoW allocation commitment | Excel I stored as percent (Excel 0.5 => 50); independent of weekly hours |
| WeeklyPlannedAllocation.week_start | date | Week beginning date | Excel K:DJ, 104 dates from 2026-01-05 through 2027-12-27 |
| WeeklyPlannedAllocation.hours | numeric | Planned hours for one assignment in one week | Excel K:DJ; nonnegative; multiple projects aggregate at resource/week |
| WeeklyActualHours.hours | numeric | Actual hours for one assignment in one week | Separate manual/import flow; never derived from plan |
| Resource.weekly_capacity_hours | numeric | Default weekly capacity | 40 hours; future calendar support may override by resource/date |
| ResourceDemand | dates, role, quantity, hours | Future demand | New planning entity; no direct equivalent in current workbook |
| AuditLog | JSON/text | Actor, action, before/after | Required for allocation changes and imports |
| ImportHistory | JSON/text | File, type, validation summary, status | Required for traceable migration and actual-hours imports |

### Workbook field mapping

| Excel columns | Source meaning | Destination |
|---|---|---|
| A | Client (vertically merged) | clients.name |
| B | Project | projects.name |
| C | Project status | projects.status and assignment.assignment_status (source row context) |
| D–E | Project start/end | projects.start_date / end_date |
| F | Role | resource_project_assignments.role_name |
| G | Employee name | resources.employee_name |
| H | Billable / Non-Billable | resource_project_assignments.billable_classification |
| I | Allocation %age | contractual_allocation_commitments.commitment_pct |
| J | Total Hours formula | Not imported as truth; recomputed from weekly records. Source formula retained in preview report |
| K–DJ | 104 weekly columns | weekly_planned_allocations (one dated row per nonzero value) |

## 3. ER diagram

```mermaid
erDiagram
  ROLES ||--o{ USERS : grants
  CLIENTS ||--o{ PROGRAMS : groups
  CLIENTS ||--o{ PROJECTS : owns
  PROGRAMS o|--o{ PROJECTS : contains
  RESOURCES ||--o{ RESOURCE_PROJECT_ASSIGNMENTS : assigned
  PROJECTS ||--o{ RESOURCE_PROJECT_ASSIGNMENTS : staffed
  RESOURCE_PROJECT_ASSIGNMENTS ||--o{ CONTRACTUAL_ALLOCATION_COMMITMENTS : commits
  RESOURCE_PROJECT_ASSIGNMENTS ||--o{ WEEKLY_PLANNED_ALLOCATIONS : plans
  RESOURCE_PROJECT_ASSIGNMENTS ||--o{ WEEKLY_ACTUAL_HOURS : records
  RESOURCES ||--o{ RESOURCE_SKILLS : has
  SKILLS ||--o{ RESOURCE_SKILLS : classifies
  PROJECTS ||--o{ RESOURCE_DEMANDS : requests
  USERS ||--o{ AUDIT_LOGS : acts
  USERS ||--o{ NOTIFICATIONS : receives
```

## 4. Application architecture

- **Frontend:** React + Vite; responsive enterprise UI; weekly heat map is default landing module.
- **Backend:** FastAPI REST API; central calculation service; server-side role checks.
- **Database:** PostgreSQL; normalized relational entities; weekly records are rows, not 104 columns.
- **Import:** openpyxl-based workbook parser; preview report before commit; source row and source values retained for reconciliation.
- **Authentication:** OAuth2 password flow with signed JWT for this initial foundation. Production should integrate the organization's OIDC/SSO provider and rotate all secrets.
- **Audit:** allocation write operations record before/after values and actor.
- **Tests:** calculation tests for PRD's mandatory scenarios; expand to API/RBAC/import integration tests before production.

## 5. Navigation

1. Overview / Executive Dashboard
2. Resource Heat Map (default; weekly)
3. Allocation Planner
4. Resource Directory
5. Clients & Projects
6. Actual Utilization
7. Reports & Analytics
8. Notifications
9. Audit History
10. Administration

## 6. Calculation contract

For each resource and week:
- planned hours = sum of all weekly planned assignment hours
- planned % = planned hours / standard weekly capacity × 100
- available hours = max(capacity − planned hours, 0)
- over-allocation hours = max(planned hours − capacity, 0)
- actual hours = sum of actual-hour records only
- actual % = actual hours / standard weekly capacity × 100
- planned-vs-actual variance = planned hours − actual hours
- billable/non-billable planned and actual values are independently grouped by assignment classification

Contractual commitment is stored separately as a dated commitment value and is never an input to planned/actual calculations.

## 7. Security model

- Super Administrator: system administration (not allocation editing under the strict PRD rule).
- Director of Delivery: organization-wide read/reporting.
- Delivery Manager: allocation edit only within assigned client/project portfolio, enforced by `user_portfolio_access`.
- Resource Manager: organization-wide allocation edit.
- Program Manager, Project Manager, PMO, Executive Leadership: read-only, with scope to be applied to query filtering.
- Backend rejects allocation write unless role is Delivery Manager or Resource Manager, exactly matching the PRD. Super Administrator can administer the system but cannot change allocations unless the policy is explicitly revised.

## 8. Assumptions and unresolved questions

1. Resource identity: workbook has names but no employee IDs. Do not merge same-name people automatically without HR identifier confirmation.
2. Project hierarchy: workbook has client/project only; Program entity exists in target model but no program mapping is supplied.
3. Date blanks: remain null; project dates are not inferred from weekly allocation spans.
4. Allocation percent: Excel fractional values are converted to displayed percentage (0.5 => 50%).
5. Total Hours: workbook formula references K:BJ only in some rows, whereas weekly columns continue through DJ. System totals will be recomputed from all imported weekly rows; workbook formula output is retained for reconciliation.
6. Capacity: default 40 hours per week; holidays, part-time capacity and regional calendars need a later working-calendar policy.
7. Actual hours: no actual-hours source workbook supplied; actuals begin empty and must be entered/imported separately.
8. Duplicate assignments: exact normalized resource/project/role matches are flagged; same-name employees across projects are expected and must share one resource record only after identity is validated.
9. Delivery Manager portfolio scope: source workbook does not define manager-to-client/project ownership. This mapping must be configured before enabling DM writes.
10. Super Administrator allocation edits: strict PRD interpretation excludes Super Administrator from allocation editing; current API enforces this.
11. Resource status: source status describes project/assignment context, not necessarily employee employment status. It must not be used as HR active/inactive without confirmation.
12. Source has placeholder role/name rows and inconsistent classification values; these require exception review before production migration.

## 9. Stage plan

- Stage 1: source analysis, schema, architecture, mapping, ambiguity register (this document).
- Stage 2: foundation, PostgreSQL, auth, RBAC, master data, migrations.
- Stage 3: allocation engine, planner, heat map, audit.
- Stage 4: actual utilization and import.
- Stage 5: executive dashboard, bench, demand, analytics, exports.
- Stage 6: governance, notifications, scoped access, integration and production hardening.
