"""Client and Project Management: Create, Edit, Close (lifecycle).

CLOSE IS NOT DELETE. Closing a client or project only changes its lifecycle status and records closure details;
no endpoint in this module issues a database DELETE, and no Delete capability exists for clients or projects.
Project closure releases active assignments through the existing assignment-release workflow (release_core) inside
the same transaction, so a failure leaves the previous consistent state.
"""
import json
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from app.db import get_db
from app.models import (Client, Project, Resource, ResourceProjectAssignment as RPA, WeeklyPlannedAllocation as WPA,
                        User, AuditLog, UserPortfolioAccess, Role)
from app.core.security import current_user, is_view_only, MASTER_DATA_ADMIN_ROLES
from app.services import allocation_rules as rules
from app.api.planner import release_core, past_allowed, _iso

router = APIRouter(prefix="/api")

PROJECT_TYPES = ("Fixed Price", "Time & Material", "Managed Services", "Staff Augmentation", "Support", "Internal", "Other")
PROJECT_STATUSES = ("Planned", "Active", "On Hold", "Completed", "Closed", "Cancelled")
EDITABLE_PROJECT_STATUSES = ("Planned", "Active", "On Hold", "Completed", "Cancelled")   # Closed only via Close
TERMINAL_PROJECT = {"Closed", "Cancelled"}
NOT_OPEN_PROJECT = {"Closed", "Cancelled", "Completed", "Inactive"}       # projects that do not block client closure
# Allowed status changes through Edit (suggested lifecycle; 'Inactive' is the legacy imported value).
TRANSITIONS = {None: {"Planned", "Active", "On Hold", "Completed", "Cancelled"}, "Planned": {"Active", "Cancelled"},
               "Active": {"On Hold", "Completed"}, "On Hold": {"Active", "Completed"}, "Completed": set(),
               "Inactive": {"Active", "On Hold", "Completed"}}
CLOSE_REASONS = ("Engagement completed", "Contract ended", "Client request", "Merged into another client/project",
                 "Cancelled before start", "Data clean-up", "Other")
Billing = Literal["Billable", "Non-Billable"]


# ---------- helpers ----------
def _now():
    return datetime.now(timezone.utc)


def _scopes(db, user):
    return db.scalars(select(UserPortfolioAccess).where(UserPortfolioAccess.user_id == user.id)).all() \
        if user.role.name == "Delivery Manager" else []


def can_manage_client(user, client, scopes) -> bool:
    if is_view_only(user):
        return False
    if user.role.name in MASTER_DATA_ADMIN_ROLES:
        return True
    return user.role.name == "Delivery Manager" and any(s.client_id == client.id for s in scopes)


def can_manage_project(user, project, scopes) -> bool:
    if is_view_only(user):
        return False
    if user.role.name in MASTER_DATA_ADMIN_ROLES:
        return True
    return user.role.name == "Delivery Manager" and any(
        (s.project_id is not None and s.project_id == project.id) or (s.client_id is not None and s.client_id == project.client_id) for s in scopes)


def deny(msg="Your role is not permitted to perform this action"):
    raise HTTPException(403, msg)


def check_version(obj, version, label):
    if version is None or version != obj.version:
        raise HTTPException(409, f"This {label} was changed by someone else (now version {obj.version}). Reload it and try again.")


def bump(obj):
    obj.version = (obj.version or 1) + 1
    obj.updated_at = _now()


def audit(db, user, entity_type, obj, action, before, after, effective_date=None, reason=None, context=None):
    db.add(AuditLog(actor_user_id=user.id, entity_type=entity_type, entity_id=str(obj.id), action=action,
                    before_json=json.dumps(before, default=_iso) if before is not None else None,
                    after_json=json.dumps({**(after or {}), "context": context or {}}, default=_iso),
                    effective_date=effective_date, reason=reason))


def require_user(db, user_id, label):
    if user_id is None:
        return
    if not db.get(User, user_id):
        raise HTTPException(422, f"{label} must be an existing user")


def unique_code(db, model, code, exclude_id=None, label="code"):
    q = select(model).where(func.lower(model.code) == code.strip().lower())
    if exclude_id:
        q = q.where(model.id != exclude_id)
    hit = db.scalar(q)
    if hit:
        raise HTTPException(409, f"{label} '{code.strip()}' is already used by {hit.name}")


