"""Resource Master Management: employee profiles, skills, Skill Master, Designation Master, employment lifecycle,
and a separate, dependency-checked Delete.

Edit / Deactivate / Separate / Delete are four different operations:
- Edit changes profile details (never assignments).
- Deactivate (status Inactive) keeps the profile and history and blocks new assignments.
- Separate (status Separated) records the exit and resolves future assignments through the standard release workflow.
- Delete physically removes ONLY a profile with no business history (no assignments, allocations, actuals, or manager
  references). Anything with history is blocked and the user is pointed to Deactivate / Separate.
Current Allocation % and Availability are always derived from weekly allocation records, never stored.
"""
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, func, delete as sql_delete
from sqlalchemy.orm import Session
from app.db import get_db
from app.models import (Resource, Skill, ResourceSkill, Designation, ResourceDesignationHistory, ResourceProjectAssignment as RPA,
                        WeeklyPlannedAllocation as WPA, WeeklyActualHours, Project, User, AuditLog, UserPortfolioAccess)
from app.core.security import current_user, is_view_only, MASTER_DATA_ADMIN_ROLES, RESOURCE_DELETE_ROLES
from app.services import allocation_rules as rules
from app.api.planner import release_core, past_allowed, _iso

router = APIRouter(prefix="/api")

EMPLOYMENT_STATUSES = ("Active", "On Notice", "Inactive", "Separated")
ASSIGNABLE = {"Active", "On Notice"}
EMPLOYMENT_TYPES = ("Employee", "Contractor", "Consultant", "Intern", "Other")
JOB_FAMILIES = ("Development", "QA", "BA", "PM", "DevOps", "Data", "Design", "Architecture", "Management", "Support", "Other")
SKILL_CATEGORIES = ("Technical", "Functional", "Domain")
PROFICIENCY = ("Beginner", "Intermediate", "Advanced", "Expert")
PROF_RANK = {p: i for i, p in enumerate(PROFICIENCY)}
STATUS_REASONS = ("Long leave", "Bench / no longer billable", "Contract paused", "Resignation", "Termination",
                  "Contract ended", "Retirement", "Data correction", "Other")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ADMIN = MASTER_DATA_ADMIN_ROLES


# ---------- helpers ----------
def _now():
    return datetime.now(timezone.utc)


def deny(msg="Your role is not permitted to perform this action"):
    raise HTTPException(403, msg)


def _scopes(db, user):
    return db.scalars(select(UserPortfolioAccess).where(UserPortfolioAccess.user_id == user.id)).all() \
        if user.role.name == "Delivery Manager" else []


def dm_scope_resource_ids(db, scopes) -> set[int]:
    """Employees currently assigned (Active) to a project in the Delivery Manager's portfolio."""
    client_ids = {s.client_id for s in scopes if s.client_id}
    project_ids = {s.project_id for s in scopes if s.project_id}
    if not client_ids and not project_ids:
        return set()
    q = select(RPA.resource_id).join(Project, Project.id == RPA.project_id).where(RPA.lifecycle_status == "Active")
    rows = db.execute(q.where((Project.client_id.in_(client_ids or {-1})) | (Project.id.in_(project_ids or {-1})))).all()
    return {r[0] for r in rows}


def can_edit(user, r, scope_ids) -> bool:
    if is_view_only(user):
        return False
    if user.role.name in ADMIN:
        return True
    return user.role.name == "Delivery Manager" and r.id in scope_ids


def get_resource(db, rid) -> Resource:
    r = db.get(Resource, rid)
    if not r:
        raise HTTPException(404, "Employee not found")
    return r


def require_edit(db, user, r):
    if not can_edit(user, r, dm_scope_resource_ids(db, _scopes(db, user))):
        deny("You are not permitted to change this employee profile")


def check_version(r, version):
    if version is None or version != r.version:
        raise HTTPException(409, f"This profile was changed by someone else (now version {r.version}). Reload it and try again.")


def bump(r):
    r.version = (r.version or 1) + 1
    r.updated_at = _now()


def audit(db, user, entity_type, entity_id, action, before, after, effective_date=None, reason=None, context=None):
    db.add(AuditLog(actor_user_id=user.id, entity_type=entity_type, entity_id=str(entity_id), action=action,
                    before_json=json.dumps(before, default=_iso) if before is not None else None,
                    after_json=json.dumps({**(after or {}), "context": context or {}}, default=_iso),
                    effective_date=effective_date, reason=reason))


def res_context(r):
    return {"resource": r.employee_name, "employee_id": r.employee_id, "code": r.employee_id, "name": r.employee_name}


def sync_active(r):
    r.active = (r.employment_status or "Active") in ASSIGNABLE


def check_unique(db, column, value, exclude_id, label):
    if value is None:
        return
    q = select(Resource).where(func.lower(column) == value.strip().lower())
    if exclude_id:
        q = q.where(Resource.id != exclude_id)
    hit = db.scalar(q)
    if hit:
        raise HTTPException(409, f"{label} '{value.strip()}' is already used by {hit.employee_name}")


def check_manager(db, mid, self_id, label):
    if mid is None:
        return
    if self_id is not None and mid == self_id:
        raise HTTPException(422, f"{label} cannot be the employee themself")
    if not db.get(Resource, mid):
        raise HTTPException(422, f"{label} must be an existing employee")


def check_designation(db, did):
    if did is None:
        return None
    d = db.get(Designation, did)
    if not d:
        raise HTTPException(422, "Designation does not exist in the Designation Master")
    if not d.active:
        raise HTTPException(422, f"Designation '{d.name}' is inactive and cannot be assigned")
    return d


def check_enum(value, allowed, label):
    if value is not None and value not in allowed:
        raise HTTPException(422, f"{label} must be one of: {', '.join(allowed)}")


