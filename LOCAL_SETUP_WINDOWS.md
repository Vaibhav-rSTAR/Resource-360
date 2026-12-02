# Resource360 – Local Setup on Windows

No passwords or secrets are stored in this document. All local secrets live in `backend\.env` (git-ignored).

## Installed prerequisites (verified 2026-11-25)

| Component | Version | Location / notes |
|---|---|---|
| Python | 3.12.10 | `%LOCALAPPDATA%\Programs\Python\Python312` (on user PATH) |
| pip | 25.0.1 | bootstrapped via `python -m ensurepip` |
| Node.js / npm | 26.13.1 / 11.20.0 | `OpenJS.NodeJS.LTS` via winget |
| PostgreSQL | 17.12 | `C:\Program Files\PostgreSQL\17`, service `postgresql-x64-17` (Automatic), port 5432; `bin` on user PATH |

## Project location

```
C:\Users\rSTAR_User\OneDrive - rSTAR Technologies LLC\Vaibhav\rSTAR Management\Claude Project\Resource360 Project\Resource-360
```

This is the git repository and the codebase in use (since 2026-12-02). The earlier working copy `...\Resource360 Project\resource360` is no longer used.
On Windows the backend uses `backend\.venv`; `backend\.venv-mac` belongs to the Mac setup (`Run Resource360.command`).

Below, `$R360` refers to this folder:

```powershell
$R360 = "C:\Users\rSTAR_User\OneDrive - rSTAR Technologies LLC\Vaibhav\rSTAR Management\Claude Project\Resource360 Project\Resource-360"
```

## Important: Application Control on this machine

Windows Application Control blocks the generated launcher `.exe` files inside `backend\.venv\Scripts` (e.g. `alembic.exe`, `uvicorn.exe`, `pytest.exe`).
Always run tools through the venv's Python instead:

```powershell
.\.venv\Scripts\python.exe -m alembic ...
.\.venv\Scripts\python.exe -m uvicorn ...
.\.venv\Scripts\python.exe -m pytest ...
```

Activating the venv is not required.

## One-time setup (already done)

```powershell
# Backend
cd "$R360\backend"
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Frontend
cd "$R360\frontend"
npm install
```

### Environment file

`backend\.env` was created from `backend\.env.example` with randomly generated values for the DB password, `JWT_SECRET`, and `R360_ADMIN_PASSWORD`.
Variables: `DATABASE_URL`, `JWT_SECRET`, `ACCESS_TOKEN_MINUTES`, `CORS_ORIGINS`, `R360_ADMIN_EMAIL`, `R360_ADMIN_PASSWORD`.

### Database

Created by `scripts\setup-local-db.ps1` (idempotent, never drops anything; prompts securely for the `postgres` password):

- Role `resource360` — LOGIN, NOSUPERUSER, NOCREATEDB, NOCREATEROLE; password = the one in `DATABASE_URL` in `backend\.env`
- Database `resource360`, owned by `resource360`

To re-run: `powershell -ExecutionPolicy Bypass -File "$R360\scripts\setup-local-db.ps1"`

### Migration and seed

```powershell
cd "$R360\backend"
.\.venv\Scripts\python.exe -m alembic upgrade head      # schema -> 0001_initial_schema

# seed.py reads the admin credentials from the process environment (not from .env):
$kv=@{}; Get-Content .env | % { $k,$v = $_ -split '=',2; $kv[$k]=$v }
$env:R360_ADMIN_EMAIL = $kv.R360_ADMIN_EMAIL; $env:R360_ADMIN_PASSWORD = $kv.R360_ADMIN_PASSWORD
.\.venv\Scripts\python.exe seed.py                      # creates 8 roles + admin (skips existing)
Remove-Item Env:R360_ADMIN_PASSWORD
```

## Starting Resource360

PostgreSQL starts automatically with Windows. Check it with `Get-Service postgresql-x64-17`.

**Terminal 1 – Backend (FastAPI)**

```powershell
cd "$R360\backend"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```

**Terminal 2 – Frontend (Vite)**

```powershell
cd "$R360\frontend"
npm run dev
```

Stop either process with **Ctrl+C** in its terminal.

## Local URLs

| What | URL |
|---|---|
| Frontend | http://localhost:5173 |
| API | http://localhost:8000/api |
| Health check | http://localhost:8000/api/health |
| API docs (Swagger) | http://localhost:8000/docs |

## Login

- Email: `admin@resource360.local`
- Password: the `R360_ADMIN_PASSWORD` value in `backend\.env`

