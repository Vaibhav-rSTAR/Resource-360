"""Reports & Analytics (phase 1): R1 Resource Allocation, R2 Project / Client Allocation, R3 Resource Allocation Summary,
R4 Bench & Availability, R5 Over-allocation, R7 Demand vs Capacity.

Every report is derived from the stored weekly planned allocation records (no copies), exactly like the Heat Map and
Allocation Planner. Reports are read-only.

Output shape (shared by the screen and the Excel / CSV export):
    {key, title, columns:[{key,label,type,sum?,formula?}], periods:[{key,label,start,end,past,current}],
     period_type:'hours'|'pct'|None, rows:[{kind, cells:{}, periods:[...], children:[...], link?, flag?}],
     totals:{cells, periods} | None, tiles:[...], chart:{...} | None, notes:[...]}
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from sqlalchemy import select
from app.models import (Client, Project, Resource, Designation, Skill, ResourceSkill, ResourceProjectAssignment as RPA,
                        ContractualAllocationCommitment as CAC, WeeklyPlannedAllocation as WPA, ResourceDemand,
                        UserPortfolioAccess, User)
from app.services import allocation_rules as rules
from app.services import planning_horizon as horizon

REPORT_ROLES = {"Super Administrator", "Resource Manager", "Director of Delivery", "Executive Leadership", "PMO",
                "Delivery Manager", "Program Manager", "Project Manager"}
ORG_WIDE_REPORT_ROLES = {"Super Administrator", "Resource Manager", "Director of Delivery", "Executive Leadership", "PMO"}

CATALOG = [
    {"key": "resource-allocation", "code": "R1", "category": "Allocation", "phase": 1, "title": "Resource Allocation",
     "description": "What every person is planned on, week by week - resource totals with their assignments."},
    {"key": "project-allocation", "code": "R2", "category": "Allocation", "phase": 1, "title": "Project / Client Allocation",
     "description": "Who is staffed on each client and project, with project and client totals."},
    {"key": "allocation-summary", "code": "R3", "category": "Allocation", "phase": 1, "title": "Resource Allocation Summary",
     "description": "One line per person: capacity, planned hours, utilization and allocation status for the period."},
    {"key": "bench-availability", "code": "R4", "category": "Capacity & Availability", "phase": 1, "title": "Bench & Availability",
     "description": "Who is free now, partially available, or rolling off within the selected period."},
    {"key": "over-allocation", "code": "R5", "category": "Capacity & Availability", "phase": 1, "title": "Over-allocation",
     "description": "Every resource-week planned above capacity, with the contributing assignments."},
    {"key": "roll-offs", "code": "R6", "category": "Capacity & Availability", "phase": 2, "title": "Upcoming Roll-offs & Releases",
     "description": "Assignments ending or releasing in the period."},
    {"key": "demand-capacity", "code": "R7", "category": "Capacity & Availability", "phase": 1, "title": "Demand vs Capacity",
     "description": "Total planned demand against total capacity per week or month, with allocation status counts."},
    {"key": "planned-actual", "code": "R8", "category": "Utilization", "phase": 2, "title": "Planned vs Actual",
     "description": "Planned hours compared with actual hours and variance."},
    {"key": "billable-mix", "code": "R9", "category": "Utilization", "phase": 2, "title": "Billable vs Non-Billable",
     "description": "Billable mix of planned and actual hours."},
    {"key": "change-log", "code": "R10", "category": "Governance", "phase": 2, "title": "Allocation Change Log",
     "description": "What changed in allocations during a period, from the audit trail."},
    {"key": "data-quality", "code": "R11", "category": "Governance", "phase": 2, "title": "Data Quality Exceptions",
     "description": "Records that need attention: missing dates or Allocation %, hours past project end, duplicates."},
]
CATALOG_BY_KEY = {c["key"]: c for c in CATALOG}
STATUSES = ("Over-allocated", "Fully allocated", "Partially allocated", "On Bench")
CURRENT_EMPLOYMENT = ("Active", "On Notice")
EPS = 1e-9


@dataclass
class Filters:
    start: date
    end: date
    granularity: str = "week"                     # week | month
    client_ids: list = field(default_factory=list)
    project_ids: list = field(default_factory=list)
    resource_ids: list = field(default_factory=list)
    roles: list = field(default_factory=list)
    designation_ids: list = field(default_factory=list)
    departments: list = field(default_factory=list)
    locations: list = field(default_factory=list)
    billable: str = "All"                          # All | Billable | Non-Billable
    assignment_status: str = "Active"              # Active | Released | Cancelled | All
    employment: str = "Current"                    # Current | Separated | All
    allocation_status: list = field(default_factory=list)
    group_by: str = "none"                         # R7: none | department | designation

    def assignment_filtered(self):
        return bool(self.client_ids or self.project_ids or self.roles or self.billable != "All")


def allocation_status(planned: float, capacity: float) -> str:
    if planned <= EPS:
        return "On Bench"
    if planned > capacity + EPS:
        return "Over-allocated"
    if abs(planned - capacity) <= EPS:
        return "Fully allocated"
    return "Partially allocated"


def _r1(x):
    return round(x + 0.0, 1)


# ---------------------------------------------------------------- scope
def portfolio_project_ids(db, user: User):
    """None = organization-wide; otherwise the set of project ids the user may report on."""
    role = user.role.name
    if role in ORG_WIDE_REPORT_ROLES or getattr(user, "view_only", False):   # view-only accounts see the whole organization
        return None
    ids = set()
    scopes = db.scalars(select(UserPortfolioAccess).where(UserPortfolioAccess.user_id == user.id)).all()
    client_ids = {s.client_id for s in scopes if s.client_id}
    ids |= {s.project_id for s in scopes if s.project_id}
    for p in db.scalars(select(Project)).all():
        if p.client_id in client_ids or p.project_manager_user_id == user.id or p.delivery_manager_user_id == user.id:
            ids.add(p.id)
    return ids


# ---------------------------------------------------------------- periods
def plan_weeks(start: date, end: date):
    first = max(rules.week_start_of(start), horizon.first_week())
    last = min(rules.week_start_of(end), horizon.last_week())
    out, w = [], first
    while w <= last:
        out.append(w)
        w += timedelta(days=7)
    return out


def build_periods(weeks, granularity):
    cw = rules.current_week()
    if granularity != "month":
        return [{"key": w.isoformat(), "label": w.strftime("%d-%b-%y"), "start": w, "end": w + timedelta(days=6),
                 "past": w < cw, "current": w == cw, "workdays": 5} for w in weeks]
    months = {}
    for w in weeks:
        for i in range(5):
            d = w + timedelta(days=i)
            k = (d.year, d.month)
            m = months.setdefault(k, {"key": f"{d.year}-{d.month:02d}", "start": d, "end": d, "workdays": 0})
            m["start"], m["end"] = min(m["start"], d), max(m["end"], d)
            m["workdays"] += 1
    out = []
    for (y, mo), m in sorted(months.items()):
        full = date(y, mo, 1)
        partial = m["workdays"] < sum(1 for i in range(31) if (full + timedelta(days=i)).month == mo and (full + timedelta(days=i)).weekday() < 5)
        out.append({**m, "label": full.strftime("%b %Y") + (" (part)" if partial else ""),
                    "past": m["end"] < cw, "current": m["start"] <= rules.today() <= m["end"] + timedelta(days=2)})
    return out


def split_week(hours, week, window, granularity):
    """Distribute one week's hours over period buckets. Weekly: unchanged. Monthly: spread evenly over the working days
    the assignment covers that week (so a pro-rated partial week lands in the right month)."""
    if granularity != "month":
        return {week.isoformat(): hours}
    days = [week + timedelta(days=i) for i in range(5)]
    inside = [d for d in days if (window[0] is None or d >= window[0]) and (window[1] is None or d <= window[1])] or days
    per = hours / len(inside)
    out = defaultdict(float)
    for d in inside:
        out[f"{d.year}-{d.month:02d}"] += per
    return out


# ---------------------------------------------------------------- dataset
class Dataset:
    def __init__(self, db, user, f: Filters):
        self.f = f
        self._db = db
        self.scope = portfolio_project_ids(db, user)
        self.scoped = self.scope is not None
        self.today, self.cw = rules.today(), rules.current_week()
        self.weeks = plan_weeks(f.start, f.end)
        self.periods = build_periods(self.weeks, f.granularity)
        self.pkeys = [p["key"] for p in self.periods]
        self.clients = {c.id: c for c in db.scalars(select(Client)).all()}
        self.projects = {p.id: p for p in db.scalars(select(Project)).all()}
        self.designations = {d.id: d.name for d in db.scalars(select(Designation)).all()}
        skills = {s.id: s.name for s in db.scalars(select(Skill)).all()}
        self.skills = defaultdict(list)
        for rs in db.scalars(select(ResourceSkill)).all():
            if rs.skill_id in skills:
                self.skills[rs.resource_id].append((not rs.is_primary, skills[rs.skill_id]))
        cac = defaultdict(list)
        for c in db.scalars(select(CAC)).all():
            cac[c.assignment_id].append(c)
        self.cac = cac

        # resources (profile filters)
        res = []
        for r in db.scalars(select(Resource).order_by(Resource.employee_name)).all():
            st = r.employment_status or "Active"
            if f.employment == "Current" and st not in CURRENT_EMPLOYMENT:
                continue
            if f.employment == "Separated" and st != "Separated":
                continue
            if f.resource_ids and r.id not in f.resource_ids:
                continue
            if f.designation_ids and r.designation_id not in f.designation_ids:
                continue
            if f.departments and (r.department or "") not in f.departments:
                continue
            if f.locations and (r.location or "") not in f.locations:
                continue
            res.append(r)
        res_ids = {r.id for r in res}

        # assignments (scope + assignment filters)
        self.assignments = []
        for a in db.scalars(select(RPA)).all():
            if a.resource_id not in res_ids:
                continue
            if self.scoped and a.project_id not in self.scope:
                continue
            p = self.projects.get(a.project_id)
            if not p:
                continue
            if f.client_ids and p.client_id not in f.client_ids:
                continue
            if f.project_ids and p.id not in f.project_ids:
                continue
            if f.roles and (a.role_name or "") not in f.roles:
                continue
            if f.billable != "All" and (a.billable_classification or "") != f.billable:
                continue
            eff = "Active" if rules.active_on(a, self.today) else (a.lifecycle_status or "Active")
            if f.assignment_status != "All" and eff != f.assignment_status:
                continue
            a._eff_status = eff
            self.assignments.append(a)
        ids = {a.id for a in self.assignments}

        # hours: assignment -> period key -> hours ; assignment -> week -> hours
        self.week_hours = defaultdict(dict)
        self.hours = defaultdict(lambda: defaultdict(float))
        if self.weeks:
            q = select(WPA).where(WPA.week_start >= self.weeks[0], WPA.week_start <= self.weeks[-1], WPA.hours > 0)
            amap = {a.id: a for a in self.assignments}
            for w in db.scalars(q).all():
                if w.assignment_id not in ids:
                    continue
                a = amap[w.assignment_id]
                self.week_hours[a.id][w.week_start] = w.hours
                win = rules.effective_window(a, self.projects[a.project_id])
                for k, h in split_week(w.hours, w.week_start, win, f.granularity).items():
                    self.hours[a.id][k] += h

        self.by_res = defaultdict(list)
        for a in self.assignments:
            self.by_res[a.resource_id].append(a)
        # Which resources appear: with assignment-level filters or a portfolio scope, only resources that have a
        # matching assignment; otherwise every resource matching the profile filters (bench included).
        if f.assignment_filtered() or self.scoped:
            res = [r for r in res if self.by_res.get(r.id)]
        self.resources = res
        self.open_demand = [d for d in db.scalars(select(ResourceDemand)).all() if (d.status or "Open") == "Open"
                            and (not self.scoped or d.project_id in self.scope)]

    # -- helpers
    def last_planned_before(self, r, ref):
        """Last week before `ref` in which the resource had planned hours on any assignment in view (whole history)."""
        if not hasattr(self, "_last"):
            ids = [a.id for a in self.assignments]
            self._last = {}
            if ids:
                rows = self._db.execute(select(WPA.assignment_id, WPA.week_start).where(WPA.assignment_id.in_(ids), WPA.week_start < ref, WPA.hours > 0)).all()
                res_of = {a.id: a.resource_id for a in self.assignments}
                for aid, w in rows:
                    rid = res_of[aid]
                    if rid not in self._last or w > self._last[rid]:
                        self._last[rid] = w
        return self._last.get(r.id)

    def cap(self, r):
        return r.weekly_capacity_hours or 40

    def period_capacity(self, r, p):
        return self.cap(r) * p["workdays"] / 5

    def res_periods(self, r):
        tot = defaultdict(float)
        for a in self.by_res.get(r.id, []):
            for k, h in self.hours[a.id].items():
                tot[k] += h
        return [_r1(tot.get(k, 0)) for k in self.pkeys]

    def total_capacity(self, r):
        return sum(self.period_capacity(r, p) for p in self.periods)

    def pct(self, a):
        c = rules.commitment_for_week(self.cac.get(a.id, []), self.cw) or rules.commitment_for_week(self.cac.get(a.id, []), a.start_date or self.cw)
        return c.commitment_pct if c and c.commitment_pct is not None else None

    def client_name(self, a):
        return self.clients[self.projects[a.project_id].client_id].name

    def lifecycle(self, a):
        if a._eff_status == "Active" and a.lifecycle_status == "Released" and a.release_date:
            return f"Releases {a.release_date:%d-%b-%Y}"
        return a._eff_status

    def designation(self, r):
        return self.designations.get(r.designation_id, "")

    def skill_text(self, r):
        return ", ".join(n for _, n in sorted(self.skills.get(r.id, []))[:5])


# ---------------------------------------------------------------- column helpers
def col(key, label, type="text", **kw):
    return {"key": key, "label": label, "type": type, **kw}


def summary_tiles(ds, rows_status):
    counts = {s: 0 for s in STATUSES}
    for s in rows_status:
        counts[s] += 1
    return counts


def _flag(status):
    return {"Over-allocated": "over", "On Bench": "bench"}.get(status)


# ---------------------------------------------------------------- R1
def resource_allocation(ds: Dataset):
    rows, statuses = [], []
    tot_planned = tot_cap = 0.0
    for r in ds.resources:
        lst = sorted(ds.by_res.get(r.id, []), key=lambda a: (ds.client_name(a).lower(), ds.projects[a.project_id].name.lower(), a.role_name or ""))
        per = ds.res_periods(r)
        cap = ds.total_capacity(r)
        planned = sum(per)
        st = allocation_status(planned, cap)
        if ds.f.allocation_status and st not in ds.f.allocation_status:
            continue
        statuses.append(st)
        tot_planned += planned; tot_cap += cap
        children = []
        for a in lst:
            p = ds.projects[a.project_id]
            ap = [_r1(ds.hours[a.id].get(k, 0)) for k in ds.pkeys]
            children.append({"kind": "assignment", "link": {"page": "Allocation Planner", "assignment_id": a.id},
                             "cells": {"resource": "", "designation": "", "capacity": None, "client": ds.client_name(a), "project": p.name,
                                       "role": a.role_name or "", "billable": a.billable_classification or "", "pct": ds.pct(a),
                                       "start": a.start_date, "end": a.end_date, "status": ds.lifecycle(a), "total": _r1(sum(ap)), "util": None,
                                       "alloc_status": ""},
                             "periods": ap})
        rows.append({"kind": "resource", "link": {"page": "Resources", "resource_id": r.id}, "flag": _flag(st),
                     "cells": {"resource": r.employee_name, "designation": ds.designation(r), "capacity": ds.cap(r),
                               "client": f"{len(lst)} assignment(s)" if lst else "No assignment in view", "project": "", "role": "",
                               "billable": "", "pct": None, "start": None, "end": None, "status": r.employment_status or "Active",
                               "total": _r1(planned), "util": (planned / cap * 100) if cap else 0, "alloc_status": st},
                     "periods": per, "children": children})
    counts = summary_tiles(ds, statuses)
    columns = [col("resource", "Resource", frozen=True), col("designation", "Designation"), col("capacity", "Capacity (h/wk)", "hours"),
               col("client", "Client"), col("project", "Project"), col("role", "Role"), col("billable", "Billable"),
               col("pct", "Allocation %", "pct"), col("start", "Start Date", "date"), col("end", "End Date", "date"),
               col("status", "Status"), col("total", "Total Planned (h)", "hours", sum=True),
               col("util", "Utilization %", "pct", ratio=("total", "capacity_total")), col("alloc_status", "Allocation Status", "status")]
    tiles = [{"label": "Resources", "value": len(rows)}, {"label": "Assignments", "value": sum(len(x["children"]) for x in rows)},
             {"label": "Planned Hours", "value": _r1(tot_planned), "fmt": "hours"},
             {"label": "Utilization", "value": (tot_planned / tot_cap * 100) if tot_cap else 0, "fmt": "pct"},
             {"label": "Over-allocated", "value": counts["Over-allocated"], "tone": "over"},
             {"label": "On Bench", "value": counts["On Bench"], "tone": "bench"}]
    return {"columns": columns, "period_type": "hours", "rows": rows, "tiles": tiles, "capacity_total": tot_cap,
            "notes": ["Utilization % and Allocation Status are for the whole selected period (planned hours / capacity)."]}


# ---------------------------------------------------------------- R2
def project_allocation(ds: Dataset):
    by_proj = defaultdict(list)
    for a in ds.assignments:
        by_proj[a.project_id].append(a)
    res = {r.id: r for r in ds.resources}
    by_client = defaultdict(list)
    for pid in by_proj:
        by_client[ds.projects[pid].client_id].append(pid)
    rows, n_people = [], set()
    total = 0.0
    for cid in sorted(by_client, key=lambda c: ds.clients[c].name.lower()):
        c = ds.clients[cid]
        prows, cper = [], [0.0] * len(ds.pkeys)
        for pid in sorted(by_client[cid], key=lambda x: ds.projects[x].name.lower()):
            p = ds.projects[pid]
            arows, pper = [], [0.0] * len(ds.pkeys)
            for a in sorted(by_proj[pid], key=lambda a: (res[a.resource_id].employee_name.lower() if a.resource_id in res else "", a.role_name or "")):
                if a.resource_id not in res:
                    continue
                ap = [_r1(ds.hours[a.id].get(k, 0)) for k in ds.pkeys]
                pper = [x + y for x, y in zip(pper, ap)]
                n_people.add(a.resource_id)
                arows.append({"kind": "assignment", "link": {"page": "Allocation Planner", "assignment_id": a.id},
                              "cells": {"name": res[a.resource_id].employee_name, "status": ds.lifecycle(a), "start": a.start_date, "end": a.end_date,
                                        "role": a.role_name or "", "billable": a.billable_classification or "", "pct": ds.pct(a),
                                        "people": None, "total": _r1(sum(ap))}, "periods": ap})
            if not arows:
                continue
            cper = [x + y for x, y in zip(cper, pper)]
            prows.append({"kind": "project", "link": {"page": "Clients & Projects", "project_id": pid},
                          "cells": {"name": p.name, "status": p.status or "", "start": p.start_date, "end": p.end_date, "role": "", "billable": "",
                                    "pct": None, "people": len({a.resource_id for a in by_proj[pid] if a.resource_id in res}), "total": _r1(sum(pper))},
                          "periods": [_r1(x) for x in pper], "children": arows})
        if not prows:
            continue
        total += sum(cper)
        rows.append({"kind": "client", "link": {"page": "Clients & Projects", "client_id": cid},
                     "cells": {"name": c.name, "status": c.status or "", "start": c.start_date, "end": c.end_date, "role": "", "billable": "",
                               "pct": None, "people": sum(x["cells"]["people"] for x in prows), "total": _r1(sum(cper))},
                     "periods": [_r1(x) for x in cper], "children": prows})
    columns = [col("name", "Client / Project / Resource", frozen=True), col("status", "Status"), col("start", "Start Date", "date"),
               col("end", "End Date", "date"), col("role", "Role"), col("billable", "Billable"), col("pct", "Allocation %", "pct"),
               col("people", "Resources", "int"), col("total", "Total Planned (h)", "hours", sum=True)]
    tiles = [{"label": "Clients", "value": len(rows)}, {"label": "Projects", "value": sum(len(x["children"]) for x in rows)},
             {"label": "Resources", "value": len(n_people)}, {"label": "Planned Hours", "value": _r1(total), "fmt": "hours"}]
    return {"columns": columns, "period_type": "hours", "rows": rows, "tiles": tiles,
            "notes": ["Client and project rows show their dates and status; resource rows show the assignment dates and lifecycle."]}


# ---------------------------------------------------------------- R3
def allocation_summary(ds: Dataset):
    rows, statuses = [], []
    n = len(ds.periods) or 1
    tp = tc = 0.0
    for r in ds.resources:
        lst = ds.by_res.get(r.id, [])
        per = ds.res_periods(r)
        cap = ds.total_capacity(r)
        planned = sum(per)
        st = allocation_status(planned, cap)
        if ds.f.allocation_status and st not in ds.f.allocation_status:
            continue
        statuses.append(st); tp += planned; tc += cap
        projs = sorted({f"{ds.client_name(a)} / {ds.projects[a.project_id].name}" for a in lst if any(ds.hours[a.id].values()) or a._eff_status == "Active"})
        cw_h = sum(ds.week_hours[a.id].get(ds.cw, 0) for a in lst)
        rows.append({"kind": "resource", "link": {"page": "Resources", "resource_id": r.id}, "flag": _flag(st),
                     "cells": {"resource": r.employee_name, "designation": ds.designation(r), "department": r.department or "",
                               "location": r.location or "", "employment": r.employment_status or "Active", "capacity": ds.cap(r),
                               "assignments": len([a for a in lst if a._eff_status == "Active"]), "projects": "; ".join(projs),
                               "current_week": _r1(cw_h) if ds.cw in ds.weeks else None,
                               "planned": _r1(planned), "period_capacity": _r1(cap), "util": (planned / cap * 100) if cap else 0,
                               "avg_week": _r1(planned / max(len(ds.weeks), 1)), "available": _r1(max(cap - planned, 0)),
                               "alloc_status": st}})
    counts = summary_tiles(ds, statuses)
    columns = [col("resource", "Resource", frozen=True), col("designation", "Designation"), col("department", "Department"),
               col("location", "Location"), col("employment", "Employment Status"), col("capacity", "Capacity (h/wk)", "hours", sum=True),
               col("assignments", "Active Assignments", "int", sum=True), col("projects", "Clients / Projects", "wide"),
               col("current_week", "Current Week (h)", "hours", sum=True), col("planned", "Planned (h)", "hours", sum=True),
               col("period_capacity", "Capacity in Period (h)", "hours", sum=True),
               col("util", "Utilization %", "pct", ratio=("planned", "period_capacity")),
               col("avg_week", "Avg Hours / Week", "hours", sum=True), col("available", "Available (h)", "hours", sum=True),
               col("alloc_status", "Allocation Status", "status")]
    tiles = [{"label": "Resources", "value": len(rows)}, {"label": "Utilization", "value": (tp / tc * 100) if tc else 0, "fmt": "pct"}] + \
            [{"label": s, "value": counts[s], "tone": _flag(s) or ("full" if s == "Fully allocated" else "partial")} for s in STATUSES]
    return {"columns": columns, "period_type": None, "rows": rows, "tiles": tiles, "totals_row": True,
            "notes": ["Allocation Status: above 100% Over-allocated; exactly 100% Fully allocated; 1-99% Partially allocated; 0% On Bench "
                      "(planned hours / capacity over the selected period)."]}


# ---------------------------------------------------------------- R4
def bench_availability(ds: Dataset):
    rows = []
    ref = ds.cw if ds.cw in ds.weeks else (ds.weeks[0] if ds.weeks else ds.cw)
    counts = {"On Bench": 0, "Partially Available": 0, "Rolling off": 0}
    for r in ds.resources:
        lst = ds.by_res.get(r.id, [])
        cap = ds.cap(r)
        wk = {w: sum(ds.week_hours[a.id].get(w, 0) for a in lst) for w in ds.weeks}
        now = wk.get(ref, 0)
        free_weeks = sum(1 for w in ds.weeks if wk[w] <= EPS)
        avail = sum(max(cap - wk[w], 0) for w in ds.weeks)
        ends = []
        for a in lst:
            if a._eff_status != "Active":
                continue
            e = a.release_date if (a.lifecycle_status == "Released" and a.release_date) else a.end_date
            if e:
                ends.append((e, a))
        upcoming = sorted([(e, a) for e, a in ends if ds.f.start <= e <= ds.f.end], key=lambda x: x[0])
        if now <= EPS:
            category = "On Bench"
        elif now < cap - EPS:
            category = "Partially Available"
        elif upcoming:
            category = "Rolling off"
        else:
            continue
        counts[category] += 1
        # consecutive bench weeks up to the reference week (within the planning data we loaded)
        bench_weeks = None
        if now <= EPS:
            last = ds.last_planned_before(r, ref)
            bench_weeks = (ref - last).days // 7 if last else None
        first_free = next((w for w in ds.weeks if wk[w] <= EPS), None)
        nxt = upcoming[0] if upcoming else None
        rows.append({"kind": "resource", "link": {"page": "Resources", "resource_id": r.id}, "flag": "bench" if category == "On Bench" else None,
                     "cells": {"resource": r.employee_name, "designation": ds.designation(r), "skills": ds.skill_text(r),
                               "location": r.location or "", "category": category, "capacity": cap, "current_hours": _r1(now),
                               "current_util": now / cap * 100 if cap else 0, "available_now": _r1(max(cap - now, 0)),
                               "available_period": _r1(avail), "free_weeks": free_weeks, "first_free": first_free,
                               "next_rolloff": nxt[0] if nxt else None,
                               "rolloff_project": f"{ds.client_name(nxt[1])} / {ds.projects[nxt[1].project_id].name}" if nxt else "",
                               "bench_weeks": bench_weeks}})
    order = {"On Bench": 0, "Partially Available": 1, "Rolling off": 2}
    rows.sort(key=lambda x: (order[x["cells"]["category"]], -(x["cells"]["available_now"] or 0), x["cells"]["resource"].lower()))
    columns = [col("resource", "Resource", frozen=True), col("designation", "Designation"), col("skills", "Skills", "wide"), col("location", "Location"),
               col("category", "Availability", "status"), col("capacity", "Capacity (h/wk)", "hours"),
               col("current_hours", f"Planned {ref:%d-%b} (h)", "hours", sum=True), col("current_util", f"Utilization {ref:%d-%b}", "pct"),
               col("available_now", f"Available {ref:%d-%b} (h)", "hours", sum=True), col("available_period", "Available in Period (h)", "hours", sum=True),
               col("free_weeks", "Free Weeks in Period", "int"), col("first_free", "First Free Week", "date"),
               col("next_rolloff", "Next Roll-off", "date"), col("rolloff_project", "Rolling off From"), col("bench_weeks", "Weeks on Bench", "int")]
    tiles = [{"label": "On Bench", "value": counts["On Bench"], "tone": "bench"},
             {"label": "Partially Available", "value": counts["Partially Available"], "tone": "partial"},
             {"label": "Rolling off in Period", "value": counts["Rolling off"]},
             {"label": f"Available Hours {ref:%d-%b}", "value": _r1(sum(x["cells"]["available_now"] for x in rows)), "fmt": "hours"}]
    return {"columns": columns, "period_type": None, "rows": rows, "tiles": tiles, "totals_row": True,
            "notes": [f"Availability is measured in the week of {ref:%d-%b-%Y}. 'Rolling off' = fully allocated now, with an assignment "
                      "ending or releasing inside the selected period. Weeks on Bench = weeks since the resource last had planned hours "
                      "(blank when there is no allocation history)."]}


# ---------------------------------------------------------------- R5
def over_allocation(ds: Dataset):
    rows, people, total_over = [], set(), 0.0
    for r in ds.resources:
        lst = ds.by_res.get(r.id, [])
        cap = ds.cap(r)
        children = []
        for w in ds.weeks:
            contrib = [(a, ds.week_hours[a.id].get(w, 0)) for a in lst if ds.week_hours[a.id].get(w, 0)]
            planned = sum(h for _, h in contrib)
            if planned <= cap + EPS:
                continue
            total_over += planned - cap
            children.append({"kind": "week", "flag": "over",
                             "cells": {"resource": "", "week": w, "planned": _r1(planned), "capacity": cap, "over": _r1(planned - cap),
                                       "util": planned / cap * 100, "assignments": "; ".join(
                                           f"{ds.client_name(a)} / {ds.projects[a.project_id].name} ({h:g}h)" for a, h in sorted(contrib, key=lambda x: -x[1]))}})
        if not children:
            continue
        people.add(r.id)
        over = sum(c["cells"]["over"] for c in children)
        rows.append({"kind": "resource", "link": {"page": "Resources", "resource_id": r.id}, "flag": "over",
                     "cells": {"resource": r.employee_name, "week": None, "planned": _r1(sum(c["cells"]["planned"] for c in children)),
                               "capacity": None, "over": _r1(over), "util": None, "assignments": f"{len(children)} over-allocated week(s)"},
                     "children": children})
    rows.sort(key=lambda x: -x["cells"]["over"])
    columns = [col("resource", "Resource", frozen=True), col("week", "Week", "date"), col("planned", "Planned (h)", "hours", sum=True),
               col("capacity", "Capacity (h)", "hours"), col("over", "Hours Over", "hours", sum=True), col("util", "Utilization %", "pct"),
               col("assignments", "Contributing Assignments", "wide")]
    tiles = [{"label": "Resources Over-allocated", "value": len(people), "tone": "over"},
             {"label": "Over-allocated Weeks", "value": sum(len(x["children"]) for x in rows)},
             {"label": "Total Hours Over", "value": _r1(total_over), "fmt": "hours", "tone": "over"}]
    return {"columns": columns, "period_type": None, "rows": rows, "tiles": tiles, "totals_row": True,
            "notes": ["A week is over-allocated when the resource's planned hours across all assignments in view exceed weekly capacity."]}


# ---------------------------------------------------------------- R7
def demand_capacity(ds: Dataset):
    gb = ds.f.group_by
    def group_of(r):
        if gb == "department":
            return r.department or "(No department)"
        if gb == "designation":
            return ds.designation(r) or "(No designation)"
        return None
    per_res = {r.id: ds.res_periods(r) for r in ds.resources}
    demand = defaultdict(float)
    for d in ds.open_demand:
        for p in ds.periods:
            lo, hi = max(p["start"], d.needed_from), min(p["end"], d.needed_to or p["end"])
            if lo <= hi:
                days = sum(1 for i in range((hi - lo).days + 1) if (lo + timedelta(days=i)).weekday() < 5)
                demand[p["key"]] += (d.hours_per_week or 40) * (d.quantity or 1) * days / 5

    def bucket(resources, i, p):
        capv = sum(ds.period_capacity(r, p) for r in resources)
        planned = sum(per_res[r.id][i] for r in resources)
        st = [allocation_status(per_res[r.id][i], ds.period_capacity(r, p)) for r in resources]
        over = sum(max(per_res[r.id][i] - ds.period_capacity(r, p), 0) for r in resources)
        avail = sum(max(ds.period_capacity(r, p) - per_res[r.id][i], 0) for r in resources)
        return {"period": p["label"], "headcount": len(resources), "capacity": _r1(capv), "planned": _r1(planned),
                "available": _r1(avail), "over_hours": _r1(over), "util": planned / capv * 100 if capv else 0,
                "over": st.count("Over-allocated"), "full": st.count("Fully allocated"), "partial": st.count("Partially allocated"),
                "bench": st.count("On Bench")}
    rows = []
    groups = defaultdict(list)
    if gb != "none":
        for r in ds.resources:
            groups[group_of(r)].append(r)
    for i, p in enumerate(ds.periods):
        cells = bucket(ds.resources, i, p)
        cells["open_demand"] = _r1(demand.get(p["key"], 0))
        row = {"kind": "period", "flag": "current" if p["current"] else ("past" if p["past"] else None), "cells": cells}
        if gb != "none":
            row["children"] = [{"kind": "group", "cells": {**bucket(rs, i, p), "period": g, "open_demand": None}}
                               for g, rs in sorted(groups.items(), key=lambda x: x[0].lower())]
        rows.append(row)
    tc = sum(x["cells"]["capacity"] for x in rows); tp = sum(x["cells"]["planned"] for x in rows)
    columns = [col("period", "Week" if ds.f.granularity != "month" else "Month", frozen=True), col("headcount", "Headcount", "int"),
               col("capacity", "Capacity (h)", "hours", sum=True), col("planned", "Planned Demand (h)", "hours", sum=True),
               col("available", "Available (h)", "hours", sum=True), col("over_hours", "Over-allocated (h)", "hours", sum=True),
               col("util", "Utilization %", "pct", ratio=("planned", "capacity")), col("over", "Over-allocated", "int"),
               col("full", "Fully Allocated", "int"), col("partial", "Partially Allocated", "int"), col("bench", "On Bench", "int"),
               col("open_demand", "Open Demand (h)", "hours", sum=True)]
    tiles = [{"label": "Headcount", "value": len(ds.resources)}, {"label": "Capacity", "value": _r1(tc), "fmt": "hours"},
             {"label": "Planned Demand", "value": _r1(tp), "fmt": "hours"},
             {"label": "Utilization", "value": tp / tc * 100 if tc else 0, "fmt": "pct"},
             {"label": "Available", "value": _r1(sum(x["cells"]["available"] for x in rows)), "fmt": "hours"}]
    chart = {"type": "demand-capacity", "data": [{"label": x["cells"]["period"], "capacity": x["cells"]["capacity"], "planned": x["cells"]["planned"],
                                                  "available": x["cells"]["available"], "over": x["cells"]["over_hours"]} for x in rows]}
    return {"columns": columns, "period_type": None, "rows": rows, "tiles": tiles, "chart": chart, "totals_row": True,
            "notes": ["Capacity = weekly capacity of every resource in view (monthly: pro-rated by working days). Planned demand = planned "
                      "weekly hours. Open demand = unfilled resource requests (none until Demand Planning is in use)."]}


BUILDERS = {"resource-allocation": resource_allocation, "project-allocation": project_allocation, "allocation-summary": allocation_summary,
            "bench-availability": bench_availability, "over-allocation": over_allocation, "demand-capacity": demand_capacity}


def run_report(db, user, key, f: Filters):
    ds = Dataset(db, user, f)
    out = BUILDERS[key](ds)
    meta = CATALOG_BY_KEY[key]
    periods = [{k: v for k, v in p.items() if k != "workdays"} for p in ds.periods] if out.get("period_type") else []
    if not out.get("period_type"):
        for r in out["rows"]:
            r.pop("periods", None)
    # totals: sum columns over top-level rows; period totals too
    totals = None
    sum_keys = [c["key"] for c in out["columns"] if c.get("sum")]
    if out["rows"] and (sum_keys or periods):
        tc = {k: _r1(sum((r["cells"].get(k) or 0) for r in out["rows"])) for k in sum_keys}
        for c in out["columns"]:
            if c.get("ratio"):
                num, den = c["ratio"]
                d = out.get(den) if den in out else tc.get(den)
                tc[c["key"]] = (tc.get(num, 0) / d * 100) if d else 0
        tp = [_r1(sum(r["periods"][i] for r in out["rows"])) for i in range(len(periods))] if periods else []
        totals = {"cells": tc, "periods": tp}
    out.pop("capacity_total", None)
    return {"key": key, "code": meta["code"], "title": meta["title"], "description": meta["description"],
            "generated_at": rules.today().isoformat(), "scoped": ds.scoped, "current_week": ds.cw.isoformat(),
            "period_start": ds.weeks[0].isoformat() if ds.weeks else None,
            "period_end": (ds.weeks[-1] + timedelta(days=6)).isoformat() if ds.weeks else None,
            "granularity": f.granularity, "periods": periods, **out, "totals": totals}