def check_experience(total, relevant):
    if total is not None and relevant is not None and relevant > total:
        raise HTTPException(422, "Relevant experience cannot exceed total experience")


def check_dates(joining, exit_):
    if joining and exit_ and exit_ < joining:
        raise HTTPException(422, "Date of exit cannot be earlier than the date of joining")
    if joining and joining > rules.today() + timedelta(days=365):
        raise HTTPException(422, "Date of joining cannot be more than a year in the future")


def active_assignments(db, rid, on: date):
    rows = db.scalars(select(RPA).where(RPA.resource_id == rid)).all()
    return [a for a in rows if (a.lifecycle_status or "Active") == "Active" or
            (a.lifecycle_status == "Released" and a.release_date is not None and a.release_date > on)]


def set_designation(db, user, r, did, eff: date):
    """Effective-dated designation change: close the open history row, open a new one."""
    for h in db.scalars(select(ResourceDesignationHistory).where(ResourceDesignationHistory.resource_id == r.id,
                                                                  ResourceDesignationHistory.effective_to.is_(None))).all():
        h.effective_to = max(h.effective_from, eff - timedelta(days=1))
    if did is not None:
        db.add(ResourceDesignationHistory(resource_id=r.id, designation_id=did, effective_from=eff, changed_by_user_id=user.id))
    r.designation_id = did


# ---------- read model ----------
def build_context(db):
    cw = rules.current_week()
    return {
        "designations": {d.id: d for d in db.scalars(select(Designation)).all()},
        "skills": {s.id: s for s in db.scalars(select(Skill)).all()},
        "names": dict(db.execute(select(Resource.id, Resource.employee_name)).all()),
        "this_week": dict(db.execute(select(RPA.resource_id, func.sum(WPA.hours)).join(RPA, RPA.id == WPA.assignment_id)
                                     .where(WPA.week_start == cw).group_by(RPA.resource_id)).all()),
        "active_counts": dict(db.execute(select(RPA.resource_id, func.count()).where(RPA.lifecycle_status == "Active")
                                         .group_by(RPA.resource_id)).all()),
        "res_skills": db.scalars(select(ResourceSkill)).all(),
    }


def availability_of(pct: float) -> str:
    return "Available" if pct <= 0 else "Allocated" if pct >= 100 else "Partially Available"


def skill_view(rs, skills):
    s = skills.get(rs.skill_id)
    return {"skill_id": rs.skill_id, "name": s.name if s else None, "category": s.category if s else None, "skill_active": bool(s and s.active),
            "proficiency": rs.proficiency, "years_experience": rs.years_experience, "last_used": rs.last_used,
            "is_primary": bool(rs.is_primary), "certification": rs.certification}


def resource_out(r, ctx, user=None, scope_ids=frozenset()):
    skills = sorted([skill_view(x, ctx["skills"]) for x in ctx["res_skills"] if x.resource_id == r.id],
                    key=lambda s: (not s["is_primary"], (s["name"] or "").lower()))
    d = ctx["designations"].get(r.designation_id)
    cap = r.weekly_capacity_hours or 40
    hrs = ctx["this_week"].get(r.id, 0) or 0
    pct = round(hrs / cap * 100, 1)
    names = ctx["names"]
    status = r.employment_status or "Active"
    return {"id": r.id, "employee_id": r.employee_id, "name": r.employee_name, "first_name": r.first_name, "last_name": r.last_name,
            "email": r.email, "contact_number": r.contact_number, "date_of_joining": r.date_of_joining, "date_of_exit": r.date_of_exit,
            "location": r.location, "department": r.department, "business_unit": r.business_unit, "employment_type": r.employment_type,
            "employment_status": status, "status_reason": r.status_reason, "status_effective_date": r.status_effective_date,
            "designation_id": r.designation_id, "designation": d.name if d else None, "job_family": r.job_family,
            "employee_category": r.employee_category, "total_experience_years": r.total_experience_years,
            "relevant_experience_years": r.relevant_experience_years, "certifications": r.certifications, "education": r.education,
            "reporting_manager_id": r.reporting_manager_id, "reporting_manager": names.get(r.reporting_manager_id),
            "delivery_manager_id": r.delivery_manager_id, "delivery_manager": names.get(r.delivery_manager_id),
            "resource_manager_id": r.resource_manager_id, "resource_manager": names.get(r.resource_manager_id),
            "comments": r.comments, "version": r.version, "weekly_capacity_hours": cap,
            # compatibility keys used by the planner / directory ("role" = imported assignment role, not designation)
            "role": r.primary_role, "imported_role": r.primary_role, "active": bool(r.active), "assignable": status in ASSIGNABLE and r.active is not False,
            "skills": skills, "primary_skill": next((s["name"] for s in skills if s["is_primary"]), None),
            "current_planned_hours": hrs, "current_allocation_pct": pct, "availability": availability_of(pct),
            "active_assignments": ctx["active_counts"].get(r.id, 0),
            "can_edit": bool(user) and can_edit(user, r, scope_ids) and status != "Separated",
            "can_delete": bool(user) and user.role.name in RESOURCE_DELETE_ROLES and not is_view_only(user)}


