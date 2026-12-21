"""Project Allocation Planner + Resource Assignment Management API.

Client -> Project -> Resource -> Weekly Hours. Every allocation write goes through apply_changes(), which validates
all cells first (all-or-nothing) using app/services/allocation_rules.py. Assignment-level writes (create, update,
release) are single transactions with optimistic concurrency (assignment.version) and one audit record each.
Assignments are never physically deleted: release/cancel is a lifecycle status.
"""
import json
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from app.db import get_db
from app.models import (Client, Project, Resource, ResourceProjectAssignment, ContractualAllocationCommitment,
                        WeeklyPlannedAllocation, WeeklyActualHours, User, AuditLog, UserPortfolioAccess)
from app.core.security import current_user, is_view_only, ALLOCATION_EDIT_ROLES, ORG_WIDE_EDIT_ROLES, AUDIT_VIEW_ROLES
from app.services import allocation_rules as rules
from app.services import planning_horizon as horizon

router = APIRouter(prefix="/api")
WPA = WeeklyPlannedAllocation
RPA = ResourceProjectAssignment
CAC = ContractualAllocationCommitment
MAX_RANGE_WEEKS = 104
AUDIT_ENTITY = "resource_project_assignment"
Billing = Literal["Billable", "Non-Billable"]


# ---------- permissions ----------
def _dm_scopes(db: Session, user: User):
    return db.scalars(select(UserPortfolioAccess).where(UserPortfolioAccess.user_id == user.id)).all()


def can_edit_role(user: User) -> bool:
    return user.role.name in ALLOCATION_EDIT_ROLES and not is_view_only(user)


def can_edit_project(user: User, project: Project, scopes) -> bool:
    if is_view_only(user):
        return False
    if user.role.name in ORG_WIDE_EDIT_ROLES:
        return True
    if user.role.name != "Delivery Manager":
        return False
    return any((s.project_id is not None and s.project_id == project.id) or
               (s.client_id is not None and s.client_id == project.client_id) for s in scopes)


def require_edit(db: Session, user: User, project: Project):
    if not can_edit_role(user):
        raise HTTPException(403, "Only Super Administrators, Delivery Managers and Resource Managers may modify allocations")
    if not can_edit_project(user, project, _dm_scopes(db, user)):
        raise HTTPException(403, "Delivery Manager has no allocation access to this project portfolio")


def past_allowed(user: User, override_past: bool) -> bool:
    if override_past and user.role.name not in ORG_WIDE_EDIT_ROLES:
        raise HTTPException(403, "Only Resource Managers and Super Administrators can unlock and edit past weeks")
    return override_past


def get_assignment(db: Session, assignment_id: int) -> RPA:
    a = db.get(RPA, assignment_id)
    if not a:
        raise HTTPException(404, "Assignment not found")
    return a


def check_version(a: RPA, version: int | None):
    if version is None or version != a.version:
        raise HTTPException(409, f"This assignment was changed by someone else (now version {a.version}). Reload it and try again.")


def require_active(a: RPA):
    if (a.lifecycle_status or "Active") != "Active":
        raise HTTPException(422, f"Assignment is {a.lifecycle_status} and can no longer be changed")


def duplicate_check(db: Session, resource_id: int, project_id: int, role: str, exclude_id: int | None = None):
    q = select(RPA).where(RPA.resource_id == resource_id, RPA.project_id == project_id, RPA.role_name == role, RPA.lifecycle_status == "Active")
    if exclude_id:
        q = q.where(RPA.id != exclude_id)
    dup = db.scalar(q)
    if dup:
        r, p = db.get(Resource, resource_id), db.get(Project, project_id)
        raise HTTPException(409, f"Duplicate assignment: {r.employee_name} already has an active assignment on {p.name} as {role} (assignment #{dup.id})")


def overlap_conflicts(db: Session, resource_id: int, project_id: int, start: date | None, end: date | None, exclude_id: int | None = None):
    """Other assignments of the same employee on the same project whose period overlaps [start, end] (PRD 5.4 / AC13)."""
    out = []
    for x in db.scalars(select(RPA).where(RPA.resource_id == resource_id, RPA.project_id == project_id)).all():
        if x.id == exclude_id:
            continue
        on_project = (x.lifecycle_status or "Active") == "Active" or (
            x.lifecycle_status == "Released" and x.release_date is not None and x.release_date > (start or rules.today()))
        if on_project and rules.ranges_overlap(start, end, x.start_date, x.end_date):
            out.append({"id": x.id, "role": x.role_name, "start_date": _iso(x.start_date), "end_date": _iso(x.end_date), "status": x.lifecycle_status})
    return out


def require_no_overlap(conflicts, confirmed: bool):
    if conflicts and not confirmed:
        desc = "; ".join(f"#{c['id']} {c['role'] or 'no role'} ({c['start_date'] or 'no start'} – {c['end_date'] or 'open'})" for c in conflicts)
        raise HTTPException(409, {"code": "overlap", "conflicts": conflicts,
                                  "message": f"This employee already has an overlapping assignment on this project: {desc}. "
                                             "Confirm to keep both (for example, a second role).",
                                  "errors": [{"error": f"Overlaps assignment #{c['id']} ({c['role'] or 'no role'})"} for c in conflicts]})


def effective_status(a: RPA, d: date) -> str:
    return "Active" if rules.active_on(a, d) else (a.lifecycle_status or "Active")


def status_matches(a: RPA, status: str, d: date) -> bool:
    return status == "All" or effective_status(a, d) == status


def mondays(frm: date, to: date) -> list[date]:
    first, last = rules.week_start_of(frm), rules.week_start_of(to)
    if last < first:
        raise HTTPException(422, "The end week must be on or after the start week")
    n = (last - first).days // 7 + 1
    if n > MAX_RANGE_WEEKS:
        raise HTTPException(422, f"A range can cover at most {MAX_RANGE_WEEKS} weeks")
    return [first + timedelta(days=7 * i) for i in range(n)]


def horizon_weeks(frm: date, to: date) -> list[date]:
    """Weeks of [frm, to] that fall inside the planning horizon (assignment dates themselves are never changed)."""
    lo, hi = max(rules.week_start_of(frm), horizon.first_week()), min(rules.week_start_of(to), horizon.last_week())
    return mondays(lo, hi) if lo <= hi else []


def _now():
    return datetime.now(timezone.utc)


def _iso(v):
    return v.isoformat() if isinstance(v, (date, datetime)) else v