def dates_ok(start, end, label):
    if start and end and end < start:
        raise HTTPException(422, f"{label} end date cannot be earlier than its start date")


def users_map(db):
    return {u.id: u.email for u in db.scalars(select(User)).all()}


def active_assignments(db, project_ids, on: date):
    """Assignments still on the project on/after `on` (Active, or a release scheduled after `on`)."""
    if not project_ids:
        return []
    rows = db.scalars(select(RPA).where(RPA.project_id.in_(project_ids))).all()
    return [a for a in rows if (a.lifecycle_status or "Active") == "Active" or
            (a.lifecycle_status == "Released" and a.release_date is not None and a.release_date > on)]


CHANGE_FIELDS_CLIENT = ("name", "code", "description", "client_partner_user_id", "account_manager_user_id", "start_date", "end_date", "comments")
CHANGE_FIELDS_PROJECT = ("name", "code", "description", "project_manager_user_id", "delivery_manager_user_id", "project_type",
                         "billable_classification", "start_date", "end_date", "sow_start_date", "sow_end_date", "status", "comments")


# ---------- serialization ----------
def client_out(c, users, stats, user, scopes):
    projs = stats.get("projects", {}).get(c.id, [])
    manage = can_manage_client(user, c, scopes)
    return {"id": c.id, "code": c.code, "name": c.name, "description": c.description,
            "client_partner_user_id": c.client_partner_user_id, "client_partner": users.get(c.client_partner_user_id),
            "account_manager_user_id": c.account_manager_user_id, "account_manager": users.get(c.account_manager_user_id),
            "status": c.status or "Active", "start_date": c.start_date, "end_date": c.end_date, "comments": c.comments,
            "closed_date": c.closed_date, "close_reason": c.close_reason, "closed_by": users.get(c.closed_by_user_id), "closed_at": c.closed_at,
            "version": c.version, "project_count": len(projs),
            "active_project_count": sum(1 for p in projs if (p.status or None) not in NOT_OPEN_PROJECT),
            "active_assignment_count": stats.get("client_active_assignments", {}).get(c.id, 0),
            "can_manage": manage and (c.status or "Active") != "Closed",
            "can_add_project": manage and (c.status or "Active") != "Closed"}


def project_out(p, c, users, stats, user, scopes):
    acts = stats.get("project_active", {}).get(p.id, [])
    return {"id": p.id, "client_id": p.client_id, "client": c.name if c else None, "client_status": (c.status if c else None) or "Active",
            "code": p.code, "name": p.name, "description": p.description,
            "project_manager_user_id": p.project_manager_user_id, "project_manager": users.get(p.project_manager_user_id),
            "delivery_manager_user_id": p.delivery_manager_user_id, "delivery_manager": users.get(p.delivery_manager_user_id),
            "project_type": p.project_type, "billable_classification": p.billable_classification, "status": p.status,
            "start_date": p.start_date, "end_date": p.end_date, "sow_start_date": p.sow_start_date, "sow_end_date": p.sow_end_date,
            "comments": p.comments, "closed_date": p.closed_date, "close_reason": p.close_reason, "closed_by": users.get(p.closed_by_user_id),
            "closed_at": p.closed_at, "version": p.version,
            "assigned_resources": len({a.resource_id for a in acts}), "active_assignments": len(acts),
            "future_hours": stats.get("project_future_hours", {}).get(p.id, 0) or 0,
            "accepts_assignments": rules.project_assignment_error(p, c) is None,
            "can_manage": can_manage_project(user, p, scopes) and (p.status or None) not in TERMINAL_PROJECT}


def compute_stats(db, projects):
    cw = rules.current_week()
    today = rules.today()
    by_client, project_active, client_active = {}, {}, {}
    for p in projects:
        by_client.setdefault(p.client_id, []).append(p)
    ids = [p.id for p in projects]
    pc = {p.id: p.client_id for p in projects}
    for a in active_assignments(db, ids, today):
        project_active.setdefault(a.project_id, []).append(a)
        client_active[pc[a.project_id]] = client_active.get(pc[a.project_id], 0) + 1
    future = dict(db.execute(select(RPA.project_id, func.sum(WPA.hours)).join(RPA, RPA.id == WPA.assignment_id)
                             .where(WPA.week_start >= cw, RPA.project_id.in_(ids)).group_by(RPA.project_id)).all()) if ids else {}
    return {"projects": by_client, "project_active": project_active, "client_active_assignments": client_active, "project_future_hours": future}


