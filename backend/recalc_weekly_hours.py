"""Controlled recalculation of weekly planned hours from Allocation % (contractual commitment) and assignment dates.

Usage (from backend/):
    python recalc_weekly_hours.py                          # PREVIEW (default) - writes nothing
    python recalc_weekly_hours.py --commit --user EMAIL    # apply in ONE transaction, one audit entry per assignment
Options: --from-week YYYY-MM-DD  only recalculate weeks starting on/after this date (default: whole assignment period)
         --keep-outside          keep hours in weeks outside the assignment dates (default: set them to 0)
         --report PATH

Rule: hours for a week = sum over its working days (Mon-Fri) inside [start date, end date] of
      capacity x Allocation % in effect that day / 5, rounded to 0.5h (app/services/allocation_rules.py).
Assignments are skipped (and reported) when they have no start or end date, no Allocation % for part of the period,
or are Cancelled. Weeks outside the planning horizon are never touched. Assignment records, Allocation % values,
dates, roles and actual hours are never modified.
"""
import argparse, json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from sqlalchemy import select
from app.db import SessionLocal
from app.models import (Client, Project, Resource, ResourceProjectAssignment as RPA, ContractualAllocationCommitment as CAC,
                        WeeklyPlannedAllocation as WPA, WeeklyActualHours, User, AuditLog)
from app.services import allocation_rules as rules
from app.api.planner import horizon_weeks


def iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def plan(db, from_week, keep_outside):
    projects = {p.id: p for p in db.scalars(select(Project)).all()}
    clients = {c.id: c for c in db.scalars(select(Client)).all()}
    people = {r.id: r for r in db.scalars(select(Resource)).all()}
    commitments, weekly = defaultdict(list), defaultdict(dict)
    for c in db.scalars(select(CAC)).all():
        commitments[c.assignment_id].append(c)
    for w in db.scalars(select(WPA)).all():
        weekly[w.assignment_id][w.week_start] = w.hours
    cw = rules.current_week()
    out = []
    for a in db.scalars(select(RPA).order_by(RPA.id)).all():
        p, r = projects[a.project_id], people[a.resource_id]
        rec = {"assignment_id": a.id, "client": clients[p.client_id].name if p.client_id in clients else None, "project": p.name,
               "resource": r.employee_name, "role": a.role_name, "lifecycle": a.lifecycle_status, "start": a.start_date, "end": a.end_date,
               "changes": [], "skipped": None}
        cs = commitments.get(a.id, [])
        if a.lifecycle_status == "Cancelled":
            rec["skipped"] = "assignment is Cancelled"
        elif not a.start_date or not a.end_date:
            rec["skipped"] = "no assignment start and/or end date"
        elif not cs or all(c.commitment_pct is None for c in cs):
            rec["skipped"] = "no Allocation %"
        if rec["skipped"]:
            out.append(rec)
            continue
        cap = r.weekly_capacity_hours or 40
        current = weekly.get(a.id, {})
        target, gaps = {}, []
        for w in horizon_weeks(a.start_date, a.end_date):
            if from_week and w < from_week:
                continue
            h = rules.commitment_hours_for_week(w, a.start_date, a.end_date, cs, cap)
            if h is None:
                gaps.append(w)
            else:
                target[w] = h
        if gaps:
            rec["skipped"] = f"no Allocation % for part of the period ({len(gaps)} week(s), e.g. {gaps[0]})"
            out.append(rec)
            continue
        if not keep_outside:
            for w, h in current.items():
                outside = w + timedelta(days=6) < a.start_date or w > a.end_date
                if outside and h and (not from_week or w >= from_week) and horizon_weeks(w, w):
                    target[w] = 0
        for w in sorted(target):
            old = current.get(w, 0) or 0
            if abs(old - target[w]) > 1e-9:
                rec["changes"].append({"week": w, "from": old, "to": target[w], "past": w < cw})
        out.append(rec)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--commit", action="store_true")
    ap.add_argument("--user", default=None)
    ap.add_argument("--from-week", default=None)
    ap.add_argument("--keep-outside", action="store_true")
    ap.add_argument("--report", default=None)
    args = ap.parse_args()
    from_week = rules.week_start_of(date.fromisoformat(args.from_week)) if args.from_week else None
    db = SessionLocal()
    try:
        actual_before = db.query(WeeklyActualHours).count()
        hours_before = sum(w.hours for w in db.query(WPA).all())
        recs = plan(db, from_week, args.keep_outside)
        changed = [r for r in recs if r["changes"]]
        cells = [c for r in changed for c in r["changes"]]
        summary = {"mode": "COMMIT" if args.commit else "PREVIEW (nothing written)", "run_at": datetime.now().isoformat(timespec="seconds"),
                   "from_week": iso(from_week), "keep_outside": args.keep_outside, "assignments_reviewed": len(recs),
                   "assignments_changed": len(changed), "assignments_already_correct": sum(1 for r in recs if not r["skipped"] and not r["changes"]),
                   "assignments_skipped": sum(1 for r in recs if r["skipped"]), "skip_reasons": Counter(r["skipped"].split(" (")[0] for r in recs if r["skipped"]),
                   "weeks_changed": len(cells), "past_weeks_changed": sum(1 for c in cells if c["past"]),
                   "weeks_set_to_zero_outside_dates": sum(1 for c in cells if c["to"] == 0),
                   "planned_hours_before": hours_before, "planned_hours_after": round(hours_before + sum(c["to"] - c["from"] for c in cells), 1)}
        if args.commit:
            actor = db.scalar(select(User).where(User.email == args.user)) if args.user else None
            if not actor:
                raise SystemExit("STOP: --user EMAIL of an existing user is required with --commit. Nothing was changed.")
            now = datetime.now(timezone.utc)
            for r in changed:
                rows = {w.week_start: w for w in db.scalars(select(WPA).where(WPA.assignment_id == r["assignment_id"])).all()}
                for c in r["changes"]:
                    row = rows.get(c["week"])
                    if c["to"] == 0:
                        if row:
                            db.delete(row)                 # zero hours = no allocation row (history kept in the audit log)
                    elif row:
                        row.hours = c["to"]
                    else:
                        db.add(WPA(assignment_id=r["assignment_id"], week_start=c["week"], hours=c["to"]))
                a = db.get(RPA, r["assignment_id"])
                a.version, a.updated_at = (a.version or 1) + 1, now
                db.add(AuditLog(actor_user_id=actor.id, entity_type="resource_project_assignment", entity_id=str(a.id), action="recalc_hours",
                                before_json=json.dumps({"weeks": [{"week": c["week"], "hours": c["from"]} for c in r["changes"]]}, default=iso),
                                after_json=json.dumps({"weeks": [{"week": c["week"], "hours": c["to"]} for c in r["changes"]],
                                                       "rule": "capacity x Allocation % x working days in [start, end] / 5",
                                                       "context": {"client": r["client"], "project": r["project"], "resource": r["resource"], "role": r["role"]}}, default=iso),
                                effective_date=from_week, reason="Weekly hours recalculated from Allocation % and assignment dates"))
            db.flush()
            if db.query(WeeklyActualHours).count() != actual_before:
                db.rollback()
                raise SystemExit("STOP: actual hours changed; rolled back.")
            db.commit()
            summary["audit_user"] = actor.email
            summary["planned_hours_after"] = round(sum(w.hours for w in db.query(WPA).all()), 1)
        out = Path(args.report or f"recalc-report-{datetime.now():%Y%m%d-%H%M%S}.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"summary": summary, "assignments": recs}, indent=1, default=iso), encoding="utf-8")
        print(json.dumps(summary, indent=1, default=iso))
        print(f"Report: {out.resolve()}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