def write_audit(db, user, a, action, before, after, effective_date=None, reason=None):
    # Snapshot of client / project / resource so the audit record stays self-describing (PRD 9).
    p = db.get(Project, a.project_id)
    c = db.get(Client, p.client_id) if p else None
    r = db.get(Resource, a.resource_id)
    context = {"assignment_id": a.id, "client": c.name if c else None, "project": p.name if p else None,
               "resource": r.employee_name if r else None, "role": a.role_name}
    after = {**(after or {}), "context": context}
    db.add(AuditLog(actor_user_id=user.id, entity_type=AUDIT_ENTITY, entity_id=str(a.id), action=action,
                    before_json=json.dumps(before, default=_iso) if before is not None else None,
                    after_json=json.dumps(after, default=_iso),
                    effective_date=effective_date, reason=reason))


def bump(a: RPA):
    a.version = (a.version or 1) + 1
    a.updated_at = _now()


# ---------- shared write path for weekly hours ----------
def apply_changes(db: Session, user: User, a: RPA, changes: list[tuple[date, float]], *, allow_past: bool,
                  operation: str, extra: dict | None = None, audit: bool = True) -> dict:
    project = db.get(Project, a.project_id)
    errors = [{"week": wk.isoformat(), "error": e}
              for wk, h in changes for e in rules.cell_errors(project, wk, h, allow_past=allow_past, assignment=a)]
    if errors:
        raise HTTPException(422, {"message": f"{len(errors)} validation error(s) - nothing was saved", "errors": errors})
    weeks = [wk for wk, _ in changes]
    existing = {r.week_start: r for r in db.scalars(select(WPA).where(WPA.assignment_id == a.id, WPA.week_start.in_(weeks))).all()} if weeks else {}
    before, after = [], []
    for wk, h in changes:
        row = existing.get(wk)
        old = row.hours if row else 0
        if abs(old - h) < 1e-9:
            continue
        if h == 0:
            db.delete(row)  # zero hours = no allocation row; history is kept in the audit log
        elif row:
            row.hours = h
        else:
            db.add(WPA(assignment_id=a.id, week_start=wk, hours=h))
        before.append({"week": wk.isoformat(), "hours": old})
        after.append({"week": wk.isoformat(), "hours": h})
    db.flush()
    warnings = []
    if weeks:
        resource = db.get(Resource, a.resource_id)
        capacity = resource.weekly_capacity_hours or 40
        commitments = db.scalars(select(CAC).where(CAC.assignment_id == a.id)).all()
        totals = dict(db.execute(select(WPA.week_start, func.sum(WPA.hours)).join(RPA, RPA.id == WPA.assignment_id)
                                 .where(RPA.resource_id == a.resource_id, WPA.week_start.in_(weeks)).group_by(WPA.week_start)).all())
        win_start, win_end = rules.effective_window(a, project)
        for wk, h in changes:
            warnings += rules.cell_warnings(wk, h, totals.get(wk, 0) or 0, capacity, rules.commitment_for_week(commitments, wk),
                                            start=win_start, end=win_end)
    if audit and (after or extra):
        write_audit(db, user, a, operation, {"weeks": before, **({"override_past": True} if allow_past else {})},
                    {"weeks": after, **(extra or {})})
    return {"changed": len(after), "warnings": warnings, "before": before, "after": after}


# ---------- serialization ----------
def commitments_view(cs, cw, first):
    cur = rules.commitment_for_week(cs, max(cw, first))
    if cur is None and cs:  # nothing covers the view: show the latest dated one
        cur = sorted(cs, key=lambda c: c.effective_from or date.min)[-1]
    return (cur.commitment_pct if cur else None,
            [{"id": c.id, "pct": c.commitment_pct, "from": c.effective_from, "to": c.effective_to}
             for c in sorted(cs, key=lambda c: c.effective_from or date.min)])


def assignment_fields(a: RPA, r: Resource, p: Project, c: Client | None):
    today = rules.today()
    return {"id": a.id, "version": a.version, "lifecycle_status": a.lifecycle_status or "Active",
            "effective_status": effective_status(a, today),
            "release_scheduled": a.lifecycle_status == "Released" and a.release_date is not None and a.release_date > today,
            "project_accepts_assignments": rules.project_assignment_error(p, c) is None,
            "client_id": p.client_id, "client": c.name if c else None,
            "project_id": p.id, "project": p.name, "project_status": p.status, "project_start": p.start_date, "project_end": p.end_date,
            "resource_id": r.id, "resource": r.employee_name, "role": a.role_name, "billable": a.billable_classification,
            "source_status": a.assignment_status, "start_date": a.start_date, "end_date": a.end_date, "comments": a.comments,
            "release_date": a.release_date, "release_reason": a.release_reason, "capacity": r.weekly_capacity_hours or 40}


def status_filter(status: str):
    """'Active' = currently assigned (includes releases scheduled for a future date); 'Released' = release in effect."""
    if status not in ("Active", "Released", "Cancelled", "All"):
        raise HTTPException(422, "status must be Active, Released, Cancelled or All")
    return status