# ---------- metadata ----------
@router.get('/master-data/meta')
def meta(db: Session = Depends(get_db), user: User = Depends(current_user)):
    scopes = _scopes(db, user)
    users = db.execute(select(User, Role).join(Role, Role.id == User.role_id).where(User.active == True).order_by(User.email)).all()
    editor = not is_view_only(user)
    return {"can_create_client": editor and user.role.name in MASTER_DATA_ADMIN_ROLES,
            "can_create_project": editor and (user.role.name in MASTER_DATA_ADMIN_ROLES or any(s.client_id for s in scopes)),
            "project_types": PROJECT_TYPES, "project_statuses": PROJECT_STATUSES, "editable_project_statuses": EDITABLE_PROJECT_STATUSES,
            "transitions": {str(k): sorted(v) for k, v in TRANSITIONS.items()}, "close_reasons": CLOSE_REASONS,
            "users": [{"id": u.id, "email": u.email, "role": r.name} for u, r in users], "delete_supported": False}


# ---------- clients ----------
@router.get('/clients')
def list_clients(status: Literal["Active", "Closed", "All"] = "All", db: Session = Depends(get_db), user: User = Depends(current_user)):
    clients = db.scalars(select(Client).order_by(Client.name)).all()
    if status != "All":
        clients = [c for c in clients if (c.status or "Active") == status]
    stats = compute_stats(db, db.scalars(select(Project)).all())
    users, scopes = users_map(db), _scopes(db, user)
    return [client_out(c, users, stats, user, scopes) for c in clients]


def get_client(db, client_id) -> Client:
    c = db.get(Client, client_id)
    if not c:
        raise HTTPException(404, "Client not found")
    return c