Second local login, for allocation editing (the Super Administrator is read-only for allocations under PRD Rule D):

- Email: `rm@resource360.local` (role: Resource Manager)
- Password: the `R360_RM_PASSWORD` value in `backend\.env`

## Allocation Planner rules (agreed defaults, 2026-11-25)

Enforced in `backend/app/services/allocation_rules.py`; endpoints in `backend/app/api/planner.py`.

- Who can edit: Super Administrator and Resource Manager (all projects); Delivery Manager (only clients/projects in `user_portfolio_access` — none assigned yet); everyone else read-only. Super Administrator editing was added on 2026-11-27 by the Resource Assignment Management requirement and deliberately extends PRD Rule D; the role sets are in `backend/app/core/security.py`.
- Past weeks are locked. A Resource Manager or Super Administrator can unlock them ("Past weeks locked" button); those changes are flagged in the audit log.
- Assignments are never deleted. Lifecycle: Active → Released (had history) or Cancelled (released before any hours). Release removes planned hours for weeks starting on/after the effective release date; earlier weeks are kept.
- Assignment-level edits (role, billing, contractual %, dates, comments, release) use a version number; a stale version is rejected with 409. Contractual % changes are effective-dated (earlier periods keep the old %).
- Only one Active assignment per employee + project + role (released ones can be re-assigned). A second assignment for the same employee on the same project with overlapping dates (e.g. another role) is flagged and needs explicit confirmation. Imported assignments have no dates, so they count as open-ended.
- Assignments cannot be created on projects with status Inactive, Closed, Completed or Cancelled, or for inactive employees.
- A release dated in the future keeps the person assigned (shown as "Releases <date>") until that date; weeks before it stay editable.
- Audit History (sidebar) and per-assignment history are visible to Super Administrator, Director of Delivery, Resource Manager, Delivery Manager and PMO. Each entry records assignment, client, project, resource, action, before/after values, effective date, user, timestamp and reason.
- Read-only module views derived from the same records: Resources (Resource Directory) and Clients & Projects.
- Excel import picks the `Current Project Allocation` tab automatically (falls back to `Project Allocation`; override with `--sheet`).

Database migrations: `cd backend` then `.\.venv\Scripts\python.exe -m alembic upgrade head` (current head: `0004_resource_master`).

## Resource Master (Resources page) — added 2026-11-27

Backend: `backend/app/api/resources.py`. Page: sidebar → Resources (`frontend/src/resources.jsx`).

- Super Administrator and Resource Manager add / edit employees, manage skills and the Skill and Designation masters. Delivery Managers edit only employees currently assigned in their portfolio. Others read-only.
- Edit, Deactivate (→ Inactive), Separate (→ Separated) and Delete are separate operations. Inactive / Separated employees cannot be assigned. Separation must release active assignments (from the day after exit, never earlier than the current week) through the standard release workflow.
- **Delete** (Super Administrator only) is allowed only for a profile with no assignments (active or historical), no planned / actual hours and that manages nobody. It removes the profile, its skill links and designation history; a full snapshot stays in Audit History. Everything else is blocked with a pointer to Deactivate / Separate.
- Skills and designations are deactivated, never deleted. Designation changes are effective-dated and never change project assignment roles.
- Current Allocation % and Availability are derived from this week's planned hours.
- The 71 imported employees have no employee ID, email or first/last name yet (only the full name). Add them through Edit (first / last name are pre-filled from the full name).

## Clients & Projects (Create / Edit / Close) — added 2026-11-27

Backend: `backend/app/api/master_data.py`. Page: sidebar → Clients & Projects (`frontend/src/clients.jsx`).