# ---------- read model: planner grid ----------
@router.get('/planner')
def planner(start: date, weeks: int = Query(12, ge=1, le=26), status: str = "Active",
            db: Session = Depends(get_db), user: User = Depends(current_user)):
    only = status_filter(status)
    week_list = horizon.window(start, weeks)  # kept inside the planning horizon
    first, weeks = week_list[0], len(week_list)
    idx = {w: i for i, w in enumerate(week_list)}
    cw = rules.current_week()
    edit_role = can_edit_role(user)
    scopes = _dm_scopes(db, user) if user.role.name == "Delivery Manager" else []

    resources = {r.id: r for r in db.scalars(select(Resource)).all()}
    assignments = db.scalars(select(RPA)).all()
    commitments = {}
    for c in db.scalars(select(CAC)).all():
        commitments.setdefault(c.assignment_id, []).append(c)
    window = {(p.assignment_id, p.week_start): p.hours for p in
              db.scalars(select(WPA).where(WPA.week_start >= week_list[0], WPA.week_start <= week_list[-1])).all()}
    lifetime = dict(db.execute(select(WPA.assignment_id, func.sum(WPA.hours)).group_by(WPA.assignment_id)).all())

    person_totals = {}   # aggregate across ALL assignments (any status) = what the heat map shows
    by_project = {}
    for a in assignments:
        row = person_totals.setdefault(a.resource_id, [0.0] * weeks)
        for w, i in idx.items():
            row[i] += window.get((a.id, w), 0)
        if status_matches(a, only, rules.today()):
            by_project.setdefault(a.project_id, []).append(a)

    clients_out = []
    projects_by_client = {}
    for p in db.scalars(select(Project).order_by(Project.name)).all():
        projects_by_client.setdefault(p.client_id, []).append(p)
    for c in db.scalars(select(Client).order_by(Client.name)).all():
        c_weekly = [0.0] * weeks
        p_out = []
        for p in projects_by_client.get(c.id, []):
            p_weekly = [0.0] * weeks
            a_out = []
            for a in sorted(by_project.get(p.id, []), key=lambda x: resources[x.resource_id].employee_name.lower()):
                hrs = [window.get((a.id, w), 0) for w in week_list]
                for i, h in enumerate(hrs):
                    p_weekly[i] += h
                pct, all_c = commitments_view(commitments.get(a.id, []), cw, first)
                r = resources[a.resource_id]
                a_out.append({**assignment_fields(a, r, p, c), "commitment_pct": pct, "commitments": all_c,
                              "hours": hrs, "window_total": sum(hrs), "lifetime_total": lifetime.get(a.id, 0) or 0})
            for i, h in enumerate(p_weekly):
                c_weekly[i] += h
            p_out.append({"id": p.id, "name": p.name, "status": p.status, "start_date": p.start_date, "end_date": p.end_date,
                          "closed": rules.is_project_closed(p), "accepts_assignments": rules.project_assignment_error(p, c) is None,
                          "can_edit": edit_role and can_edit_project(user, p, scopes),
                          "weekly": p_weekly, "window_total": sum(p_weekly),
                          "lifetime_total": sum(x["lifetime_total"] for x in a_out), "assignments": a_out})
        clients_out.append({"id": c.id, "name": c.name, "weekly": c_weekly, "window_total": sum(c_weekly), "projects": p_out})
    return {"start": first, "weeks": week_list, "current_week": cw, "role": user.role.name, "status": status,
            "can_edit_role": edit_role, "view_only": is_view_only(user), "can_override_past": user.role.name in ORG_WIDE_EDIT_ROLES and not is_view_only(user),
            "can_view_audit": user.role.name in AUDIT_VIEW_ROLES,
            "release_reasons": rules.RELEASE_REASONS,
            "person_week_totals": person_totals, "clients": clients_out}


# ---------- read model: assignment list (search / filter / sort / paginate) ----------
SORT_KEYS = {
    "client": lambda x: (x["client"] or "").lower(), "project": lambda x: x["project"].lower(),
    "project_status": lambda x: x["project_status"] or "", "resource": lambda x: x["resource"].lower(),
    "role": lambda x: (x["role"] or "").lower(), "billable": lambda x: x["billable"] or "",
    "commitment": lambda x: -1 if x["commitment_pct"] is None else x["commitment_pct"],
    "total": lambda x: x["lifetime_total"], "window_total": lambda x: x["window_total"],
    "start_date": lambda x: x["start_date"] or date.min, "end_date": lambda x: x["end_date"] or date.min,
    "project_start": lambda x: x["project_start"] or date.min, "project_end": lambda x: x["project_end"] or date.min,
    "status": lambda x: x["lifecycle_status"],
}