@router.get('/resources')
def list_resources(q: str = "", status: str | None = None, designation_id: int | None = None, department: str | None = None,
                   location: str | None = None, employment_type: str | None = None, availability: str | None = None,
                   skill_ids: str | None = None, skill_match: Literal["any", "all"] = "any", skill_category: str | None = None,
                   min_proficiency: str | None = None, min_years: float | None = None, primary_only: bool = False,
                   db: Session = Depends(get_db), user: User = Depends(current_user)):
    """All employees with derived allocation / availability. Skill filters support multi-skill matching
    (any/all, minimum proficiency and years, category, primary-only) for search and future demand matching."""
    check_enum(min_proficiency, PROFICIENCY, "min_proficiency")
    ctx = build_context(db)
    scope_ids = dm_scope_resource_ids(db, _scopes(db, user))
    wanted = {int(x) for x in skill_ids.split(",") if x.strip().isdigit()} if skill_ids else set()
    out = []
    for r in db.scalars(select(Resource).order_by(Resource.employee_name)).all():
        row = resource_out(r, ctx, user, scope_ids)
        if status and row["employment_status"] != status:
            continue
        if designation_id and row["designation_id"] != designation_id:
            continue
        if department and row["department"] != department:
            continue
        if location and row["location"] != location:
            continue
        if employment_type and row["employment_type"] != employment_type:
            continue
        if availability and row["availability"] != availability:
            continue
        if wanted or skill_category or min_proficiency or min_years is not None:
            ok = [s for s in row["skills"]
                  if (not wanted or s["skill_id"] in wanted) and (not skill_category or s["category"] == skill_category)
                  and (not min_proficiency or PROF_RANK.get(s["proficiency"], -1) >= PROF_RANK[min_proficiency])
                  and (min_years is None or (s["years_experience"] or 0) >= min_years) and (not primary_only or s["is_primary"])]
            if not ok or (wanted and skill_match == "all" and not wanted <= {s["skill_id"] for s in ok}):
                continue
        s = q.strip().lower()
        if s and s not in " ".join(filter(None, [row["name"], row["employee_id"], row["email"], row["designation"], row["department"],
                                                  row["location"], " ".join(x["name"] or "" for x in row["skills"])])).lower():
            continue
        out.append(row)
    return out


@router.get('/resources/{rid}')
def resource_detail(rid: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    r = get_resource(db, rid)
    ctx = build_context(db)
    out = resource_out(r, ctx, user, dm_scope_resource_ids(db, _scopes(db, user)))
    today = rules.today()
    act_ids = {a.id for a in active_assignments(db, r.id, today)}
    tot = dict(db.execute(select(WPA.assignment_id, func.sum(WPA.hours)).join(RPA, RPA.id == WPA.assignment_id)
                          .where(RPA.resource_id == r.id).group_by(WPA.assignment_id)).all())
    fut = dict(db.execute(select(WPA.assignment_id, func.sum(WPA.hours)).join(RPA, RPA.id == WPA.assignment_id)
                          .where(RPA.resource_id == r.id, WPA.week_start >= rules.current_week()).group_by(WPA.assignment_id)).all())
    rows = db.execute(select(RPA, Project).join(Project, Project.id == RPA.project_id).where(RPA.resource_id == r.id)).all()
    out["assignments"] = sorted([{"id": a.id, "project": p.name, "project_status": p.status, "role": a.role_name, "billable": a.billable_classification,
                                  "lifecycle_status": a.lifecycle_status, "active": a.id in act_ids, "start_date": a.start_date, "end_date": a.end_date,
                                  "release_date": a.release_date, "total_hours": tot.get(a.id, 0) or 0, "future_hours": fut.get(a.id, 0) or 0}
                                 for a, p in rows], key=lambda x: (not x["active"], x["project"].lower()))
    hist = db.scalars(select(ResourceDesignationHistory).where(ResourceDesignationHistory.resource_id == r.id)
                      .order_by(ResourceDesignationHistory.effective_from.desc(), ResourceDesignationHistory.id.desc())).all()
    out["designation_history"] = [{"designation": ctx["designations"][h.designation_id].name if h.designation_id in ctx["designations"] else None,
                                   "effective_from": h.effective_from, "effective_to": h.effective_to} for h in hist]
    out["dependencies"] = dependencies(db, r)
    return out


# ---------- create / edit ----------
class ResourceIn(BaseModel):
    employee_id: str = Field(min_length=1, max_length=80)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=3, max_length=255)
    contact_number: str | None = Field(default=None, max_length=40)
    date_of_joining: date | None = None
    location: str | None = Field(default=None, max_length=120)
    department: str | None = Field(default=None, max_length=120)
    business_unit: str | None = Field(default=None, max_length=120)
    employment_type: str | None = None
    designation_id: int | None = None
    job_family: str | None = None
    employee_category: str | None = Field(default=None, max_length=60)
    total_experience_years: float | None = Field(default=None, ge=0, le=60)
    relevant_experience_years: float | None = Field(default=None, ge=0, le=60)
    certifications: str | None = Field(default=None, max_length=4000)
    education: str | None = Field(default=None, max_length=4000)
    reporting_manager_id: int | None = None
    delivery_manager_id: int | None = None
    resource_manager_id: int | None = None
    weekly_capacity_hours: float = Field(default=40, gt=0, le=80)
    comments: str | None = Field(default=None, max_length=4000)


def validate_email(email):
    if email is not None and not EMAIL_RE.match(email.strip()):
        raise HTTPException(422, "Email ID is not a valid email address")