@router.get('/clients/{client_id}')
def client_detail(client_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    c = get_client(db, client_id)
    projects = db.scalars(select(Project).where(Project.client_id == c.id).order_by(Project.name)).all()
    stats = compute_stats(db, projects)
    users, scopes = users_map(db), _scopes(db, user)
    out = client_out(c, users, stats, user, scopes)
    out["projects"] = [project_out(p, c, users, stats, user, scopes) for p in projects]
    out["open_projects"] = [x for x in out["projects"] if (x["status"] or None) not in NOT_OPEN_PROJECT]
    return out


@router.get('/clients/{client_id}/projects')
def client_projects(client_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return client_detail(client_id, db, user)["projects"]


class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1, max_length=40)
    description: str | None = Field(default=None, max_length=4000)
    client_partner_user_id: int | None = None
    account_manager_user_id: int | None = None
    start_date: date | None = None
    end_date: date | None = None
    comments: str | None = Field(default=None, max_length=4000)


def check_client_name(db, name, exclude_id=None):
    q = select(Client).where(func.lower(Client.name) == name.strip().lower())
    if exclude_id:
        q = q.where(Client.id != exclude_id)
    if db.scalar(q):
        raise HTTPException(409, f"A client named '{name.strip()}' already exists")


@router.post('/clients', status_code=201)
def create_client(payload: ClientIn, db: Session = Depends(get_db), user: User = Depends(current_user)):
    if user.role.name not in MASTER_DATA_ADMIN_ROLES:
        deny("Only Super Administrators and Resource Managers can create clients")
    check_client_name(db, payload.name)
    unique_code(db, Client, payload.code, label="Client Code")
    require_user(db, payload.client_partner_user_id, "Client Partner")
    require_user(db, payload.account_manager_user_id, "Account Manager")
    dates_ok(payload.start_date, payload.end_date, "Client")
    c = Client(name=payload.name.strip(), source_name=None, code=payload.code.strip(), description=payload.description,
               client_partner_user_id=payload.client_partner_user_id, account_manager_user_id=payload.account_manager_user_id,
               status="Active", start_date=payload.start_date, end_date=payload.end_date, comments=payload.comments,
               version=1, created_at=_now(), updated_at=_now())
    db.add(c)
    db.flush()
    audit(db, user, "client", c, "create", None, payload.model_dump(), effective_date=payload.start_date, reason=payload.comments,
          context={"client": c.name, "code": c.code})
    db.commit()
    return {"id": c.id, "version": c.version, "name": c.name, "code": c.code}


class ClientUpdate(BaseModel):
    version: int
    name: str | None = Field(default=None, min_length=1, max_length=200)
    code: str | None = Field(default=None, min_length=1, max_length=40)
    description: str | None = Field(default=None, max_length=4000)
    client_partner_user_id: int | None = None
    account_manager_user_id: int | None = None
    start_date: date | None = None
    end_date: date | None = None
    comments: str | None = Field(default=None, max_length=4000)
    status: Literal["Active", "Closed"] | None = None


@router.put('/clients/{client_id}')
def update_client(client_id: int, payload: ClientUpdate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    c = get_client(db, client_id)
    if not can_manage_client(user, c, _scopes(db, user)):
        deny("You are not permitted to edit this client")
    if (c.status or "Active") == "Closed":
        raise HTTPException(422, "Closed clients are read-only (reopening is not supported)")
    check_version(c, payload.version, "client")
    sent = payload.model_fields_set
    if "status" in sent and payload.status == "Closed":
        raise HTTPException(422, "Use the Close Client action to close a client")
    if "name" in sent and payload.name:
        check_client_name(db, payload.name, exclude_id=c.id)
    if "code" in sent and payload.code:
        unique_code(db, Client, payload.code, exclude_id=c.id, label="Client Code")
    if "client_partner_user_id" in sent:
        require_user(db, payload.client_partner_user_id, "Client Partner")
    if "account_manager_user_id" in sent:
        require_user(db, payload.account_manager_user_id, "Account Manager")
    dates_ok(payload.start_date if "start_date" in sent else c.start_date, payload.end_date if "end_date" in sent else c.end_date, "Client")
    before, after = {}, {}
    for f in CHANGE_FIELDS_CLIENT:
        if f in sent:
            new = getattr(payload, f)
            new = new.strip() if isinstance(new, str) and f in ("name", "code") else new
            if f in ("name", "code") and not new:
                continue
            if new != getattr(c, f):
                before[f], after[f] = getattr(c, f), new
                setattr(c, f, new)
    if not after:
        return {"status": "unchanged", "id": c.id, "version": c.version}
    bump(c)
    audit(db, user, "client", c, "update", before, after, context={"client": c.name, "code": c.code})
    db.commit()
    return {"status": "saved", "id": c.id, "version": c.version}


class CloseRequest(BaseModel):
    version: int
    effective_date: date
    reason: str = Field(min_length=1, max_length=120)
    comments: str | None = Field(default=None, max_length=4000)


@router.post('/clients/{client_id}/close')
def close_client(client_id: int, payload: CloseRequest, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Lifecycle close. Never deletes the client, its projects or assignments; never auto-closes projects."""
    c = get_client(db, client_id)
    if not can_manage_client(user, c, _scopes(db, user)):
        deny("You are not permitted to close this client")
    if (c.status or "Active") == "Closed":
        raise HTTPException(422, "Client is already Closed")
    check_version(c, payload.version, "client")
    projects = db.scalars(select(Project).where(Project.client_id == c.id)).all()
    open_projects = [p for p in projects if (p.status or None) not in NOT_OPEN_PROJECT]
    if open_projects:
        raise HTTPException(409, {"code": "open_projects",
                                  "message": f"{c.name} has {len(open_projects)} open project(s). Complete, close or cancel them first "
                                             "- closing a client never closes its projects automatically.",
                                  "projects": [{"id": p.id, "name": p.name, "code": p.code, "status": p.status} for p in open_projects],
                                  "errors": [{"error": f"{p.name} is {p.status or 'without status'}"} for p in open_projects]})
    active = active_assignments(db, [p.id for p in projects], rules.today())
    before = {"status": c.status, "end_date": c.end_date}
    c.status, c.closed_date, c.close_reason, c.closed_by_user_id, c.closed_at = "Closed", payload.effective_date, payload.reason, user.id, _now()
    bump(c)
    audit(db, user, "client", c, "close", before,
          {"status": "Closed", "closed_date": payload.effective_date, "close_reason": payload.reason,
           "projects_kept": len(projects), "active_assignments_kept": len(active)},
          effective_date=payload.effective_date, reason=payload.reason + (f": {payload.comments}" if payload.comments else ""),
          context={"client": c.name, "code": c.code})
    db.commit()
    return {"status": "Closed", "id": c.id, "version": c.version, "projects_kept": len(projects), "active_assignments_kept": len(active)}


# ---------- projects ----------
@router.get('/projects')
def list_projects(client_id: int | None = None, status: str | None = None, db: Session = Depends(get_db), user: User = Depends(current_user)):
    q = select(Project).order_by(Project.name)
    if client_id:
        q = q.where(Project.client_id == client_id)
    projects = db.scalars(q).all()
    if status:
        projects = [p for p in projects if (p.status or "Not set") == status]
    clients = {c.id: c for c in db.scalars(select(Client)).all()}
    stats = compute_stats(db, projects)
    users, scopes = users_map(db), _scopes(db, user)
    return [project_out(p, clients.get(p.client_id), users, stats, user, scopes) for p in projects]


def get_project(db, project_id) -> Project:
    p = db.get(Project, project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    return p


@router.get('/projects/{project_id}')
def project_detail(project_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    p = get_project(db, project_id)
    c = db.get(Client, p.client_id)
    stats = compute_stats(db, [p])
    users, scopes = users_map(db), _scopes(db, user)
    out = project_out(p, c, users, stats, user, scopes)
    cw = rules.current_week()
    rows = db.execute(select(RPA, Resource).join(Resource, Resource.id == RPA.resource_id).where(RPA.project_id == p.id)).all()
    fut = dict(db.execute(select(WPA.assignment_id, func.sum(WPA.hours)).join(RPA, RPA.id == WPA.assignment_id)
                          .where(RPA.project_id == p.id, WPA.week_start >= cw).group_by(WPA.assignment_id)).all())
    tot = dict(db.execute(select(WPA.assignment_id, func.sum(WPA.hours)).join(RPA, RPA.id == WPA.assignment_id)
                          .where(RPA.project_id == p.id).group_by(WPA.assignment_id)).all())
    active_ids = {a.id for a in stats["project_active"].get(p.id, [])}
    out["assignments"] = sorted([{"id": a.id, "resource": r.employee_name, "role": a.role_name, "lifecycle_status": a.lifecycle_status,
                                  "active": a.id in active_ids, "start_date": a.start_date, "end_date": a.end_date, "release_date": a.release_date,
                                  "future_hours": fut.get(a.id, 0) or 0, "total_hours": tot.get(a.id, 0) or 0} for a, r in rows],
                                key=lambda x: (not x["active"], x["resource"].lower()))
    return out


class ProjectIn(BaseModel):
    client_id: int
    name: str = Field(min_length=1, max_length=250)
    code: str = Field(min_length=1, max_length=40)
    description: str | None = Field(default=None, max_length=4000)
    project_manager_user_id: int | None = None
    delivery_manager_user_id: int | None = None
    project_type: str | None = None
    billable_classification: Billing | None = None
    start_date: date
    end_date: date | None = None
    status: Literal["Planned", "Active", "On Hold"] | None = None
    sow_start_date: date | None = None
    sow_end_date: date | None = None
    comments: str | None = Field(default=None, max_length=4000)


def check_project_name(db, client_id, name, exclude_id=None):
    q = select(Project).where(Project.client_id == client_id, func.lower(Project.name) == name.strip().lower())
    if exclude_id:
        q = q.where(Project.id != exclude_id)
    if db.scalar(q):
        raise HTTPException(409, f"This client already has a project named '{name.strip()}'")


def check_project_type(t):
    if t is not None and t not in PROJECT_TYPES:
        raise HTTPException(422, f"Project Type must be one of: {', '.join(PROJECT_TYPES)}")


@router.post('/projects', status_code=201)
def create_project(payload: ProjectIn, db: Session = Depends(get_db), user: User = Depends(current_user)):
    c = get_client(db, payload.client_id)
    scopes = _scopes(db, user)
    if not can_manage_client(user, c, scopes):
        deny("You are not permitted to create projects for this client")
    if (c.status or "Active") == "Closed":
        raise HTTPException(422, f"Client {c.name} is Closed; new projects cannot be created under it")
    check_project_name(db, c.id, payload.name)
    unique_code(db, Project, payload.code, label="Project Code")
    check_project_type(payload.project_type)
    require_user(db, payload.project_manager_user_id, "Project Manager")
    require_user(db, payload.delivery_manager_user_id, "Delivery Manager")
    dates_ok(payload.start_date, payload.end_date, "Project")
    dates_ok(payload.sow_start_date, payload.sow_end_date, "SoW")
    status = payload.status or ("Planned" if payload.start_date > rules.today() else "Active")
    p = Project(client_id=c.id, name=payload.name.strip(), code=payload.code.strip(), description=payload.description,
                project_manager_user_id=payload.project_manager_user_id, delivery_manager_user_id=payload.delivery_manager_user_id,
                project_type=payload.project_type, billable_classification=payload.billable_classification, status=status,
                start_date=payload.start_date, end_date=payload.end_date, sow_start_date=payload.sow_start_date,
                sow_end_date=payload.sow_end_date, comments=payload.comments, version=1, created_at=_now(), updated_at=_now())
    db.add(p)
    db.flush()
    audit(db, user, "project", p, "create", None, {**payload.model_dump(), "status": status}, effective_date=payload.start_date,
          reason=payload.comments, context={"client": c.name, "project": p.name, "code": p.code})
    db.commit()
    return {"id": p.id, "version": p.version, "name": p.name, "code": p.code, "status": status}


class ProjectUpdate(BaseModel):
    version: int
    name: str | None = Field(default=None, min_length=1, max_length=250)
    code: str | None = Field(default=None, min_length=1, max_length=40)
    description: str | None = Field(default=None, max_length=4000)
    project_manager_user_id: int | None = None
    delivery_manager_user_id: int | None = None
    project_type: str | None = None
    billable_classification: Billing | None = None
    start_date: date | None = None
    end_date: date | None = None
    sow_start_date: date | None = None
    sow_end_date: date | None = None
    status: str | None = None
    comments: str | None = Field(default=None, max_length=4000)
    confirm_date_impact: bool = False


def date_impact(db, p, start, end):
    """Assignments / weekly allocations that would fall outside the revised project dates (nothing is changed)."""
    out = []
    for a, r in db.execute(select(RPA, Resource).join(Resource, Resource.id == RPA.resource_id).where(RPA.project_id == p.id)).all():
        weeks = [w for w in db.scalars(select(WPA).where(WPA.assignment_id == a.id, WPA.hours > 0)).all()
                 if (start and w.week_start + timedelta(days=6) < start) or (end and w.week_start > end)]
        date_issue = (start and a.start_date and a.start_date < start) or (end and a.end_date and a.end_date > end)
        if weeks or date_issue:
            out.append({"assignment_id": a.id, "resource": r.employee_name, "role": a.role_name, "lifecycle_status": a.lifecycle_status,
                        "assignment_start": _iso(a.start_date), "assignment_end": _iso(a.end_date),
                        "weeks_outside": len(weeks), "hours_outside": sum(w.hours for w in weeks),
                        "historical_weeks_outside": sum(1 for w in weeks if w.week_start < rules.current_week())})
    return out


@router.put('/projects/{project_id}')
def update_project(project_id: int, payload: ProjectUpdate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    p = get_project(db, project_id)
    c = db.get(Client, p.client_id)
    if not can_manage_project(user, p, _scopes(db, user)):
        deny("You are not permitted to edit this project")
    if (p.status or None) in TERMINAL_PROJECT:
        raise HTTPException(422, f"{p.status} projects are read-only (reopening is not supported)")
    check_version(p, payload.version, "project")
    sent = payload.model_fields_set
    if "status" in sent and payload.status != p.status:
        if payload.status == "Closed":
            raise HTTPException(422, "Use the Close Project action to close a project")
        allowed = TRANSITIONS.get(p.status or None, set())
        if payload.status not in allowed:
            raise HTTPException(422, f"Status cannot change from {p.status or 'Not set'} to {payload.status}. Allowed: {', '.join(sorted(allowed)) or 'none'}")
        if payload.status == "Cancelled" and active_assignments(db, [p.id], rules.today()):
            raise HTTPException(409, "This project has active resource assignments. Release them (or use Close Project) before cancelling it.")
    if "name" in sent and payload.name:
        check_project_name(db, p.client_id, payload.name, exclude_id=p.id)
    if "code" in sent and payload.code:
        unique_code(db, Project, payload.code, exclude_id=p.id, label="Project Code")
    if "project_type" in sent:
        check_project_type(payload.project_type)
    if "project_manager_user_id" in sent:
        require_user(db, payload.project_manager_user_id, "Project Manager")
    if "delivery_manager_user_id" in sent:
        require_user(db, payload.delivery_manager_user_id, "Delivery Manager")
    new_start = payload.start_date if "start_date" in sent else p.start_date
    new_end = payload.end_date if "end_date" in sent else p.end_date
    dates_ok(new_start, new_end, "Project")
    dates_ok(payload.sow_start_date if "sow_start_date" in sent else p.sow_start_date,
             payload.sow_end_date if "sow_end_date" in sent else p.sow_end_date, "SoW")
    if (new_start, new_end) != (p.start_date, p.end_date):
        impact = date_impact(db, p, new_start, new_end)
        if impact and not payload.confirm_date_impact:
            raise HTTPException(409, {"code": "date_impact", "impact": impact,
                                      "message": f"{len(impact)} assignment(s) have dates or planned hours outside the revised project dates. "
                                                 "Nothing has been changed. Review them; saving keeps all allocation records unchanged "
                                                 "(they will show as outside the project dates until resolved in the Allocation Planner).",
                                      "errors": [{"error": f"{x['resource']} ({x['role'] or 'no role'}): {x['weeks_outside']} week(s), {x['hours_outside']:g}h outside"} for x in impact]})
    before, after = {}, {}
    for f in CHANGE_FIELDS_PROJECT:
        if f in sent:
            new = getattr(payload, f)
            new = new.strip() if isinstance(new, str) and f in ("name", "code") else new
            if f in ("name", "code") and not new:
                continue
            if new != getattr(p, f):
                before[f], after[f] = getattr(p, f), new
                setattr(p, f, new)
    if not after:
        return {"status": "unchanged", "id": p.id, "version": p.version}
    bump(p)
    audit(db, user, "project", p, "update", before, after, reason=None,
          context={"client": c.name if c else None, "project": p.name, "code": p.code})
    db.commit()
    return {"status": "saved", "id": p.id, "version": p.version}


class ProjectClose(CloseRequest):
    release_assignments: bool = False     # explicit confirmation to release active assignments
    override_past: bool = False


@router.post('/projects/{project_id}/close')
def close_project(project_id: int, payload: ProjectClose, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Lifecycle close in ONE transaction: release active assignments from the closure date through the standard
    assignment-release workflow, then mark the project Closed. Never deletes the project or its assignments."""
    p = get_project(db, project_id)
    c = db.get(Client, p.client_id)
    if not can_manage_project(user, p, _scopes(db, user)):
        deny("You are not permitted to close this project")
    if (p.status or None) in TERMINAL_PROJECT:
        raise HTTPException(422, f"Project is already {p.status}")
    check_version(p, payload.version, "project")
    allow = past_allowed(user, payload.override_past)
    eff = payload.effective_date
    if rules.week_start_of(eff) < rules.current_week() and not allow:
        raise HTTPException(422, "The closure date cannot be in a past week (past weeks are locked)")
    active = active_assignments(db, [p.id], eff)
    future = db.scalar(select(func.sum(WPA.hours)).where(WPA.assignment_id.in_([a.id for a in active]), WPA.week_start >= eff)) if active else 0
    if active and not payload.release_assignments:
        names = {r.id: r.employee_name for r in db.scalars(select(Resource).where(Resource.id.in_([a.resource_id for a in active]))).all()}
        raise HTTPException(409, {"code": "active_assignments", "future_hours": future or 0,
                                  "message": f"{len(active)} active assignment(s) with {future or 0:g} planned hours from {eff.isoformat()} must be "
                                             "released. Confirm the release to close the project.",
                                  "assignments": [{"id": a.id, "resource": names.get(a.resource_id), "role": a.role_name} for a in active],
                                  "errors": [{"error": f"{names.get(a.resource_id)} ({a.role_name or 'no role'})"} for a in active]})
    released = [release_core(db, user, a, eff, "Project closed", f"Project {p.name} closed: {payload.reason}", allow) for a in active]
    before = {"status": p.status}
    p.status, p.closed_date, p.close_reason, p.closed_by_user_id, p.closed_at = "Closed", eff, payload.reason, user.id, _now()
    bump(p)
    audit(db, user, "project", p, "close", before,
          {"status": "Closed", "closed_date": eff, "close_reason": payload.reason, "assignments_released": len(released),
           "hours_released": sum(x["released_hours"] for x in released)},
          effective_date=eff, reason=payload.reason + (f": {payload.comments}" if payload.comments else ""),
          context={"client": c.name if c else None, "project": p.name, "code": p.code})
    db.commit()
    return {"status": "Closed", "id": p.id, "version": p.version, "assignments_released": len(released),
            "hours_released": sum(x["released_hours"] for x in released)}