@router.get('/assignments')
def list_assignments(start: date | None = None, weeks: int = Query(12, ge=1, le=26), q: str = "",
                     client_id: int | None = None, project_id: int | None = None, resource_id: int | None = None,
                     status: str = "Active", billable: str | None = None, only_with_hours: bool = False,
                     project_status: str | None = None, role: str | None = None,
                     sort: str = "client", order: Literal["asc", "desc"] = "asc",
                     page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
                     db: Session = Depends(get_db), user: User = Depends(current_user)):
    only = status_filter(status)
    if sort not in SORT_KEYS:
        raise HTTPException(422, f"sort must be one of {sorted(SORT_KEYS)}")
    cw = rules.current_week()
    week_list = horizon.window(start or cw, weeks)  # kept inside the planning horizon
    first, weeks = week_list[0], len(week_list)
    edit_role = can_edit_role(user)
    scopes = _dm_scopes(db, user) if user.role.name == "Delivery Manager" else []
    query = select(RPA, Resource, Project, Client).join(Resource, Resource.id == RPA.resource_id) \
        .join(Project, Project.id == RPA.project_id).outerjoin(Client, Client.id == Project.client_id)
    if project_status == "Not set":
        query = query.where(Project.status.is_(None))
    elif project_status:
        query = query.where(Project.status == project_status)
    if role:
        query = query.where(RPA.role_name == role)
    if client_id:
        query = query.where(Project.client_id == client_id)
    if project_id:
        query = query.where(RPA.project_id == project_id)
    if resource_id:
        query = query.where(RPA.resource_id == resource_id)
    if billable == "Not set":
        query = query.where(RPA.billable_classification.is_(None))
    elif billable:
        query = query.where(RPA.billable_classification == billable)
    today = rules.today()
    rows = [row for row in db.execute(query).all() if status_matches(row[0], only, today)]
    s = q.strip().lower()
    if s:
        rows = [row for row in rows if s in " ".join(filter(None, [row[3].name if row[3] else "", row[2].name, row[1].employee_name, row[0].role_name or ""])).lower()]
    ids = [row[0].id for row in rows]
    window, lifetime, commitments = {}, {}, {}
    if ids:
        window = {(p.assignment_id, p.week_start): p.hours for p in db.scalars(select(WPA).where(
            WPA.assignment_id.in_(ids), WPA.week_start >= week_list[0], WPA.week_start <= week_list[-1])).all()}
        lifetime = dict(db.execute(select(WPA.assignment_id, func.sum(WPA.hours)).where(WPA.assignment_id.in_(ids)).group_by(WPA.assignment_id)).all())
        for c in db.scalars(select(CAC).where(CAC.assignment_id.in_(ids))).all():
            commitments.setdefault(c.assignment_id, []).append(c)
    items = []
    for a, r, p, c in rows:
        hrs = [window.get((a.id, w), 0) for w in week_list]
        if only_with_hours and not any(hrs):
            continue
        pct, all_c = commitments_view(commitments.get(a.id, []), cw, first)
        project_ok = edit_role and can_edit_project(user, p, scopes)
        items.append({**assignment_fields(a, r, p, c), "commitment_pct": pct, "commitments": all_c, "hours": hrs,
                      "window_total": sum(hrs), "lifetime_total": lifetime.get(a.id, 0) or 0, "can_edit_project": project_ok,
                      "can_edit": project_ok and (a.lifecycle_status or "Active") == "Active"})
    items.sort(key=lambda x: (SORT_KEYS[sort](x), x["resource"].lower()), reverse=(order == "desc"))
    total = len(items)
    page_items = items[(page - 1) * page_size: page * page_size]
    # Each person's aggregate across ALL their assignments (any project/status) for the weeks shown.
    person_totals = {}
    rids = {x["resource_id"] for x in page_items}
    if rids:
        idx = {w: i for i, w in enumerate(week_list)}
        for rid, wk, hrs in db.execute(select(RPA.resource_id, WPA.week_start, func.sum(WPA.hours)).join(RPA, RPA.id == WPA.assignment_id)
                                       .where(RPA.resource_id.in_(rids), WPA.week_start >= week_list[0], WPA.week_start <= week_list[-1])
                                       .group_by(RPA.resource_id, WPA.week_start)).all():
            person_totals.setdefault(rid, [0.0] * weeks)[idx[wk]] = hrs
    return {"items": page_items, "total": total, "page": page, "page_size": page_size,
            "pages": max(1, -(-total // page_size)), "weeks": week_list, "current_week": cw, "role": user.role.name,
            "can_edit_role": edit_role, "view_only": is_view_only(user), "can_override_past": user.role.name in ORG_WIDE_EDIT_ROLES and not is_view_only(user),
            "can_view_audit": user.role.name in AUDIT_VIEW_ROLES,
            "person_week_totals": {rid: person_totals.get(rid, [0.0] * weeks) for rid in rids}}


@router.get('/assignment-roles')
def assignment_roles(db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Roles already used on assignments, for the 'select or configure' role picker (PRD 3.1)."""
    return sorted({r for r in db.scalars(select(RPA.role_name).distinct()).all() if r}, key=str.lower)


@router.get('/assignments/{assignment_id}')
def get_assignment_detail(assignment_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    a = get_assignment(db, assignment_id)
    r, p = db.get(Resource, a.resource_id), db.get(Project, a.project_id)
    c = db.get(Client, p.client_id)
    cw = rules.current_week()
    cs = db.scalars(select(CAC).where(CAC.assignment_id == a.id)).all()
    pct, all_c = commitments_view(cs, cw, cw)
    plans = db.scalars(select(WPA).where(WPA.assignment_id == a.id).order_by(WPA.week_start)).all()
    actual = db.scalars(select(WeeklyActualHours).where(WeeklyActualHours.assignment_id == a.id).order_by(WeeklyActualHours.week_start)).all()
    scopes = _dm_scopes(db, user) if user.role.name == "Delivery Manager" else []
    return {**assignment_fields(a, r, p, c), "commitment_pct": pct, "commitments": all_c,
            "allocations": [{"week_start": x.week_start, "hours": x.hours} for x in plans],
            "actual_hours": [{"week_start": x.week_start, "hours": x.hours} for x in actual],
            "lifetime_total": sum(x.hours for x in plans), "future_total": sum(x.hours for x in plans if x.week_start >= cw),
            "released_by_user_id": a.released_by_user_id, "released_at": a.released_at, "created_at": a.created_at, "updated_at": a.updated_at,
            "can_edit": can_edit_role(user) and can_edit_project(user, p, scopes) and (a.lifecycle_status or "Active") == "Active",
            "current_week": cw, "release_reasons": rules.RELEASE_REASONS}


def require_audit_view(user: User):
    if user.role.name not in AUDIT_VIEW_ROLES:
        raise HTTPException(403, "Your role does not have access to Audit History")


def audit_rows(db: Session, logs):
    """Audit entries enriched with assignment ID, client, project and resource (PRD 9)."""
    users = {u.id: u.email for u in db.scalars(select(User)).all()}
    ids = {int(l.entity_id) for l in logs if l.entity_type == AUDIT_ENTITY and l.entity_id.isdigit()}
    ctx = {}
    if ids:
        for a, r, p, c in db.execute(select(RPA, Resource, Project, Client).join(Resource, Resource.id == RPA.resource_id)
                                     .join(Project, Project.id == RPA.project_id).outerjoin(Client, Client.id == Project.client_id)
                                     .where(RPA.id.in_(ids))).all():
            ctx[str(a.id)] = {"client": c.name if c else None, "project": p.name, "resource": r.employee_name, "role": a.role_name}
    out = []
    for l in logs:
        after = json.loads(l.after_json) if l.after_json else None
        snap = (after or {}).get("context") or {}
        live = ctx.get(l.entity_id, {})
        out.append({"id": l.id, "entity_type": l.entity_type, "entity_id": l.entity_id,
                    "assignment_id": int(l.entity_id) if l.entity_type == AUDIT_ENTITY and l.entity_id.isdigit() else None,
                    "client": snap.get("client") or live.get("client"), "project": snap.get("project") or live.get("project"),
                    "resource": snap.get("resource") or live.get("resource"), "role": live.get("role") or snap.get("role"),
                    "code": snap.get("code"), "name": snap.get("name"),
                    "action": l.action, "changed_by": users.get(l.actor_user_id), "timestamp": l.created_at,
                    "effective_date": l.effective_date, "reason": l.reason,
                    "before": json.loads(l.before_json) if l.before_json else None, "after": after})
    return out


@router.get('/assignments/{assignment_id}/history')
@router.get('/assignments/{assignment_id}/audit')
def assignment_audit(assignment_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    require_audit_view(user)
    get_assignment(db, assignment_id)
    logs = db.scalars(select(AuditLog).where(AuditLog.entity_type == AUDIT_ENTITY, AuditLog.entity_id == str(assignment_id))
                      .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())).all()
    return audit_rows(db, logs)


@router.get('/audit')
def audit_history(q: str = "", action: str | None = None, from_date: date | None = None, to_date: date | None = None,
                  assignment_id: int | None = None,
                  entity: Literal["all", "assignment", "client", "project", "resource", "skill", "designation", "report"] = "all",
                  entity_id: int | None = None,
                  page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
                  db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Organization-wide Audit History for assignment, client and project changes (PRD 9, AC12)."""
    require_audit_view(user)
    types = {"assignment": [AUDIT_ENTITY], "client": ["client"], "project": ["project"], "resource": ["resource"],
             "skill": ["skill"], "designation": ["designation"], "report": ["report"]}.get(entity, [AUDIT_ENTITY, "client", "project", "resource", "skill", "designation", "report"])
    query = select(AuditLog).where(AuditLog.entity_type.in_(types))
    if entity_id is not None:
        query = query.where(AuditLog.entity_id == str(entity_id))
    if action:
        query = query.where(AuditLog.action == action)
    if assignment_id:
        query = query.where(AuditLog.entity_id == str(assignment_id))
    if from_date:
        query = query.where(AuditLog.created_at >= datetime.combine(from_date, datetime.min.time()))
    if to_date:
        query = query.where(AuditLog.created_at < datetime.combine(to_date + timedelta(days=1), datetime.min.time()))
    rows = audit_rows(db, db.scalars(query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())).all())
    s = q.strip().lower()
    if s:
        rows = [x for x in rows if s in " ".join(filter(None, [x["client"], x["project"], x["resource"], x["role"], x["changed_by"], x["reason"]])).lower()]
    total = len(rows)
    return {"items": rows[(page - 1) * page_size: page * page_size], "total": total, "page": page, "page_size": page_size,
            "pages": max(1, -(-total // page_size))}


@router.get('/assignments/{assignment_id}/allocations')
def assignment_allocations(assignment_id: int, from_week: date | None = None, to_week: date | None = None,
                           db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Weekly hours for one assignment plus the person's aggregate across all projects for the same weeks."""
    a = get_assignment(db, assignment_id)
    cw = rules.current_week()
    frm = horizon.clamp_week(from_week or cw)
    weeks = mondays(frm, horizon.clamp_week(to_week or frm + timedelta(weeks=11)))
    mine = dict(db.execute(select(WPA.week_start, WPA.hours).where(WPA.assignment_id == a.id, WPA.week_start.in_(weeks))).all())
    totals = dict(db.execute(select(WPA.week_start, func.sum(WPA.hours)).join(RPA, RPA.id == WPA.assignment_id)
                             .where(RPA.resource_id == a.resource_id, WPA.week_start.in_(weeks)).group_by(WPA.week_start)).all())
    cap = db.get(Resource, a.resource_id).weekly_capacity_hours or 40
    return {"assignment_id": a.id, "version": a.version, "capacity": cap,
            "weeks": [{"week_start": w, "hours": mine.get(w, 0), "person_total_hours": totals.get(w, 0) or 0,
                       "person_planned_pct": round((totals.get(w, 0) or 0) / cap * 100, 1),
                       "over_allocated": (totals.get(w, 0) or 0) > cap} for w in weeks]}


class WeekChange(BaseModel):
    week_start: date
    hours: float = Field(ge=0, le=rules.MAX_WEEK_HOURS)
    expected_hours: float | None = None


class WeeklyUpdate(BaseModel):
    changes: list[WeekChange] = Field(min_length=1, max_length=MAX_RANGE_WEEKS)
    override_past: bool = False


@router.put('/assignments/{assignment_id}/allocations')
def update_assignment_allocations(assignment_id: int, payload: WeeklyUpdate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    a = get_assignment(db, assignment_id)
    require_edit(db, user, db.get(Project, a.project_id))
    allow = past_allowed(user, payload.override_past)
    weeks = [c.week_start for c in payload.changes]
    if len(set(weeks)) != len(weeks):
        raise HTTPException(422, "Each week may appear only once")
    current = dict(db.execute(select(WPA.week_start, WPA.hours).where(WPA.assignment_id == a.id, WPA.week_start.in_(weeks))).all())
    stale = [{"week": c.week_start.isoformat(), "error": f"changed by someone else (now {current.get(c.week_start, 0):g}h)"}
             for c in payload.changes if c.expected_hours is not None and abs(current.get(c.week_start, 0) - c.expected_hours) > 1e-9]
    if stale:
        raise HTTPException(409, {"message": "Some weeks were changed by someone else - nothing was saved. Reload and try again.", "errors": stale})
    result = apply_changes(db, user, a, [(c.week_start, c.hours) for c in payload.changes], allow_past=allow, operation="weekly_update")
    db.commit()
    return {"status": "saved", "changed": result["changed"], "warnings": result["warnings"]}


# ---------- single-cell / bulk / copy (Allocation Planner grid) ----------
class AllocationUpdate(BaseModel):
    assignment_id: int
    week_start: date
    hours: float = Field(ge=0, le=rules.MAX_WEEK_HOURS)
    expected_hours: float | None = None   # optimistic-concurrency check: value the client last saw
    override_past: bool = False


@router.put('/allocations')
def upsert_allocation(payload: AllocationUpdate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    a = get_assignment(db, payload.assignment_id)
    require_edit(db, user, db.get(Project, a.project_id))
    allow = past_allowed(user, payload.override_past)
    if payload.expected_hours is not None:
        row = db.scalar(select(WPA).where(WPA.assignment_id == a.id, WPA.week_start == payload.week_start))
        now = row.hours if row else 0
        if abs(now - payload.expected_hours) > 1e-9:
            raise HTTPException(409, f"This week was changed by someone else (it is now {now:g}h). Reload to see the latest value.")
    result = apply_changes(db, user, a, [(payload.week_start, payload.hours)], allow_past=allow, operation="upsert")
    db.commit()
    return {"status": "saved", "assignment_id": a.id, "week_start": payload.week_start, "hours": payload.hours,
            "changed": result["changed"], "warnings": result["warnings"]}


class BulkUpdate(BaseModel):
    assignment_id: int
    from_week: date
    to_week: date
    hours: float = Field(ge=0, le=rules.MAX_WEEK_HOURS)   # hours for a FULL working week
    skip_existing: bool = False
    prorate: bool = True        # scale weeks the assignment / project only partly covers by working days
    override_past: bool = False


@router.post('/allocations/bulk')
def bulk_update(payload: BulkUpdate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    a = get_assignment(db, payload.assignment_id)
    require_edit(db, user, db.get(Project, a.project_id))
    allow = past_allowed(user, payload.override_past)
    weeks = mondays(payload.from_week, payload.to_week)
    skipped = 0
    if payload.skip_existing:
        filled = set(db.scalars(select(WPA.week_start).where(WPA.assignment_id == a.id, WPA.week_start.in_(weeks), WPA.hours > 0)).all())
        skipped = len(filled)
        weeks = [w for w in weeks if w not in filled]
    start, end = rules.effective_window(a, db.get(Project, a.project_id))
    changes = [(w, rules.hours_for_week(payload.hours, w, start, end) if payload.prorate else payload.hours) for w in weeks]
    prorated = sum(1 for (w, h) in changes if payload.prorate and h != payload.hours)
    result = apply_changes(db, user, a, changes, allow_past=allow, operation="bulk_set",
                           extra={"from_week": weeks[0].isoformat() if weeks else None, "hours": payload.hours,
                                  "skip_existing": payload.skip_existing, "prorated_weeks": prorated})
    db.commit()
    return {"status": "saved", "skipped": skipped, "changed": result["changed"], "prorated_weeks": prorated, "warnings": result["warnings"]}


class CopyPattern(BaseModel):
    source_assignment_id: int
    source_from: date
    source_to: date
    target_assignment_id: int | None = None
    target_from: date
    overwrite: bool = True
    override_past: bool = False


@router.post('/allocations/copy')
def copy_pattern(payload: CopyPattern, db: Session = Depends(get_db), user: User = Depends(current_user)):
    src = get_assignment(db, payload.source_assignment_id)
    tgt = get_assignment(db, payload.target_assignment_id or payload.source_assignment_id)
    require_edit(db, user, db.get(Project, tgt.project_id))
    allow = past_allowed(user, payload.override_past)
    src_weeks = mondays(payload.source_from, payload.source_to)
    t0 = rules.week_start_of(payload.target_from)
    tgt_weeks = [t0 + timedelta(days=7 * i) for i in range(len(src_weeks))]
    if src.id == tgt.id and set(src_weeks) & set(tgt_weeks):
        raise HTTPException(422, "The target weeks overlap the source weeks; choose a target start after the source range")
    src_hours = dict(db.execute(select(WPA.week_start, WPA.hours).where(WPA.assignment_id == src.id, WPA.week_start.in_(src_weeks))).all())
    changes = [(tw, src_hours.get(sw, 0)) for sw, tw in zip(src_weeks, tgt_weeks)]
    skipped = 0
    if not payload.overwrite:
        filled = set(db.scalars(select(WPA.week_start).where(WPA.assignment_id == tgt.id, WPA.week_start.in_(tgt_weeks), WPA.hours > 0)).all())
        skipped = len(filled)
        changes = [(w, h) for w, h in changes if w not in filled]
    result = apply_changes(db, user, tgt, changes, allow_past=allow, operation="copy_pattern",
                           extra={"source_assignment_id": src.id, "source_from": src_weeks[0].isoformat(),
                                  "source_to": src_weeks[-1].isoformat(), "target_from": t0.isoformat(), "overwrite": payload.overwrite})
    db.commit()
    return {"status": "saved", "skipped": skipped, "changed": result["changed"], "warnings": result["warnings"]}


# ---------- assignment lifecycle: create / update / release ----------
class NewAssignment(BaseModel):
    client_id: int | None = None
    project_id: int
    resource_id: int
    role_name: str = Field(min_length=1, max_length=150)
    billable_classification: Billing
    commitment_pct: float | None = Field(default=None, ge=0, le=100)
    start_date: date
    end_date: date
    weekly_hours: float | None = Field(default=None, ge=0, le=rules.MAX_WEEK_HOURS)
    comments: str | None = Field(default=None, max_length=2000)
    confirm_overlap: bool = False   # user confirmed an intentional overlapping assignment (e.g. second role)
    override_past: bool = False


@router.post('/assignments', status_code=201)
def create_assignment(payload: NewAssignment, db: Session = Depends(get_db), user: User = Depends(current_user)):
    project = db.get(Project, payload.project_id)
    if not project:
        raise HTTPException(404, "Project not found")
    if payload.client_id is not None and payload.client_id != project.client_id:
        raise HTTPException(422, "The selected project does not belong to the selected client")
    require_edit(db, user, project)
    allow = past_allowed(user, payload.override_past)
    project_err = rules.project_assignment_error(project, db.get(Client, project.client_id))
    if project_err:
        raise HTTPException(422, project_err)
    resource = db.get(Resource, payload.resource_id)
    if not resource:
        raise HTTPException(404, "Employee not found in Resource Master. Add the employee through Resource Master Management first.")
    status = getattr(resource, "employment_status", None) or "Active"
    if resource.active is False or status not in ("Active", "On Notice"):
        raise HTTPException(422, f"{resource.employee_name} is inactive in Resource Master ({status if status not in ('Active', 'On Notice') else 'Inactive'}) and cannot be assigned")
    errs = rules.assignment_date_errors(project, payload.start_date, payload.end_date)
    if errs:
        raise HTTPException(422, {"message": "; ".join(errs), "errors": [{"error": e} for e in errs]})
    role = payload.role_name.strip()
    duplicate_check(db, resource.id, project.id, role)
    require_no_overlap(overlap_conflicts(db, resource.id, project.id, payload.start_date, payload.end_date), payload.confirm_overlap)
    a = RPA(resource_id=resource.id, project_id=project.id, role_name=role, billable_classification=payload.billable_classification,
            assignment_status="Active", lifecycle_status="Active", start_date=payload.start_date, end_date=payload.end_date,
            comments=payload.comments, version=1, created_at=_now(), updated_at=_now())
    db.add(a)
    db.flush()
    db.add(CAC(assignment_id=a.id, commitment_pct=payload.commitment_pct, effective_from=payload.start_date))
    filled = {"weeks": []}
    skipped_past = 0
    # Full-week hours: as entered, or derived from the contractual % (capacity x commitment %).
    full = payload.weekly_hours if payload.weekly_hours is not None else (
        rules.full_week_hours(resource.weekly_capacity_hours or 40, payload.commitment_pct) if payload.commitment_pct is not None else None)
    prorated = 0
    if full:
        weeks = horizon_weeks(payload.start_date, payload.end_date)
        if not allow:
            skipped_past = sum(1 for w in weeks if w < rules.current_week())
            weeks = [w for w in weeks if w >= rules.current_week()]
        start, end = rules.effective_window(a, project)
        changes = [(w, rules.prorated_hours(full, w, start, end)) for w in weeks]
        prorated = sum(1 for w, h in changes if h != full)
        filled = apply_changes(db, user, a, [(w, h) for w, h in changes if h > 0], allow_past=allow, operation="create", audit=False)
    write_audit(db, user, a, "create", None,
                {**payload.model_dump(exclude={"override_past"}), "assignment_id": a.id, "weeks": filled.get("after", [])},
                effective_date=payload.start_date, reason=payload.comments)
    db.commit()
    return {"id": a.id, "version": a.version, "resource": resource.employee_name, "project": project.name, "role": role,
            "weeks_filled": len(filled.get("after", [])), "past_weeks_skipped": skipped_past, "full_week_hours": full,
            "prorated_weeks": prorated, "warnings": filled.get("warnings", [])}


def full_week_rate(rows, week, old_win, new_win, commitments, capacity):
    """The assignment's full-week hours, used to re-pro-rate a partial week after a date change:
    1) hours of the nearest week fully worked under both the old and new dates (the actual plan),
    2) otherwise capacity x the contractual % in effect for that week, 3) otherwise None (caller rescales by ratio)."""
    full = [x for x in rows if rules.working_days_in_week(x.week_start, *old_win) == rules.WORKING_DAYS_PER_WEEK
            and rules.working_days_in_week(x.week_start, *new_win) == rules.WORKING_DAYS_PER_WEEK]
    if full:
        return min(full, key=lambda x: abs((x.week_start - week).days)).hours
    c = rules.commitment_for_week(commitments, week)
    if c is not None and c.commitment_pct is not None:
        return rules.full_week_hours(capacity, c.commitment_pct)
    return None


class AssignmentUpdate(BaseModel):
    version: int
    role_name: str | None = Field(default=None, min_length=1, max_length=150)
    billable_classification: Billing | None = None
    commitment_pct: float | None = Field(default=None, ge=0, le=100)
    commitment_effective_from: date | None = None
    start_date: date | None = None
    end_date: date | None = None
    weekly_hours: float | None = Field(default=None, ge=0, le=rules.MAX_WEEK_HOURS)
    weekly_effective_from: date | None = None
    comments: str | None = Field(default=None, max_length=2000)
    reason: str | None = Field(default=None, max_length=500)
    # When commitment_pct is sent, recalculate weekly hours from its effective date (capacity x % x working days / 5).
    # Also works when the % is unchanged, to re-apply it to the weekly hours.
    recalculate_hours: bool = True
    confirm_overlap: bool = False
    override_past: bool = False


@router.put('/assignments/{assignment_id}')
def update_assignment(assignment_id: int, payload: AssignmentUpdate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    a = get_assignment(db, assignment_id)
    project = db.get(Project, a.project_id)
    require_edit(db, user, project)
    require_active(a)
    allow = past_allowed(user, payload.override_past)
    check_version(a, payload.version)
    sent = payload.model_fields_set
    cw = rules.current_week()
    before, after = {}, {}
    effective = None

    if "role_name" in sent and payload.role_name and payload.role_name.strip() != a.role_name:
        role = payload.role_name.strip()
        duplicate_check(db, a.resource_id, a.project_id, role, exclude_id=a.id)
        before["role"], after["role"] = a.role_name, role
        a.role_name = role
    if "billable_classification" in sent and payload.billable_classification != a.billable_classification:
        before["billable"], after["billable"] = a.billable_classification, payload.billable_classification
        a.billable_classification = payload.billable_classification
    if "comments" in sent and payload.comments != a.comments:
        before["comments"], after["comments"] = a.comments, payload.comments
        a.comments = payload.comments

    week_changes: dict[date, float] = {}
    date_warnings: list[str] = []
    if "start_date" in sent or "end_date" in sent:
        new_start = payload.start_date if "start_date" in sent else a.start_date
        new_end = payload.end_date if "end_date" in sent else a.end_date
        errs = rules.assignment_date_errors(project, new_start, new_end)
        if errs:
            raise HTTPException(422, {"message": "; ".join(errs), "errors": [{"error": e} for e in errs]})
        if (new_start, new_end) != (a.start_date, a.end_date):
            require_no_overlap(overlap_conflicts(db, a.resource_id, a.project_id, new_start, new_end, exclude_id=a.id), payload.confirm_overlap)
            # Hours outside the new dates are cleared - but only future weeks; history is never rewritten.
            outside = db.scalars(select(WPA).where(WPA.assignment_id == a.id, WPA.hours > 0)).all()
            outside = [x for x in outside if (new_start and x.week_start + timedelta(days=6) < new_start) or (new_end and x.week_start > new_end)]
            past = [x for x in outside if x.week_start < cw]
            if past and not allow:
                raise HTTPException(422, {"message": "The new dates would exclude past weeks that already have hours; historical allocations are preserved",
                                          "errors": [{"week": x.week_start.isoformat(), "error": f"{x.hours:g}h already planned"} for x in past]})
            for x in outside:
                week_changes[x.week_start] = 0
            # Weeks whose working-day coverage changes (new first / last week) are re-pro-rated at the same full-week
            # rate. Past weeks only with the past-week override; otherwise they are reported and left unchanged.
            old_win = rules.effective_window(a, project)
            new_win = rules.effective_window(type("W", (), {"start_date": new_start, "end_date": new_end})(), project)
            outside_weeks = {x.week_start for x in outside}
            rows = [x for x in db.scalars(select(WPA).where(WPA.assignment_id == a.id, WPA.hours > 0)).all() if x.week_start not in outside_weeks]
            commitments = db.scalars(select(CAC).where(CAC.assignment_id == a.id)).all()
            capacity = db.get(Resource, a.resource_id).weekly_capacity_hours or 40
            for x in rows:
                if rules.working_days_in_week(x.week_start, *old_win) == rules.working_days_in_week(x.week_start, *new_win):
                    continue
                rate = full_week_rate(rows, x.week_start, old_win, new_win, commitments, capacity)
                new_h = rules.prorated_hours(rate, x.week_start, *new_win) if rate is not None else \
                    rules.rescale_for_dates(x.hours, x.week_start, *old_win, *new_win)
                if new_h is None or abs(new_h - x.hours) < 1e-9:
                    continue
                if x.week_start < cw and not allow:
                    date_warnings.append(f"Week of {x.week_start.isoformat()} is a past week: kept at {x.hours:g}h "
                                         f"(would be {new_h:g}h for the new dates). Unlock past weeks to recalculate it.")
                else:
                    week_changes[x.week_start] = new_h
            # Weeks newly covered by the new dates (end date extended / start date moved earlier) and not yet planned
            # are filled at the assignment's full-week rate, pro-rated by working days.
            if new_win[0] and new_win[1]:
                planned = {x.week_start for x in rows}
                for w in horizon_weeks(new_win[0], new_win[1]):
                    if w in planned or w in week_changes or rules.working_days_in_week(w, *old_win) > 0 \
                            or rules.working_days_in_week(w, *new_win) == 0:
                        continue
                    rate = full_week_rate(rows, w, old_win, new_win, commitments, capacity)
                    if rate is None:
                        date_warnings.append(f"Week of {w.isoformat()} was added by the new dates but has no Allocation % "
                                             "or planned week to derive hours from; enter its hours manually.")
                        continue
                    new_h = rules.prorated_hours(rate, w, *new_win)
                    if not new_h:
                        continue
                    if w < cw and not allow:
                        date_warnings.append(f"Week of {w.isoformat()} is a past week: not filled (would be {new_h:g}h "
                                             "for the new dates). Unlock past weeks to fill it.")
                    else:
                        week_changes[w] = new_h
            before["dates"], after["dates"] = {"start": a.start_date, "end": a.end_date}, {"start": new_start, "end": new_end}
            a.start_date, a.end_date = new_start, new_end

    if "commitment_pct" in sent:
        eff = payload.commitment_effective_from or cw
        if eff < cw and not allow:
            raise HTTPException(422, "A contractual allocation change cannot take effect in a past week")
        cs = db.scalars(select(CAC).where(CAC.assignment_id == a.id)).all()
        current = rules.commitment_for_week(cs, rules.week_start_of(eff))
        if not current or current.commitment_pct != payload.commitment_pct or (current.effective_from or date.min) > eff:
            for c in cs:
                if c.effective_from is not None and c.effective_from >= eff:
                    db.delete(c)                       # superseded future-dated commitment
                elif c.effective_to is None or c.effective_to >= eff:
                    c.effective_to = eff - timedelta(days=1)   # close the commitment in effect
            db.add(CAC(assignment_id=a.id, commitment_pct=payload.commitment_pct, effective_from=eff))
            before["commitment"] = {"pct": current.commitment_pct if current else None}
            after["commitment"] = {"pct": payload.commitment_pct, "effective_from": eff}
            effective = eff
        # Weekly hours follow the contractual %: recalculate from the effective date to the end of the assignment
        # (per working day, so mid-week changes and partial first/last weeks are pro-rated). Explicit weekly hours
        # entered in the same request (below) still take precedence.
        if payload.recalculate_hours and payload.commitment_pct is not None:
            db.flush()
            cs = db.scalars(select(CAC).where(CAC.assignment_id == a.id)).all()
            win_start, win_end = rules.effective_window(a, project)
            last = win_end or db.scalar(select(func.max(WPA.week_start)).where(WPA.assignment_id == a.id))
            if last is None:
                date_warnings.append("Weekly hours were not recalculated: set an assignment end date first")
            else:
                capacity = db.get(Resource, a.resource_id).weekly_capacity_hours or 40
                recalculated = 0
                for w in horizon_weeks(rules.week_start_of(eff), last):
                    h = rules.commitment_hours_for_week(w, win_start, win_end, cs, capacity)
                    if h is not None:
                        week_changes[w] = h
                        recalculated += 1
                if not recalculated:
                    date_warnings.append(f"Weekly hours were not recalculated: the assignment ends ({win_end.isoformat() if win_end else last.isoformat()}) "
                                         f"before the Allocation % effective date ({eff.isoformat()}). To correct past weeks, unlock past weeks "
                                         "and set the effective date to the assignment start.")
                after["hours_recalculated_from"] = {"from": eff, "weeks": recalculated}
                effective = effective or eff

    if payload.weekly_hours is not None:
        wf = rules.week_start_of(payload.weekly_effective_from or cw)
        if wf < cw and not allow:
            raise HTTPException(422, "Weekly hours can only be changed from the current week onward (past weeks are locked)")
        if not a.end_date:
            raise HTTPException(422, "Set an assignment end date before applying weekly hours to future weeks")
        start, end = rules.effective_window(a, project)
        for w in horizon_weeks(wf, a.end_date):
            week_changes[w] = rules.hours_for_week(payload.weekly_hours, w, start, end)   # partial last/first week pro-rated
        after["weekly_hours"] = {"hours": payload.weekly_hours, "from_week": wf, "to": a.end_date}
        effective = effective or wf

    result = apply_changes(db, user, a, sorted(week_changes.items()), allow_past=allow, operation="update", audit=False) \
        if week_changes else {"before": [], "after": [], "warnings": []}
    if result["after"]:
        before["weeks"], after["weeks"] = result["before"], result["after"]
    if not before and not after:
        return {"status": "unchanged", "id": a.id, "version": a.version, "warnings": []}
    bump(a)
    write_audit(db, user, a, "update", before, after, effective_date=effective, reason=payload.reason or payload.comments)
    db.commit()
    return {"status": "saved", "id": a.id, "version": a.version, "weeks_changed": len(result["after"]),
            "warnings": date_warnings + result["warnings"]}


class Release(BaseModel):
    version: int
    effective_date: date                      # first day the person is no longer on the assignment
    reason: str = Field(min_length=1, max_length=120)
    comments: str | None = Field(default=None, max_length=2000)
    override_past: bool = False


@router.post('/assignments/{assignment_id}/release')
def release_assignment(assignment_id: int, payload: Release, db: Session = Depends(get_db), user: User = Depends(current_user)):
    a = get_assignment(db, assignment_id)
    require_edit(db, user, db.get(Project, a.project_id))
    require_active(a)
    allow = past_allowed(user, payload.override_past)
    check_version(a, payload.version)
    eff = payload.effective_date
    if rules.week_start_of(eff) < rules.current_week() and not allow:
        raise HTTPException(422, "The release date cannot be in a past week (past weeks are locked)")
    result = release_core(db, user, a, eff, payload.reason, payload.comments, allow)
    db.commit()
    return {**result, "id": a.id, "version": a.version}


def release_core(db: Session, user: User, a: RPA, eff: date, reason: str, comments: str | None, allow: bool) -> dict:
    """Release one assignment from `eff` (no commit; caller owns the transaction). Weeks starting on/after the
    release date are released; the week containing it and all history are kept. Also used by Project Close, where an
    assignment whose release is already scheduled later than the closure date is brought forward."""
    rows = db.scalars(select(WPA).where(WPA.assignment_id == a.id, WPA.week_start >= eff)).all()
    released_hours = sum(r.hours for r in rows)
    kept = db.scalar(select(func.count()).select_from(WPA).where(WPA.assignment_id == a.id, WPA.week_start < eff, WPA.hours > 0)) or 0
    if (a.lifecycle_status or "Active") == "Active":
        started = kept > 0 or (a.start_date is not None and a.start_date < eff)
        new_status = "Released" if started else "Cancelled"
    else:
        new_status = a.lifecycle_status          # scheduled release moved earlier
    before = {"lifecycle_status": a.lifecycle_status, "end_date": a.end_date, "release_date": a.release_date}
    result = apply_changes(db, user, a, [(r.week_start, 0) for r in rows], allow_past=allow, operation="release", audit=False)
    if a.end_date is None or a.end_date >= eff:
        if a.start_date is None or eff - timedelta(days=1) >= a.start_date:
            a.end_date = eff - timedelta(days=1)
    a.lifecycle_status = new_status
    a.release_date, a.release_reason, a.released_by_user_id, a.released_at = eff, reason, user.id, _now()
    if comments:
        a.comments = (a.comments + "\n" if a.comments else "") + f"[{new_status} {eff.isoformat()}] {comments}"
    bump(a)
    write_audit(db, user, a, "release", {**before, "weeks": result["before"]},
                {"lifecycle_status": new_status, "end_date": a.end_date, "release_reason": reason, "weeks": result["after"]},
                effective_date=eff, reason=reason + (f": {comments}" if comments else ""))
    return {"status": new_status, "released_weeks": result["changed"], "released_hours": released_hours, "historical_weeks_kept": kept}