@router.post('/resources', status_code=201)
def create_resource(payload: ResourceIn, db: Session = Depends(get_db), user: User = Depends(current_user)):
    if user.role.name not in ADMIN:
        deny("Only Super Administrators and Resource Managers can add employees")
    validate_email(payload.email)
    check_unique(db, Resource.employee_id, payload.employee_id, None, "Employee ID")
    check_unique(db, Resource.email, payload.email, None, "Email ID")
    check_enum(payload.employment_type, EMPLOYMENT_TYPES, "Employment Type")
    check_enum(payload.job_family, JOB_FAMILIES, "Job Family")
    check_experience(payload.total_experience_years, payload.relevant_experience_years)
    check_dates(payload.date_of_joining, None)
    for f, label in (("reporting_manager_id", "Reporting Manager"), ("delivery_manager_id", "Delivery Manager"), ("resource_manager_id", "Resource Manager")):
        check_manager(db, getattr(payload, f), None, label)
    check_designation(db, payload.designation_id)
    data = payload.model_dump()
    full = f"{payload.first_name.strip()} {payload.last_name.strip()}"
    r = Resource(**{k: (v.strip() if isinstance(v, str) else v) for k, v in data.items() if k != "designation_id"},
                 employee_name=full, normalized_name=" ".join(full.split()).casefold(), employment_status="Active", active=True,
                 version=1, created_at=_now(), updated_at=_now())
    db.add(r)
    db.flush()
    if payload.designation_id:
        set_designation(db, user, r, payload.designation_id, payload.date_of_joining or rules.today())
    audit(db, user, "resource", r.id, "create", None, data, effective_date=payload.date_of_joining, reason=payload.comments, context=res_context(r))
    db.commit()
    return {"id": r.id, "version": r.version, "name": r.employee_name, "employee_id": r.employee_id}


class ResourceUpdate(BaseModel):
    version: int
    employee_id: str | None = Field(default=None, min_length=1, max_length=80)
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    email: str | None = Field(default=None, min_length=3, max_length=255)
    contact_number: str | None = Field(default=None, max_length=40)
    date_of_joining: date | None = None
    date_of_exit: date | None = None          # planned exit while On Notice; Separate records the actual exit
    location: str | None = Field(default=None, max_length=120)
    department: str | None = Field(default=None, max_length=120)
    business_unit: str | None = Field(default=None, max_length=120)
    employment_type: str | None = None
    employment_status: Literal["Active", "On Notice", "Inactive"] | None = None
    designation_id: int | None = None
    designation_effective_date: date | None = None
    job_family: str | None = None
    employee_category: str | None = Field(default=None, max_length=60)
    total_experience_years: float | None = Field(default=None, ge=0, le=60)
    relevant_experience_years: float | None = Field(default=None, ge=0, le=60)
    certifications: str | None = Field(default=None, max_length=4000)
    education: str | None = Field(default=None, max_length=4000)
    reporting_manager_id: int | None = None
    delivery_manager_id: int | None = None
    resource_manager_id: int | None = None
    comments: str | None = Field(default=None, max_length=4000)
    reason: str | None = Field(default=None, max_length=500)


PROFILE_FIELDS = ("employee_id", "first_name", "last_name", "email", "contact_number", "date_of_joining", "date_of_exit", "location",
                  "department", "business_unit", "employment_type", "job_family", "employee_category", "total_experience_years",
                  "relevant_experience_years", "certifications", "education", "reporting_manager_id", "delivery_manager_id",
                  "resource_manager_id", "comments")


