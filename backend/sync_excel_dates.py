"""Controlled sync: Commit % and Start/End dates from the Excel 'Current Project Allocation' tab.

Usage (from backend/):
    python sync_excel_dates.py "<workbook.xlsx>"                  # PREVIEW only (default) - writes nothing
    python sync_excel_dates.py "<workbook.xlsx>" --commit         # apply in ONE transaction
Options: --sheet NAME (default 'Current Project Allocation'), --user EMAIL (audit actor, default first Resource Manager),
         --report PATH (default sync-report-<timestamp>.json, plus a .md summary next to it)

Rules (user story R360-AP-XX + decisions of 2026-12-02):
- Records are matched on client + project + employee name (+ role when one employee has several roles on a project);
  never on row position. Nothing is created or deleted.
- Resource Start/End = the dates on that person's row ("Project Start date / Project End Date" vary per person and are
  the allocation period). Source dates are used even when they fall outside the current project dates.
- Project dates are aligned to the resource rows of that project in the tab: earliest start -> latest end
  (non-date values such as 'On Hold' are ignored). Client dates are aligned to the span of the client's projects.
- Commit % (contractual / SoW) is taken from 'Allocation %age'; blank source values never clear an existing value.
  Assignments whose commitment was changed in Resource360 with effective dates are reported, not overwritten.
- Dates set in Resource360 that differ from the source are kept and reported (not overwritten).
- Weekly planned hours, actual hours, roles, billability and employee details are never modified.
- Every changed record gets an audit entry (entity, previous / new values, source sheet + row, actor, timestamp).
"""
import argparse, json, re, sys, unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from openpyxl import load_workbook
from sqlalchemy import select
from app.db import SessionLocal
from app.models import (Client, Project, Resource, ResourceProjectAssignment as RPA, ContractualAllocationCommitment as CAC,
                        WeeklyPlannedAllocation as WPA, WeeklyActualHours, User, Role, AuditLog)
from app.services import allocation_rules as rules

REQUIRED = {1: "Client", 2: "Project", 4: "Project Start date", 5: "Project End Date", 6: "Roles", 7: "Employee Name", 9: "Allocation %age"}
PLACEHOLDER_NAMES = {"no names & roles", "no name", "tbd"}


def norm(v):
    return None if v is None else (re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(v))).strip() or None)


def key(v):
    n = norm(v)
    return n.casefold() if n else None


def as_date(v):
    return v.date() if isinstance(v, datetime) else None


def iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def read_source(path, sheet):
    wb = load_workbook(path, data_only=True)
    if sheet not in wb.sheetnames:
        raise SystemExit(f"STOP: worksheet {sheet!r} not found (sheets: {wb.sheetnames}). Nothing was changed.")
    ws = wb[sheet]
    bad = [f"column {c}: expected {name!r}, found {norm(ws.cell(1, c).value)!r}" for c, name in REQUIRED.items() if norm(ws.cell(1, c).value) != name]
    if bad:
        raise SystemExit("STOP: required columns missing or renamed - " + "; ".join(bad) + ". Nothing was changed.")
    merged = {}
    for rng in ws.merged_cells.ranges:
        if rng.min_col == 1 and rng.max_col == 1:
            for r in range(rng.min_row, rng.max_row + 1):
                merged[r] = ws.cell(rng.min_row, 1).value
    rows = []
    for r in range(3, ws.max_row + 1):
        if ws.cell(r, 2).value is None:
            continue
        s_raw, e_raw, p_raw = ws.cell(r, 4).value, ws.cell(r, 5).value, ws.cell(r, 9).value
        rows.append({"row": r, "client": norm(merged.get(r) or ws.cell(r, 1).value), "project": norm(ws.cell(r, 2).value),
                     "role": norm(ws.cell(r, 6).value), "employee": norm(ws.cell(r, 7).value),
                     "start": as_date(s_raw), "end": as_date(e_raw), "start_raw": s_raw, "end_raw": e_raw, "pct_raw": p_raw})
    return rows


def source_pct(raw):
    """Excel stores 0.5 for 50%; values above 1.5 are taken as already being percentages."""
    if raw is None:
        return None, "Commit % blank in source (existing value kept)"
    if not isinstance(raw, (int, float)):
        return None, f"Commit % not numeric in source ({raw!r})"
    pct = round(float(raw) * 100, 2) if float(raw) <= 1.5 else round(float(raw), 2)
    if not 0 <= pct <= 100:
        return None, f"Commit % out of range in source ({raw!r})"
    return pct, None


