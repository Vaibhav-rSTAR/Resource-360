from datetime import datetime, date, timedelta
from pathlib import Path
import re, unicodedata
from openpyxl import load_workbook

WEEK_START_COL = 11  # K
WEEK_COUNT = 104     # K:DJ (2026-2027)

def normalize(value):
    if value is None: return None
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value))).strip() or None

DEFAULT_SHEETS = ("Current Project Allocation", "Project Allocation")  # PRD: same worksheet, named either way

def parse_workbook(path: str | Path, sheet: str | None = None):
    wb=load_workbook(path, data_only=False)
    name=sheet or next((s for s in DEFAULT_SHEETS if s in wb.sheetnames), DEFAULT_SHEETS[0])
    if name not in wb.sheetnames: raise ValueError(f"Sheet {name!r} not found. Available sheets: {wb.sheetnames}")
    ws=wb[name]
    # Resolve vertically merged client values without altering source workbook.
    merged_values={}
    for rng in ws.merged_cells.ranges:
        if rng.min_col==1 and rng.max_col==1:
            v=ws.cell(rng.min_row,rng.min_col).value
            for rr in range(rng.min_row,rng.max_row+1): merged_values[rr]=v
    start=ws.cell(2,WEEK_START_COL).value
    if not isinstance(start,datetime): raise ValueError("K2 must contain the first week-start date")
    weeks=[(start.date()+timedelta(days=7*i)) for i in range(WEEK_COUNT)]
    rows=[]; issues=[]; seen=set()
    for r in range(3,ws.max_row+1):
        project_raw=ws.cell(r,2).value
        if project_raw is None: continue
        client_raw=merged_values.get(r) or ws.cell(r,1).value
        role_raw=ws.cell(r,6).value; employee_raw=ws.cell(r,7).value
        client=normalize(client_raw); project=normalize(project_raw); role=normalize(role_raw); employee=normalize(employee_raw)
        if not client: issues.append({"row":r,"field":"client","severity":"blocking","issue":"Missing client"})
        if not employee or normalize(employee).lower() in {"no names & roles","no name","tbd"}:
            issues.append({"row":r,"field":"employee","severity":"blocking","issue":"Missing or placeholder employee name"})
        commitment=ws.cell(r,9).value
        if commitment is None:
            issues.append({"row":r,"field":"contractual_allocation_pct","severity":"warning","issue":"Missing contractual commitment; preserve as null pending review"})
        elif not isinstance(commitment,(int,float)) or commitment<0:
            issues.append({"row":r,"field":"contractual_allocation_pct","severity":"blocking","issue":f"Invalid commitment: {commitment!r}"}
            )
        if not normalize(ws.cell(r,8).value):
            issues.append({"row":r,"field":"billable_classification","severity":"warning","issue":"Missing billable classification"})
        if not normalize(ws.cell(r,3).value):
            issues.append({"row":r,"field":"status","severity":"warning","issue":"Missing project status"})
        if not isinstance(ws.cell(r,4).value,datetime):
            issues.append({"row":r,"field":"project_start","severity":"warning","issue":"Missing project start date"})
        if not isinstance(ws.cell(r,5).value,datetime):
            issues.append({"row":r,"field":"project_end","severity":"warning","issue":"Missing project end date"})
        key=(client,project,employee,role)
        if key in seen: issues.append({"row":r,"field":"assignment","severity":"blocking","issue":"Potential duplicate client/project/employee/role"})
        seen.add(key)
        planned=[]
        for i,wk in enumerate(weeks):
            value=ws.cell(r,WEEK_START_COL+i).value
            if value is None or (isinstance(value,str) and (value.startswith("=") or not value.strip())): continue
            if not isinstance(value,(int,float)) or value<0:
                issues.append({"row":r,"field":f"week_{wk}","severity":"blocking","issue":f"Invalid planned hours: {value!r}"})
                continue
            if value != 0: planned.append({"week_start":wk.isoformat(),"hours":float(value)})
        rows.append({
            "source_row":r,"client":client,"client_source":str(client_raw) if client_raw is not None else None,
            "project":project,"project_source":str(project_raw),"status":normalize(ws.cell(r,3).value),
            "project_start":ws.cell(r,4).value.date().isoformat() if isinstance(ws.cell(r,4).value,datetime) else None,
            "project_end":ws.cell(r,5).value.date().isoformat() if isinstance(ws.cell(r,5).value,datetime) else None,
            "role":role,"employee":employee,"billable_classification":normalize(ws.cell(r,8).value),
            "contractual_allocation_pct":float(commitment)*100 if isinstance(commitment,(int,float)) else None,
            "contractual_source_value":str(commitment) if commitment is not None else None,
            "source_total_hours_formula":ws.cell(r,10).value,"weekly_allocations":planned})
    return {"sheet":ws.title,"source_dimensions":{"rows":ws.max_row,"columns":ws.max_column},"week_start_dates":[w.isoformat() for w in weeks],"records":rows,"issues":issues,
            "summary":{"records":len(rows),"unique_clients":len({x['client'] for x in rows if x['client']}),"unique_projects":len({(x['client'],x['project']) for x in rows if x['client'] and x['project']}),"unique_employee_names":len({x['employee'] for x in rows if x['employee']}),"weekly_records":sum(len(x['weekly_allocations']) for x in rows),"issues":len(issues)}}