@router.put('/resources/{rid}')
def update_resource(rid: int, payload: ResourceUpdate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    r = get_resource(db, rid)
    require_edit(db, user, r)
    status = r.employment_status or "Active"
    if status == "Separated":
        raise HTTPException(422, "Separated employees are read-only; their history is preserved")
    check_version(r, payload.version)
    sent = payload.model_fields_set
    if "employee_id" in sent and payload.employee_id:
        check_unique(db, Resource.employee_id, payload.employee_id, r.id, "Employee ID")
    if "email" in sent and payload.email:
        validate_email(payload.email)
        check_unique(db, Resource.email, payload.email, r.id, "Email ID")
    if "employment_type" in sent:
        check_enum(payload.employment_type, EMPLOYMENT_TYPES, "Employment Type")
    if "job_family" in sent:
        check_enum(payload.job_family, JOB_FAMILIES, "Job Family")
    for f, label in (("reporting_manager_id", "Reporting Manager"), ("delivery_manager_id", "Delivery Manager"), ("resource_manager_id", "Resource Manager")):
        if f in sent:
            check_manager(db, getattr(payload, f), r.id, label)
    check_experience(payload.total_experience_years if "total_experience_years" in sent else r.total_experience_years,
                     payload.relevant_experience_years if "relevant_experience_years" in sent else r.relevant_experience_years)
    new_status = payload.employment_status if "employment_status" in sent and payload.employment_status else status
    if new_status != status and status not in ("Active", "On Notice", "Inactive"):
        raise HTTPException(422, f"Status cannot change from {status} via Edit")
    if "date_of_exit" in sent and payload.date_of_exit and new_status != "On Notice":
        raise HTTPException(422, "A date of exit can be entered via Edit only while On Notice; use Separate to record an actual exit")
    check_dates(payload.date_of_joining if "date_of_joining" in sent else r.date_of_joining,
                payload.date_of_exit if "date_of_exit" in sent else r.date_of_exit)
    before, after = {}, {}
    for f in PROFILE_FIELDS:
        if f in sent:
            new = getattr(payload, f)
            new = new.strip() if isinstance(new, str) else new
            if f in ("employee_id", "first_name", "last_name", "email") and not new:
                continue
            if new != getattr(r, f):
                before[f], after[f] = getattr(r, f), new
                setattr(r, f, new)
    if "first_name" in after or "last_name" in after:
        if r.first_name and r.last_name:
            full = f"{r.first_name} {r.last_name}"
            if full != r.employee_name:
                before["name"], after["name"] = r.employee_name, full
                r.employee_name, r.normalized_name = full, " ".join(full.split()).casefold()
    action = "update"
    if new_status != status:
        before["employment_status"], after["employment_status"] = status, new_status
        r.employment_status, r.status_effective_date = new_status, rules.today()
        if status == "Inactive":
            action = "reactivate"
        elif new_status == "Inactive":            # same outcome as the Deactivate action
            action, r.status_reason = "deactivate", payload.reason
        sync_active(r)
        if new_status == "Active" and r.date_of_exit:
            before.setdefault("date_of_exit", r.date_of_exit); after["date_of_exit"] = None; r.date_of_exit = None
    designation_changed = "designation_id" in sent and payload.designation_id != r.designation_id
    if designation_changed:
        old = r.designation_id
        check_designation(db, payload.designation_id)
        eff = payload.designation_effective_date or rules.today()
        set_designation(db, user, r, payload.designation_id, eff)
        audit(db, user, "resource", r.id, "designation_change", {"designation_id": old, "designation": getattr(db.get(Designation, old), "name", None) if old else None},
              {"designation_id": payload.designation_id, "designation": getattr(db.get(Designation, payload.designation_id), "name", None) if payload.designation_id else None},
              effective_date=eff, reason=payload.reason, context=res_context(r))
    if not after and not designation_changed:
        return {"status": "unchanged", "id": r.id, "version": r.version}
    bump(r)
    if after:
        audit(db, user, "resource", r.id, action, before, after, effective_date=r.status_effective_date if "employment_status" in after else None,
              reason=payload.reason, context=res_context(r))
    warnings = []
    if new_status == "Inactive" and status != "Inactive":
        active = active_assignments(db, r.id, rules.today())
        if active:
            warnings.append(f"{len(active)} active assignment(s) remain; release them in the Allocation Planner if the employee will not work on them")
    elif r.date_of_exit:
        after_exit = [a for a in active_assignments(db, r.id, rules.today()) if not a.end_date or a.end_date > r.date_of_exit]
        if after_exit:
            warnings.append(f"{len(after_exit)} active assignment(s) continue past the planned exit date {r.date_of_exit.isoformat()} - resolve them before separation")
    db.commit()
    return {"status": "saved", "id": r.id, "version": r.version, "warnings": warnings}


# ---------- lifecycle ----------
class Deactivate(BaseModel):
    version: int
    reason: str = Field(min_length=1, max_length=200)
    effective_date: date | None = None
    comments: str | None = Field(default=None, max_length=2000)


@router.post('/resources/{rid}/deactivate')
def deactivate_resource(rid: int, payload: Deactivate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Status -> Inactive. Keeps the profile and all history; blocks new assignments. Never deletes anything."""
    r = get_resource(db, rid)
    require_edit(db, user, r)
    status = r.employment_status or "Active"
    if status not in ("Active", "On Notice"):
        raise HTTPException(422, f"Employee is already {status}")
    check_version(r, payload.version)
    eff = payload.effective_date or rules.today()
    active = active_assignments(db, r.id, eff)
    before = {"employment_status": status}
    r.employment_status, r.status_reason, r.status_effective_date = "Inactive", payload.reason, eff
    sync_active(r)
    bump(r)
    audit(db, user, "resource", r.id, "deactivate", before, {"employment_status": "Inactive", "active_assignments_kept": len(active)},
          effective_date=eff, reason=payload.reason + (f": {payload.comments}" if payload.comments else ""), context=res_context(r))
    db.commit()
    return {"status": "Inactive", "id": r.id, "version": r.version, "active_assignments": len(active),
            "warnings": [f"{len(active)} active assignment(s) remain; release them in the Allocation Planner if the employee will not work on them"] if active else []}


class Separate(BaseModel):
    version: int
    date_of_exit: date
    reason: str = Field(min_length=1, max_length=200)
    comments: str | None = Field(default=None, max_length=2000)
    release_assignments: bool = False
    override_past: bool = False


@router.post('/resources/{rid}/separate')
def separate_resource(rid: int, payload: Separate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Status -> Separated. Active assignments are resolved through the standard release workflow from the day after
    exit (never earlier than the current week - history is not rewritten), in one transaction with the status change."""
    r = get_resource(db, rid)
    require_edit(db, user, r)
    status = r.employment_status or "Active"
    if status == "Separated":
        raise HTTPException(422, "Employee is already Separated")
    check_version(r, payload.version)
    allow = past_allowed(user, payload.override_past)
    check_dates(r.date_of_joining, payload.date_of_exit)
    eff = payload.date_of_exit + timedelta(days=1)
    release_from = eff if (allow or eff >= rules.current_week()) else rules.current_week()
    active = active_assignments(db, r.id, eff)
    future = db.scalar(select(func.sum(WPA.hours)).where(WPA.assignment_id.in_([a.id for a in active]), WPA.week_start >= release_from)) if active else 0
    if active and not payload.release_assignments:
        projects = {p.id: p.name for p in db.scalars(select(Project).where(Project.id.in_([a.project_id for a in active]))).all()}
        raise HTTPException(409, {"code": "active_assignments", "future_hours": future or 0, "release_from": release_from.isoformat(),
                                  "message": f"{len(active)} active assignment(s) with {future or 0:g} planned hours from {release_from.isoformat()} must be "
                                             "released before separation. Confirm the release to continue.",
                                  "assignments": [{"id": a.id, "project": projects.get(a.project_id), "role": a.role_name} for a in active],
                                  "errors": [{"error": f"{projects.get(a.project_id)} ({a.role_name or 'no role'})"} for a in active]})
    released = [release_core(db, user, a, release_from, "Employee separated", f"{r.employee_name} separated: {payload.reason}", allow) for a in active]
    before = {"employment_status": status, "date_of_exit": r.date_of_exit}
    r.employment_status, r.date_of_exit, r.status_reason, r.status_effective_date = "Separated", payload.date_of_exit, payload.reason, payload.date_of_exit
    sync_active(r)
    bump(r)
    audit(db, user, "resource", r.id, "separate", before,
          {"employment_status": "Separated", "date_of_exit": payload.date_of_exit, "assignments_released": len(released),
           "hours_released": sum(x["released_hours"] for x in released)},
          effective_date=payload.date_of_exit, reason=payload.reason + (f": {payload.comments}" if payload.comments else ""), context=res_context(r))
    db.commit()
    return {"status": "Separated", "id": r.id, "version": r.version, "assignments_released": len(released),
            "hours_released": sum(x["released_hours"] for x in released), "release_from": release_from}


# ---------- delete (separate, dependency-checked) ----------
def dependencies(db, r):
    today = rules.today()
    assignments = db.scalars(select(RPA).where(RPA.resource_id == r.id)).all()
    ids = [a.id for a in assignments]
    planned = db.scalar(select(func.count()).select_from(WPA).where(WPA.assignment_id.in_(ids))) if ids else 0
    actual = db.scalar(select(func.count()).select_from(WeeklyActualHours).where(WeeklyActualHours.assignment_id.in_(ids))) if ids else 0
    managed = db.scalar(select(func.count()).select_from(Resource).where(
        (Resource.reporting_manager_id == r.id) | (Resource.delivery_manager_id == r.id) | (Resource.resource_manager_id == r.id))) or 0
    active = len(active_assignments(db, r.id, today))
    reasons = []
    if active:
        reasons.append(f"{active} active project assignment(s) - release them through the assignment release workflow first")
    if len(assignments) - active > 0:
        reasons.append(f"{len(assignments) - active} historical project assignment(s)")
    if planned:
        reasons.append(f"{planned} weekly planned allocation record(s)")
    if actual:
        reasons.append(f"{actual} actual utilization record(s)")
    if managed:
        reasons.append(f"Reporting / delivery / resource manager of {managed} employee(s)")
    return {"active_assignments": active, "historical_assignments": len(assignments) - active, "planned_allocation_records": planned or 0,
            "actual_utilization_records": actual or 0, "timesheet_records": 0, "approval_records": 0, "manager_of": managed,
            "skills": db.scalar(select(func.count()).select_from(ResourceSkill).where(ResourceSkill.resource_id == r.id)) or 0,
            "profile_audit_records": db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.entity_type == "resource",
                                                                                               AuditLog.entity_id == str(r.id))) or 0,
            "eligible": not reasons, "blocking_reasons": reasons,
            "recommendation": None if not reasons else ("Mark the employee Inactive (Deactivate) or Separated instead - "
                                                         "their history must be preserved."),
            "note": "Timesheet and approval modules do not exist yet, so they hold no records. Profile audit records are kept even if the profile is deleted."}