def plan(db, rows, today):
    clients = {c.id: c for c in db.scalars(select(Client)).all()}
    projects = {p.id: p for p in db.scalars(select(Project)).all()}
    people = {r.id: r for r in db.scalars(select(Resource)).all()}
    commitments = defaultdict(list)
    for c in db.scalars(select(CAC)).all():
        commitments[c.assignment_id].append(c)
    assignments = db.scalars(select(RPA)).all()
    proj_idx = {(key(clients[p.client_id].name), key(p.name)): p for p in projects.values() if p.client_id in clients}
    by_full, by_emp = defaultdict(list), defaultdict(list)
    for a in assignments:
        p = projects[a.project_id]
        c = clients.get(p.client_id)
        k3 = (key(c.name if c else None), key(p.name), key(people[a.resource_id].employee_name))
        by_full[k3 + (key(a.role_name),)].append(a)
        by_emp[k3].append(a)

    recs, matched = [], Counter()
    for x in rows:
        rec = {k: x[k] for k in ("row", "client", "project", "role", "employee", "start", "end")}
        rec.update(issues=[], notes=[], changes={})
        if not x["employee"] or key(x["employee"]) in PLACEHOLDER_NAMES:
            rec["issues"].append("no employee name in source - cannot be matched")
        if not x["client"]:
            rec["issues"].append("no client in source - cannot be matched")
        if x["start_raw"] is not None and not x["start"]:
            rec["issues"].append(f"start date is not a date in source ({x['start_raw']!r})")
        if x["end_raw"] is not None and not x["end"]:
            rec["issues"].append(f"end date is not a date in source ({x['end_raw']!r}) - end date not updated")
        if x["start"] and x["end"] and x["end"] < x["start"]:
            rec["issues"].append("end date before start date in source - dates not updated")
        pct, pct_issue = source_pct(x["pct_raw"])
        if pct_issue:
            (rec["notes"] if "blank" in pct_issue else rec["issues"]).append(pct_issue)
        rec["source_pct"] = pct
        if any("cannot be matched" in i for i in rec["issues"]):
            rec["status"] = "unmatched"
            recs.append(rec)
            continue
        k3 = (key(x["client"]), key(x["project"]), key(x["employee"]))
        cand = by_full.get(k3 + (key(x["role"]),)) or []
        if not cand:
            alt = by_emp.get(k3, [])
            if len(alt) == 1:
                cand = alt
                rec["notes"].append(f"matched without role (app role {alt[0].role_name!r}, source role {x['role']!r})")
            elif len(alt) > 1:
                rec["issues"].append("employee has several assignments on this project and the role does not identify one")
        if not cand:
            if not proj_idx.get(k3[:2]):
                rec["issues"].append("client/project not found in Clients & Projects")
            else:
                rec["issues"].append("no matching resource assignment in the app")
            rec["status"] = "unmatched"
            recs.append(rec)
            continue
        if len(cand) > 1:
            rec["issues"].append("more than one app assignment matches")
            rec["status"] = "review"
            recs.append(rec)
            continue
        a = cand[0]
        matched[a.id] += 1
        rec.update(assignment_id=a.id, app_start=a.start_date, app_end=a.end_date, lifecycle=a.lifecycle_status)
        # dates
        dates_ok = not any("dates not updated" in i for i in rec["issues"])
        for field, src in (("start_date", x["start"]), ("end_date", x["end"])):
            cur = getattr(a, field)
            if not dates_ok or src is None or src == cur:
                continue
            if cur is not None:
                rec["issues"].append(f"{field.replace('_', ' ')} {cur} was set in Resource360 and differs from source {src} - kept")
            else:
                rec["changes"][field] = {"from": cur, "to": src}
        # commit %
        cs = commitments.get(a.id, [])
        cur_c = rules.commitment_for_week(cs, rules.week_start_of(today))
        cur_pct = cur_c.commitment_pct if cur_c else None
        rec["app_pct"] = cur_pct
        if pct is not None and (cur_pct is None or abs(cur_pct - pct) > 1e-9):
            if len(cs) > 1:
                rec["issues"].append(f"Commit % differs (app {cur_pct}, source {pct}) but was changed in Resource360 with effective dates - kept")
            else:
                rec["changes"]["commit_pct"] = {"from": cur_pct, "to": pct, "commitment_id": cs[0].id if cs else None}
        if a.lifecycle_status != "Active":
            rec["notes"].append(f"assignment is {a.lifecycle_status} in the app")
        recs.append(rec)

    # duplicates: one app assignment matched by several source rows -> ambiguous, change nothing for it
    for rec in recs:
        if rec.get("assignment_id") and matched[rec["assignment_id"]] > 1:
            rec["issues"].append(f"assignment matched by {matched[rec['assignment_id']]} source rows (conflicting periods) - not updated")
            rec["changes"] = {}
    for rec in recs:
        if "status" in rec:
            continue
        # Safe changes are applied even when other fields of the row are flagged (e.g. a kept app value or a text end
        # date); rows with no safe change but with flags go to review; everything else is unchanged.
        rec["status"] = "update" if rec["changes"] else ("review" if rec["issues"] else "unchanged")

    # project alignment: span of the resource rows of each project in the tab
    proj_changes = []
    rows_by_proj = defaultdict(list)
    for x in rows:
        rows_by_proj[(key(x["client"]), key(x["project"]))].append(x)
    for k, xs in rows_by_proj.items():
        p = proj_idx.get(k)
        if not p:
            continue
        starts = [x["start"] for x in xs if x["start"]]
        ends = [x["end"] for x in xs if x["end"] and (not x["start"] or x["end"] >= x["start"])]
        new_start, new_end = (min(starts) if starts else None), (max(ends) if ends else None)
        ch = {}
        if new_start and new_start != p.start_date:
            ch["start_date"] = {"from": p.start_date, "to": new_start}
        if new_end and new_end != p.end_date:
            ch["end_date"] = {"from": p.end_date, "to": new_end}
        if ch:
            proj_changes.append({"project_id": p.id, "client": clients[p.client_id].name, "project": p.name, "rows": [x["row"] for x in xs], "changes": ch,
                                 "note": "end left unchanged: no valid end dates in source" if not new_end else None})
    # client alignment: span of the client's projects after the project alignment
    new_p = {p.id: (p.start_date, p.end_date) for p in projects.values()}
    for pc in proj_changes:
        s, e = new_p[pc["project_id"]]
        new_p[pc["project_id"]] = (pc["changes"].get("start_date", {}).get("to", s), pc["changes"].get("end_date", {}).get("to", e))
    client_changes = []
    for c in clients.values():
        spans = [new_p[p.id] for p in projects.values() if p.client_id == c.id]
        starts, ends = [s for s, _ in spans if s], [e for _, e in spans if e]
        ch = {}
        if starts and min(starts) != c.start_date:
            ch["start_date"] = {"from": c.start_date, "to": min(starts)}
        if ends and max(ends) != c.end_date:
            ch["end_date"] = {"from": c.end_date, "to": max(ends)}
        if ch:
            client_changes.append({"client_id": c.id, "client": c.name, "changes": ch})
    not_in_source = [a.id for a in assignments if a.id not in matched]
    return recs, proj_changes, client_changes, not_in_source