- **Close is not Delete.** Close only sets status = Closed and records date, reason, user and timestamp. There is no Delete endpoint or button for clients or projects (`DELETE` returns 405).
- Who: Super Administrator and Resource Manager — create/edit/close everything. Delivery Manager — edit/close clients and projects in their portfolio, and add projects under portfolio clients (cannot create clients). Everyone else read-only.
- Client close is blocked while the client has open projects (status other than Completed, Closed, Cancelled, Inactive). It never closes projects or releases assignments. Afterwards no new projects or assignments for that client.
- Project close: active assignments must be explicitly released (checkbox); they are released from the closure date through the standard assignment-release workflow in the same transaction as the closure. Earlier weeks, actual hours and audit history are kept.
- Project statuses: Planned → Active/Cancelled; Active ↔ On Hold; Active/On Hold → Completed; Closed only via Close; Closed and Cancelled are final (no reopening). Imported "Inactive" can move to Active, On Hold or Completed.
- Changing project dates shows the affected assignments first; saving requires confirmation and never changes allocation records.
- Client and Project codes are mandatory and unique for new records. The 13 imported clients and 28 imported projects have no code yet — add them through Edit.
- Blocked: hours < 0 or > 80, not in 0.5 steps; hours in weeks before the project start / after the project end; hours on projects with status Closed/Completed/Cancelled. Reducing hours to 0 is always allowed.
- Warnings only (save succeeds): person over 40 h in a week across projects; hours differ from the contractual %.
- Bulk set, copy pattern and release validate every week first and save nothing if any week fails.
- Release removes hours from the chosen week onward and marks the assignment Inactive; earlier weeks are kept.
- If someone else changed a cell since you loaded it, your save is rejected (409) and the grid reloads.
- Every change is written to `audit_logs` (actor, before/after). There is no approval step and no notifications yet.

To change the admin password: there is no change-password screen yet. Edit `R360_ADMIN_PASSWORD` in `.env` only affects *new* seeds (seed.py skips an existing user). To rotate, delete that user row in the database (with care) and re-run the seed, or update `password_hash` using `app.core.security.hash_password`.

## Tests

```powershell
cd "$R360\backend"
# conftest.py defaults to a Linux path (sqlite:////tmp/...); override it on Windows:
$env:DATABASE_URL = "sqlite:///$env:TEMP\r360-test.db".Replace('\','/')
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
Remove-Item Env:DATABASE_URL
```

`tests/test_excel_import.py` expects the workbook at `/mnt/data/ResourceHeatMap-Project(1).xlsx` (Linux path) and fails on Windows unless that path is adjusted.

## Excel import (not run yet)

Always preview first, review the `issues` list, and commit only after approval:

```powershell
cd "$R360\backend"
.\.venv\Scripts\python.exe import_excel.py "C:\path\to\ResourceHeatMap-Project.xlsx" --report migration-preview.json
.\.venv\Scripts\python.exe import_excel.py "C:\path\to\ResourceHeatMap-Project.xlsx" --commit --report migration-preview.json
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `python` opens the Microsoft Store | Open a new terminal (PATH updated) or disable the alias in *Settings → Apps → Advanced app settings → App execution aliases*. |
| "An Application Control policy has blocked this file" | Use `python -m <tool>` (see above). |
| Backend: connection refused to DB | `Start-Service postgresql-x64-17` (admin) and check `DATABASE_URL` in `backend\.env`. |
| Frontend login fails / CORS error | Backend must be running on port 8000; `CORS_ORIGINS` in `.env` must include `http://localhost:5173`. Set `VITE_API_URL` if the API is elsewhere. |
| Backend code changes don't take effect (log ends with "WatchFiles detected changes… Reloading..." and nothing after) | The `--reload` watcher can stall on this OneDrive folder. Press Ctrl+C in the backend terminal and start uvicorn again. |
| `/api/heatmap` returns 422 | It requires `?week_start=YYYY-MM-DD`; the UI supplies this. |
| Access-denied errors on `.pytest_cache`, `.venv` or `node_modules` | OneDrive sync is locking files; pause OneDrive sync or move the project outside OneDrive. |

## Remaining manual actions

- Excel workbook `Resource Heat Map\ResourceHeatMap-Project.xlsx` was imported on 2026-11-25 (174 of 189 rows). 15 rows were skipped as blocking (unnamed Emerson/Meeder roles, "No Names & Roles" rows, Westwood Club duplicate rows 138–139, row 192 with no client) — see `backend\migration-preview.json`. Fix them in Excel and re-run preview → commit; the import only adds missing records.
- Westwood Club rows 138–139 were fixed directly in the database on 2026-11-25: merged into assignment 131 (row 137) — weekly hours 2026-10-19 (8h), 2026-10-26 (32h), 2026-11-09 (28h) added; commitments stored per period (Mar 2026 blank, 16–23 Oct 2026 100%, 9–13 Nov 2026 blank); status set to Active. The Excel workbook itself was not changed, so the importer will still flag rows 138–139 as duplicates on any re-import (harmless — they're skipped and the data already exists).
- `npm audit` reports 2 vulnerabilities (1 moderate, 1 high) in pinned frontend deps; `recharts@2.15.0` is deprecated. Not changed.
- `frontend\vite.config.js` passes `react` instead of `react()` in `plugins`; the app builds and runs, but the React plugin (fast refresh) is likely not active.