@router.get('/resources/{rid}/dependencies')
def resource_dependencies(rid: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return dependencies(db, get_resource(db, rid))


@router.delete('/resources/{rid}')
def delete_resource(rid: int, version: int, reason: str = Query(min_length=1, max_length=500),
                    db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Controlled delete: only for profiles with no business history, only for roles with explicit Delete permission.
    Removes the profile plus its own profile data (skill links, designation history); never cascades to assignments,
    allocations, utilization or audit records (blocked instead)."""
    if user.role.name not in RESOURCE_DELETE_ROLES:
        deny("Deleting employee profiles requires explicit Delete permission (Super Administrator)")
    r = get_resource(db, rid)
    check_version(r, version)
    deps = dependencies(db, r)
    if not deps["eligible"]:
        raise HTTPException(409, {"code": "has_dependencies", "dependencies": deps,
                                  "message": "This employee cannot be deleted because historical or dependent records exist. " + deps["recommendation"],
                                  "errors": [{"error": x} for x in deps["blocking_reasons"]]})
    snapshot = resource_out(r, build_context(db))
    db.execute(sql_delete(ResourceSkill).where(ResourceSkill.resource_id == r.id))
    db.execute(sql_delete(ResourceDesignationHistory).where(ResourceDesignationHistory.resource_id == r.id))
    audit(db, user, "resource", r.id, "delete", snapshot, {"deleted": True}, effective_date=rules.today(), reason=reason, context=res_context(r))
    db.delete(r)
    db.commit()
    return {"status": "deleted", "id": rid, "name": snapshot["name"]}


# ---------- employee skills ----------
class SkillLink(BaseModel):
    skill_id: int
    proficiency: str | None = None
    years_experience: float | None = Field(default=None, ge=0, le=60)
    last_used: date | None = None
    is_primary: bool = False
    certification: str | None = Field(default=None, max_length=200)


class SkillLinks(BaseModel):
    skills: list[SkillLink] = Field(min_length=1, max_length=50)


def validate_link(db, link):
    check_enum(link.proficiency, PROFICIENCY, "Proficiency")
    if link.last_used and link.last_used > rules.today():
        raise HTTPException(422, "Last used date cannot be in the future")


def set_primary(db, rid, skill_id):
    for x in db.scalars(select(ResourceSkill).where(ResourceSkill.resource_id == rid, ResourceSkill.is_primary == True)).all():
        if x.skill_id != skill_id:
            x.is_primary = False


@router.get('/resources/{rid}/skills')
def resource_skills(rid: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    get_resource(db, rid)
    skills = {s.id: s for s in db.scalars(select(Skill)).all()}
    return [skill_view(x, skills) for x in db.scalars(select(ResourceSkill).where(ResourceSkill.resource_id == rid)).all()]


@router.post('/resources/{rid}/skills', status_code=201)
def add_skills(rid: int, payload: SkillLinks, db: Session = Depends(get_db), user: User = Depends(current_user)):
    r = get_resource(db, rid)
    require_edit(db, user, r)
    if (r.employment_status or "Active") == "Separated":
        raise HTTPException(422, "Separated employees are read-only")
    ids = [l.skill_id for l in payload.skills]
    if len(set(ids)) != len(ids):
        raise HTTPException(422, "Each skill can be added only once")
    if sum(1 for l in payload.skills if l.is_primary) > 1:
        raise HTTPException(422, "Only one primary skill is allowed")
    existing = {x.skill_id for x in db.scalars(select(ResourceSkill).where(ResourceSkill.resource_id == rid)).all()}
    added = []
    for l in payload.skills:
        s = db.get(Skill, l.skill_id)
        if not s:
            raise HTTPException(422, f"Skill {l.skill_id} does not exist in the Skill Master")
        if not s.active:
            raise HTTPException(422, f"Skill '{s.name}' is inactive")
        if l.skill_id in existing:
            raise HTTPException(409, f"{r.employee_name} already has the skill '{s.name}'")
        validate_link(db, l)
        if l.is_primary:
            set_primary(db, rid, l.skill_id)
        db.add(ResourceSkill(resource_id=rid, **l.model_dump()))
        added.append({**l.model_dump(), "name": s.name})
    audit(db, user, "resource", r.id, "skill_add", None, {"skills": added}, context=res_context(r))
    db.commit()
    return {"status": "added", "added": len(added)}


class SkillLinkUpdate(BaseModel):
    proficiency: str | None = None
    years_experience: float | None = Field(default=None, ge=0, le=60)
    last_used: date | None = None
    is_primary: bool | None = None
    certification: str | None = Field(default=None, max_length=200)


@router.put('/resources/{rid}/skills/{skill_id}')
def update_skill(rid: int, skill_id: int, payload: SkillLinkUpdate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    r = get_resource(db, rid)
    require_edit(db, user, r)
    if (r.employment_status or "Active") == "Separated":
        raise HTTPException(422, "Separated employees are read-only")
    link = db.get(ResourceSkill, (rid, skill_id))
    if not link:
        raise HTTPException(404, "This employee does not have that skill")
    sent = payload.model_fields_set
    if "proficiency" in sent:
        check_enum(payload.proficiency, PROFICIENCY, "Proficiency")
    if "last_used" in sent and payload.last_used and payload.last_used > rules.today():
        raise HTTPException(422, "Last used date cannot be in the future")
    before, after = {}, {}
    for f in ("proficiency", "years_experience", "last_used", "is_primary", "certification"):
        if f in sent and getattr(payload, f) != getattr(link, f):
            before[f], after[f] = getattr(link, f), getattr(payload, f)
            setattr(link, f, getattr(payload, f) if f != "is_primary" else bool(payload.is_primary))
    if after.get("is_primary"):
        set_primary(db, rid, skill_id)
    if not after:
        return {"status": "unchanged"}
    name = db.get(Skill, skill_id).name
    audit(db, user, "resource", r.id, "skill_update", {"skill": name, **before}, {"skill": name, **after}, context=res_context(r))
    db.commit()
    return {"status": "saved"}


@router.delete('/resources/{rid}/skills/{skill_id}')
def remove_skill(rid: int, skill_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Removes only the employee-skill association; the Skill Master record is untouched."""
    r = get_resource(db, rid)
    require_edit(db, user, r)
    if (r.employment_status or "Active") == "Separated":
        raise HTTPException(422, "Separated employees are read-only")
    link = db.get(ResourceSkill, (rid, skill_id))
    if not link:
        raise HTTPException(404, "This employee does not have that skill")
    s = db.get(Skill, skill_id)
    before = {"skill": s.name, "proficiency": link.proficiency, "years_experience": link.years_experience, "is_primary": link.is_primary}
    db.delete(link)
    audit(db, user, "resource", r.id, "skill_remove", before, {"removed": s.name}, context=res_context(r))
    db.commit()
    return {"status": "removed"}


# ---------- Skill Master ----------
def require_master_admin(user):
    if user.role.name not in ADMIN:
        deny("Only Super Administrators and Resource Managers can manage master data")


@router.get('/skills')
def list_skills(include_inactive: bool = True, db: Session = Depends(get_db), user: User = Depends(current_user)):
    usage = dict(db.execute(select(ResourceSkill.skill_id, func.count()).group_by(ResourceSkill.skill_id)).all())
    rows = db.scalars(select(Skill).order_by(Skill.name)).all()
    return [{"id": s.id, "name": s.name, "category": s.category, "description": s.description, "active": bool(s.active), "employees": usage.get(s.id, 0)}
            for s in rows if include_inactive or s.active]


class SkillIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    category: str | None = None
    description: str | None = Field(default=None, max_length=2000)


class SkillUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    category: str | None = None
    description: str | None = Field(default=None, max_length=2000)
    active: bool | None = None


def unique_name(db, model, name, exclude_id, label):
    q = select(model).where(func.lower(model.name) == name.strip().lower())
    if exclude_id:
        q = q.where(model.id != exclude_id)
    if db.scalar(q):
        raise HTTPException(409, f"{label} '{name.strip()}' already exists")


@router.post('/skills', status_code=201)
def create_skill(payload: SkillIn, db: Session = Depends(get_db), user: User = Depends(current_user)):
    require_master_admin(user)
    unique_name(db, Skill, payload.name, None, "Skill")
    check_enum(payload.category, SKILL_CATEGORIES, "Skill Category")
    s = Skill(name=payload.name.strip(), category=payload.category, description=payload.description, active=True)
    db.add(s)
    db.flush()
    audit(db, user, "skill", s.id, "create", None, payload.model_dump(), context={"name": s.name})
    db.commit()
    return {"id": s.id, "name": s.name}


@router.put('/skills/{sid}')
def update_skill_master(sid: int, payload: SkillUpdate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    require_master_admin(user)
    s = db.get(Skill, sid)
    if not s:
        raise HTTPException(404, "Skill not found")
    sent = payload.model_fields_set
    if "name" in sent and payload.name:
        unique_name(db, Skill, payload.name, sid, "Skill")
    if "category" in sent:
        check_enum(payload.category, SKILL_CATEGORIES, "Skill Category")
    before, after = {}, {}
    for f in ("name", "category", "description", "active"):
        if f in sent and getattr(payload, f) is not None or (f in sent and f in ("category", "description")):
            new = getattr(payload, f).strip() if f == "name" else getattr(payload, f)
            if new != getattr(s, f):
                before[f], after[f] = getattr(s, f), new
                setattr(s, f, new)
    if not after:
        return {"status": "unchanged"}
    audit(db, user, "skill", s.id, "update", before, after, context={"name": s.name})
    db.commit()
    return {"status": "saved"}


@router.post('/skills/{sid}/deactivate')
def deactivate_skill(sid: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Deactivation (not deletion): existing employee links stay; the skill can no longer be newly assigned."""
    require_master_admin(user)
    s = db.get(Skill, sid)
    if not s:
        raise HTTPException(404, "Skill not found")
    if not s.active:
        raise HTTPException(422, "Skill is already inactive")
    s.active = False
    used = db.scalar(select(func.count()).select_from(ResourceSkill).where(ResourceSkill.skill_id == sid)) or 0
    audit(db, user, "skill", s.id, "deactivate", {"active": True}, {"active": False, "employees_keeping_skill": used}, context={"name": s.name})
    db.commit()
    return {"status": "Inactive", "employees_keeping_skill": used}


# ---------- Designation Master ----------
@router.get('/designations')
def list_designations(include_inactive: bool = True, db: Session = Depends(get_db), user: User = Depends(current_user)):
    usage = dict(db.execute(select(Resource.designation_id, func.count()).where(Resource.designation_id.isnot(None)).group_by(Resource.designation_id)).all())
    return [{"id": d.id, "name": d.name, "description": d.description, "job_family": d.job_family, "level": d.level, "active": bool(d.active),
             "employees": usage.get(d.id, 0)} for d in db.scalars(select(Designation).order_by(Designation.name)).all() if include_inactive or d.active]


class DesignationIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    job_family: str | None = None
    level: str | None = Field(default=None, max_length=40)


class DesignationUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    job_family: str | None = None
    level: str | None = Field(default=None, max_length=40)
    active: bool | None = None


@router.post('/designations', status_code=201)
def create_designation(payload: DesignationIn, db: Session = Depends(get_db), user: User = Depends(current_user)):
    require_master_admin(user)
    unique_name(db, Designation, payload.name, None, "Designation")
    check_enum(payload.job_family, JOB_FAMILIES, "Job Family")
    d = Designation(name=payload.name.strip(), description=payload.description, job_family=payload.job_family, level=payload.level,
                    active=True, created_at=_now())
    db.add(d)
    db.flush()
    audit(db, user, "designation", d.id, "create", None, payload.model_dump(), context={"name": d.name})
    db.commit()
    return {"id": d.id, "name": d.name}


@router.put('/designations/{did}')
def update_designation(did: int, payload: DesignationUpdate, db: Session = Depends(get_db), user: User = Depends(current_user)):
    require_master_admin(user)
    d = db.get(Designation, did)
    if not d:
        raise HTTPException(404, "Designation not found")
    sent = payload.model_fields_set
    if "name" in sent and payload.name:
        unique_name(db, Designation, payload.name, did, "Designation")
    if "job_family" in sent:
        check_enum(payload.job_family, JOB_FAMILIES, "Job Family")
    before, after = {}, {}
    for f in ("name", "description", "job_family", "level", "active"):
        if f in sent and not (f in ("name", "active") and getattr(payload, f) is None):
            new = getattr(payload, f).strip() if f == "name" else getattr(payload, f)
            if new != getattr(d, f):
                before[f], after[f] = getattr(d, f), new
                setattr(d, f, new)
    if not after:
        return {"status": "unchanged"}
    audit(db, user, "designation", d.id, "update", before, after, context={"name": d.name})
    db.commit()
    return {"status": "saved"}


@router.post('/designations/{did}/deactivate')
def deactivate_designation(did: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Deactivation (not deletion): employees keep the designation; it can no longer be newly assigned."""
    require_master_admin(user)
    d = db.get(Designation, did)
    if not d:
        raise HTTPException(404, "Designation not found")
    if not d.active:
        raise HTTPException(422, "Designation is already inactive")
    d.active = False
    used = db.scalar(select(func.count()).select_from(Resource).where(Resource.designation_id == did)) or 0
    audit(db, user, "designation", d.id, "deactivate", {"active": True}, {"active": False, "employees_keeping_designation": used}, context={"name": d.name})
    db.commit()
    return {"status": "Inactive", "employees_keeping_designation": used}


# ---------- metadata ----------
@router.get('/resource-master/meta')
def resource_meta(db: Session = Depends(get_db), user: User = Depends(current_user)):
    def distinct(col):
        return sorted({v for v in db.scalars(select(col).distinct()).all() if v})
    editor = not is_view_only(user)
    return {"can_create": editor and user.role.name in ADMIN, "can_manage_masters": editor and user.role.name in ADMIN,
            "can_delete": editor and user.role.name in RESOURCE_DELETE_ROLES,
            "employment_statuses": EMPLOYMENT_STATUSES, "employment_types": EMPLOYMENT_TYPES, "job_families": JOB_FAMILIES,
            "skill_categories": SKILL_CATEGORIES, "proficiency_levels": PROFICIENCY, "status_reasons": STATUS_REASONS,
            "availability_values": ("Available", "Partially Available", "Allocated"),
            "locations": distinct(Resource.location), "departments": distinct(Resource.department),
            "business_units": distinct(Resource.business_unit), "employee_categories": distinct(Resource.employee_category)}