def audit(db, actor_id, entity_type, entity_id, before, after, source, context):
    db.add(AuditLog(actor_user_id=actor_id, entity_type=entity_type, entity_id=str(entity_id), action="excel_sync",
                    before_json=json.dumps(before, default=iso), after_json=json.dumps({**after, "source": source, "context": context}, default=iso),
                    effective_date=None, reason=f"Excel sync from {source}"))


def apply(db, recs, proj_changes, client_changes, actor_id, source_name, sheet):
    now = datetime.now(timezone.utc)
    clients = {c.id: c for c in db.scalars(select(Client)).all()}
    for pc in proj_changes:
        p = db.get(Project, pc["project_id"])
        for f, v in pc["changes"].items():
            setattr(p, f, v["to"])
        p.version, p.updated_at = (p.version or 1) + 1, now
        audit(db, actor_id, "project", p.id, {f: v["from"] for f, v in pc["changes"].items()}, {f: v["to"] for f, v in pc["changes"].items()},
              f"{source_name} [{sheet}] rows {pc['rows']}", {"client": pc["client"], "project": p.name, "code": p.code})
    for cc in client_changes:
        c = clients[cc["client_id"]]
        for f, v in cc["changes"].items():
            setattr(c, f, v["to"])
        c.version, c.updated_at = (c.version or 1) + 1, now
        audit(db, actor_id, "client", c.id, {f: v["from"] for f, v in cc["changes"].items()}, {f: v["to"] for f, v in cc["changes"].items()},
              f"{source_name} [{sheet}] (span of the client's projects)", {"client": c.name, "code": c.code})
    for rec in recs:
        if rec["status"] != "update" or not rec["changes"]:
            continue
        a = db.get(RPA, rec["assignment_id"])
        before, after = {}, {}
        for f in ("start_date", "end_date"):
            if f in rec["changes"]:
                before[f], after[f] = getattr(a, f), rec["changes"][f]["to"]
                setattr(a, f, rec["changes"][f]["to"])
        if "commit_pct" in rec["changes"]:
            ch = rec["changes"]["commit_pct"]
            c = db.get(CAC, ch["commitment_id"]) if ch.get("commitment_id") else None
            if c is None:
                db.add(CAC(assignment_id=a.id, commitment_pct=ch["to"], effective_from=a.start_date))
            else:
                c.commitment_pct = ch["to"]
            before["commit_pct"], after["commit_pct"] = ch["from"], ch["to"]
        a.version, a.updated_at = (a.version or 1) + 1, now
        p = db.get(Project, a.project_id)
        audit(db, actor_id, "resource_project_assignment", a.id, before, after, f"{source_name} [{sheet}] row {rec['row']}",
              {"client": rec["client"], "project": p.name, "resource": rec["employee"], "role": a.role_name})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("workbook")
    ap.add_argument("--sheet", default="Current Project Allocation")
    ap.add_argument("--commit", action="store_true")
    ap.add_argument("--user", default=None)
    ap.add_argument("--report", default=None)
    args = ap.parse_args()
    rows = read_source(args.workbook, args.sheet)
    db = SessionLocal()
    try:
        today = rules.today()
        snap_before = (db.query(WPA).count(), db.query(WeeklyActualHours).count(), sum(w.hours for w in db.query(WPA).all()), db.query(RPA).count())
        recs, proj_changes, client_changes, not_in_source = plan(db, rows, today)
        status = Counter(r["status"] for r in recs)
        summary = {
            "mode": "COMMIT" if args.commit else "PREVIEW (nothing written)", "workbook": args.workbook, "sheet": args.sheet,
            "run_at": datetime.now().isoformat(timespec="seconds"),
            "source_rows_reviewed": len(rows), "records_to_update": status.get("update", 0), "records_unchanged": status.get("unchanged", 0),
            "records_for_review": status.get("review", 0), "records_unmatched": status.get("unmatched", 0),
            "assignment_date_updates": sum(1 for r in recs if r["status"] == "update" and ({"start_date", "end_date"} & set(r["changes"]))),
            "assignment_commit_updates": sum(1 for r in recs if r["status"] == "update" and "commit_pct" in r["changes"]),
            "project_date_alignments": len(proj_changes), "client_date_alignments": len(client_changes),
            "app_assignments_not_in_source": len(not_in_source),
            "records_with_flags": sum(1 for r in recs if r["issues"]),
        }
        actor = None
        if args.commit:
            q = select(User).join(Role, Role.id == User.role_id)
            actor = db.scalar(q.where(User.email == args.user)) if args.user else db.scalar(q.where(Role.name == "Resource Manager"))
            if not actor:
                raise SystemExit("STOP: audit user not found. Nothing was changed.")
            apply(db, recs, proj_changes, client_changes, actor.id, Path(args.workbook).name, args.sheet)
            db.flush()
            snap_after = (db.query(WPA).count(), db.query(WeeklyActualHours).count(), sum(w.hours for w in db.query(WPA).all()), db.query(RPA).count())
            if snap_after != snap_before:   # AC-07 / AC-08 safety net: abort if allocations or assignments changed
                db.rollback()
                raise SystemExit(f"STOP: allocation / assignment totals changed {snap_before} -> {snap_after}; rolled back.")
            db.commit()
            summary["audit_user"] = actor.email
        summary["weekly_planned_rows_hours_and_actual_rows_unchanged"] = list(snap_before[:3])
        report = {"summary": summary, "assignments": recs, "projects": proj_changes, "clients": client_changes,
                  "app_assignments_not_in_source": not_in_source}
        out = Path(args.report or f"sync-report-{datetime.now():%Y%m%d-%H%M%S}.json")
        out.write_text(json.dumps(report, indent=1, default=iso), encoding="utf-8")
        md = [f"# Excel sync - {summary['mode']}", "", *(f"- **{k}**: {v}" for k, v in summary.items()), "", "## Records for review / unmatched", ""]
        md += [f"- row {r['row']} {r['employee'] or '(no name)'} - {r['project']}: {'; '.join(r['issues'])}" for r in recs if r["status"] in ("review", "unmatched")]
        md += ["", "## Kept values / notes on updated records", ""]
        md += [f"- row {r['row']} {r['employee']} - {r['project']}: {'; '.join(r['issues'] + r['notes'])}" for r in recs if r["status"] in ("update", "unchanged") and (r["issues"] or r["notes"])]
        out.with_suffix(".md").write_text("\n".join(md), encoding="utf-8")
        print(json.dumps(summary, indent=1, default=iso))
        print(f"Report: {out.resolve()}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
