"""Reports & Analytics API (read-only). Permissions are enforced here: report roles only, and Delivery / Program /
Project Managers are limited to their portfolio (app/services/reports.portfolio_project_ids)."""
import json, re
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.db import get_db
from app.models import User, AuditLog, Client, Project, Resource, Designation, ResourceProjectAssignment as RPA
from app.core.security import current_user
from app.services import reports as R
from app.services import allocation_rules as rules
from app.services import planning_horizon as horizon
from app.services.report_export import to_xlsx, to_csv

router = APIRouter(prefix="/api/reports")
MAX_WEEKS = 104


def require_reports(user: User = Depends(current_user)) -> User:
    if user.role.name not in R.REPORT_ROLES:
        raise HTTPException(403, "Your role does not have access to Reports")
    return user


def _ints(s):
    if not s:
        return []
    try:
        return [int(x) for x in s.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(422, "Filter ids must be comma-separated numbers")


def _strs(s):
    return [x for x in (s or "").split("|") if x != ""] if s else []


def filters(start: date | None = None, end: date | None = None, granularity: Literal["week", "month"] = "week",
            client_ids: str | None = None, project_ids: str | None = None, resource_ids: str | None = None,
            roles: str | None = Query(None, description="'|'-separated"), designation_ids: str | None = None,
            departments: str | None = Query(None, description="'|'-separated"), locations: str | None = Query(None, description="'|'-separated"),
            billable: Literal["All", "Billable", "Non-Billable"] = "All",
            assignment_status: Literal["Active", "Released", "Cancelled", "All"] = "Active",
            employment: Literal["Current", "Separated", "All"] = "Current",
            allocation_status: str | None = Query(None, description="'|'-separated"),
            group_by: Literal["none", "department", "designation"] = "none") -> R.Filters:
    start = start or rules.current_week()
    end = end or (rules.week_start_of(start) + timedelta(weeks=12) - timedelta(days=1))
    if end < start:
        raise HTTPException(422, "The end date must be on or after the start date")
    if (rules.week_start_of(end) - rules.week_start_of(start)).days // 7 + 1 > MAX_WEEKS:
        raise HTTPException(422, f"A report period can cover at most {MAX_WEEKS} weeks")
    if rules.week_start_of(end) < horizon.first_week() or rules.week_start_of(start) > horizon.last_week():
        raise HTTPException(422, f"The period is outside the planning horizon ({horizon.first_week()} to {horizon.last_week()})")
    st = _strs(allocation_status)
    bad = [s for s in st if s not in R.STATUSES]
    if bad:
        raise HTTPException(422, f"Unknown allocation status: {', '.join(bad)}")
    return R.Filters(start=start, end=end, granularity=granularity, client_ids=_ints(client_ids), project_ids=_ints(project_ids),
                     resource_ids=_ints(resource_ids), roles=_strs(roles), designation_ids=_ints(designation_ids),
                     departments=_strs(departments), locations=_strs(locations), billable=billable,
                     assignment_status=assignment_status, employment=employment, allocation_status=st, group_by=group_by)


def _report_key(key: str):
    meta = R.CATALOG_BY_KEY.get(key)
    if not meta:
        raise HTTPException(404, "Report not found")
    if meta["phase"] != 1 or key not in R.BUILDERS:
        raise HTTPException(404, f"{meta['title']} is planned for phase 2 and is not available yet")
    return meta


@router.get("/catalog")
def catalog(db: Session = Depends(get_db), user: User = Depends(require_reports)):
    scoped = R.portfolio_project_ids(db, user) is not None
    return {"reports": [{**c, "available": c["phase"] == 1 and c["key"] in R.BUILDERS} for c in R.CATALOG], "scoped": scoped,
            "role": user.role.name, "current_week": rules.current_week().isoformat(),
            "horizon": {"first_week": horizon.first_week().isoformat(), "last_week": horizon.last_week().isoformat()}}


@router.get("/meta")
def meta(db: Session = Depends(get_db), user: User = Depends(require_reports)):
    """Filter options, limited to the user's portfolio."""
    scope = R.portfolio_project_ids(db, user)
    projects = [p for p in db.scalars(select(Project)).all() if scope is None or p.id in scope]
    pids = {p.id for p in projects}
    clients = {c.id: c for c in db.scalars(select(Client)).all()}
    assigns = [a for a in db.scalars(select(RPA)).all() if a.project_id in pids]
    res_ids = None if scope is None else {a.resource_id for a in assigns}
    resources = [r for r in db.scalars(select(Resource).order_by(Resource.employee_name)).all() if res_ids is None or r.id in res_ids]
    return {"clients": sorted([{"id": c.id, "name": c.name} for c in clients.values() if any(p.client_id == c.id for p in projects)], key=lambda x: x["name"].lower()),
            "projects": sorted([{"id": p.id, "name": p.name, "client_id": p.client_id, "client": clients[p.client_id].name if p.client_id in clients else ""}
                                for p in projects], key=lambda x: (x["client"].lower(), x["name"].lower())),
            "resources": [{"id": r.id, "name": r.employee_name, "status": r.employment_status or "Active"} for r in resources],
            "roles": sorted({a.role_name for a in assigns if a.role_name}, key=str.lower),
            "designations": [{"id": d.id, "name": d.name} for d in db.scalars(select(Designation).order_by(Designation.name)).all()],
            "departments": sorted({r.department for r in resources if r.department}, key=str.lower),
            "locations": sorted({r.location for r in resources if r.location}, key=str.lower),
            "allocation_statuses": list(R.STATUSES)}


@router.get("/{key}")
def get_report(key: str, f: R.Filters = Depends(filters), db: Session = Depends(get_db), user: User = Depends(require_reports)):
    _report_key(key)
    return R.run_report(db, user, key, f)


def describe_filters(db, f: R.Filters) -> str:
    def names(model, ids, attr):
        return ", ".join(getattr(db.get(model, i), attr, str(i)) for i in ids)
    parts = [f"Period {f.start:%d-%b-%Y} to {f.end:%d-%b-%Y} ({'monthly' if f.granularity == 'month' else 'weekly'})"]
    if f.client_ids: parts.append("Clients: " + names(Client, f.client_ids, "name"))
    if f.project_ids: parts.append("Projects: " + names(Project, f.project_ids, "name"))
    if f.resource_ids: parts.append("Resources: " + names(Resource, f.resource_ids, "employee_name"))
    if f.roles: parts.append("Roles: " + ", ".join(f.roles))
    if f.designation_ids: parts.append("Designations: " + names(Designation, f.designation_ids, "name"))
    if f.departments: parts.append("Departments: " + ", ".join(f.departments))
    if f.locations: parts.append("Locations: " + ", ".join(f.locations))
    if f.billable != "All": parts.append(f"Billable: {f.billable}")
    parts.append(f"Assignments: {f.assignment_status}")
    parts.append("Employees: " + {"Current": "Active & On Notice", "Separated": "Separated", "All": "All"}[f.employment])
    if f.allocation_status: parts.append("Allocation status: " + ", ".join(f.allocation_status))
    if f.group_by != "none": parts.append(f"Split by {f.group_by}")
    return " | ".join(parts)


@router.get("/{key}/export")
def export_report(key: str, format: Literal["xlsx", "csv"] = "xlsx", f: R.Filters = Depends(filters),
                  db: Session = Depends(get_db), user: User = Depends(require_reports)):
    meta = _report_key(key)
    rep = R.run_report(db, user, key, f)
    filt = describe_filters(db, f)
    now = datetime.now()
    header = [rep["description"], "Filters: " + filt,
              f"Generated by {user.email} on {now:%d-%b-%Y %H:%M} · Data as of {now:%d-%b-%Y} · Current week {rules.current_week():%d-%b-%Y}"
              + (" · Limited to your project portfolio" if rep["scoped"] else "")] + rep.get("notes", [])
    body = to_xlsx(rep, header) if format == "xlsx" else to_csv(rep)
    rows = sum(1 for _ in _walk(rep["rows"]))
    db.add(AuditLog(actor_user_id=user.id, entity_type="report", entity_id=key, action="export",
                    after_json=json.dumps({"report": f"{meta['code']} {meta['title']}", "format": format, "filters": filt, "rows": rows,
                                           "context": {"name": f"{meta['code']} {meta['title']} ({format.upper()})"}}),
                    created_at=datetime.now(timezone.utc)))
    db.commit()
    fname = f"Resource360-{re.sub(r'[^A-Za-z0-9]+', '-', meta['title']).strip('-')}-{date.today():%Y-%m-%d}.{format}"
    mt = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if format == "xlsx" else "text/csv; charset=utf-8"
    return Response(content=body, media_type=mt, headers={"Content-Disposition": f'attachment; filename="{fname}"',
                                                           "Access-Control-Expose-Headers": "Content-Disposition"})


def _walk(rows):
    for r in rows:
        yield r
        yield from _walk(r.get("children") or [])
