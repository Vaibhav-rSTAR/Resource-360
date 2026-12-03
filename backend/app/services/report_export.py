"""Excel (.xlsx) and CSV rendering of a report result from app/services/reports.py.

The export contains exactly what the screen shows (same rows, columns, filters), plus a header block. Group and total
rows are live Excel formulas (SUM of their children / SUMIF over top-level rows); utilization ratios are formulas when
both operands are columns of the report.
"""
import csv, io
from datetime import date
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter as L
from openpyxl.formatting.rule import FormulaRule

FONT = "Arial"
NAVY, WHITE = "17243A", "FFFFFF"
FILL_HDR = PatternFill("solid", fgColor=NAVY)
FILL_L0 = PatternFill("solid", fgColor="DCE6F5")
FILL_L1 = PatternFill("solid", fgColor="EEF3FA")
FILL_PAST = PatternFill("solid", fgColor="F2F2F2")
FILL_NOW = PatternFill("solid", fgColor="FFF4CC")
FILL_OVER = PatternFill("solid", fgColor="F8D7DA")
FILL_BENCH = PatternFill("solid", fgColor="FFF4CC")
FILL_FULL = PatternFill("solid", fgColor="D4EDDA")
THIN = Side(style="thin", color="C9D3E0")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HOURS_FMT = '#,##0.0;-#,##0.0;"-"'
WIDTH = {"text": 20, "wide": 46, "date": 12, "hours": 11, "pct": 11, "int": 9, "status": 18}
STATUS_FILL = {"Over-allocated": FILL_OVER, "On Bench": FILL_BENCH, "Fully allocated": FILL_FULL}


def _f(**k):
    return Font(name=FONT, size=k.pop("size", 10), **k)


def _flatten(rows, level=0, out=None, parent=""):
    out = [] if out is None else out
    for r in rows:
        out.append((level, r, parent))
        if r.get("children"):
            first = next((v for v in r["cells"].values() if isinstance(v, str) and v), "")
            _flatten(r["children"], level + 1, out, first)
    return out


def _cell_value(c, v):
    if v is None or v == "":
        return None
    if c["type"] == "pct":
        return v / 100
    return v


def to_xlsx(rep: dict, header_lines: list[str]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = rep["title"][:31].replace("/", "-")
    cols, periods = rep["columns"], rep.get("periods") or []
    n_cols = 1 + len(cols) + len(periods)                       # col A = hidden Level helper
    ws["B1"] = f'Resource360 - {rep["code"]} {rep["title"]}'; ws["B1"].font = _f(size=14, bold=True)
    for i, line in enumerate(header_lines, start=2):
        ws.cell(i, 2, line).font = _f(italic=True, color="53647C")
    HR = len(header_lines) + 3
    heads = ["Level"] + [c["label"] for c in cols] + [p["label"] for p in periods]
    for j, h in enumerate(heads, start=1):
        c = ws.cell(HR, j, h)
        c.font = _f(bold=True, color=WHITE); c.fill = FILL_HDR; c.border = BOX
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for k, p in enumerate(periods):
        if p.get("current"):
            ws.cell(HR, 2 + len(cols) + k).fill = PatternFill("solid", fgColor="B8860B")
    col_idx = {c["key"]: 2 + i for i, c in enumerate(cols)}
    sum_cols = [col_idx[c["key"]] for c in cols if c.get("sum")] + [2 + len(cols) + k for k in range(len(periods))]

    flat = _flatten(rep["rows"])
    first = HR + 1
    # row numbers of each node, to build group formulas
    rownum = {id(r): first + i for i, (_, r, _) in enumerate(flat)}
    for i, (lvl, r, _) in enumerate(flat):
        rr = first + i
        ws.cell(rr, 1, lvl)
        group = bool(r.get("children"))
        for c in cols:
            j = col_idx[c["key"]]
            v = r["cells"].get(c["key"])
            cell = ws.cell(rr, j)
            if group and c.get("sum") and r["children"]:
                cell.value = _sum_children(r, j, rownum)
            elif c.get("ratio") and c["ratio"][0] in col_idx and c["ratio"][1] in col_idx and v is not None:
                n, d = L(col_idx[c["ratio"][0]]), L(col_idx[c["ratio"][1]])
                cell.value = f"=IF({d}{rr}>0,{n}{rr}/{d}{rr},0)"
            else:
                cell.value = _cell_value(c, v)
            if c["type"] == "date": cell.number_format = "dd-mmm-yyyy"
            elif c["type"] == "pct": cell.number_format = "0%"
            elif c["type"] == "hours": cell.number_format = HOURS_FMT
            if c["type"] == "status" and v in STATUS_FILL: cell.fill = STATUS_FILL[v]
            if c["type"] == "wide": cell.alignment = Alignment(wrap_text=True, vertical="top")
        for k, p in enumerate(periods):
            j = 2 + len(cols) + k
            cell = ws.cell(rr, j)
            if group and r["children"]:
                cell.value = _sum_children(r, j, rownum)
            else:
                v = r["periods"][k] if r.get("periods") else None
                cell.value = v if v else None
            cell.number_format = HOURS_FMT
            if not group:
                if p.get("past"): cell.fill = FILL_PAST
                elif p.get("current"): cell.fill = FILL_NOW
        for j in range(1, n_cols + 1):
            cell = ws.cell(rr, j); cell.border = BOX
            if cell.font is None or not cell.font.bold:
                cell.font = _f(bold=group)
            if group and not (cell.fill and cell.fill.fgColor and cell.fill.fgColor.rgb in ("00F8D7DA", "00FFF4CC", "00D4EDDA")):
                cell.fill = FILL_L0 if lvl == 0 else FILL_L1
        if r.get("flag") == "over" and not group:
            for j in range(2, 2 + len(cols)):
                if ws.cell(rr, j).fill.fgColor.rgb in (None, "00000000"):
                    ws.cell(rr, j).fill = FILL_OVER
        if lvl:
            ws.row_dimensions[rr].outline_level = min(lvl, 7)
    last = first + len(flat) - 1
    # totals row
    if flat and (rep.get("totals")):
        tr = last + 2
        ws.cell(tr, 2, "TOTAL")
        for j in sum_cols:
            ws.cell(tr, j, f"=SUMIF($A${first}:$A${last},0,{L(j)}{first}:{L(j)}{last})").number_format = HOURS_FMT
        for c in cols:
            if c.get("ratio") and c["ratio"][0] in col_idx and c["ratio"][1] in col_idx:
                n, d = L(col_idx[c["ratio"][0]]), L(col_idx[c["ratio"][1]])
                ws.cell(tr, col_idx[c["key"]], f"=IF({d}{tr}>0,{n}{tr}/{d}{tr},0)").number_format = "0%"
            elif c.get("ratio"):
                v = rep["totals"]["cells"].get(c["key"])
                ws.cell(tr, col_idx[c["key"]], v / 100 if v is not None else None).number_format = "0%"
        for j in range(2, n_cols + 1):
            cell = ws.cell(tr, j); cell.font = _f(bold=True, color=WHITE); cell.fill = FILL_HDR; cell.border = BOX
    # over-capacity highlight on top-level weekly period cells (resource rows with a capacity column)
    if periods and "capacity" in col_idx and rep.get("granularity") == "week" and flat:
        cap = L(col_idx["capacity"])
        rng = f"{L(2 + len(cols))}{first}:{L(1 + len(cols) + len(periods))}{last}"
        ws.conditional_formatting.add(rng, FormulaRule(formula=[f'AND($A{first}=0,{L(2 + len(cols))}{first}>${cap}{first})'],
                                                       fill=FILL_OVER, font=Font(name=FONT, size=10, bold=True, color="9C0006")))
    ws.column_dimensions["A"].hidden = True
    for c in cols:
        ws.column_dimensions[L(col_idx[c["key"]])].width = 26 if c.get("frozen") else WIDTH.get(c["type"], 16)
    for k in range(len(periods)):
        ws.column_dimensions[L(2 + len(cols) + k)].width = 10
    ws.row_dimensions[HR].height = 34
    frozen_cols = sum(1 for c in cols if c.get("frozen"))
    ws.freeze_panes = ws.cell(HR + 1, 2 + frozen_cols)
    if flat:
        ws.auto_filter.ref = f"B{HR}:{L(n_cols)}{last}"
    ws.sheet_properties.outlinePr.summaryBelow = False
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation = "landscape"; ws.page_setup.fitToWidth = 1; ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    for line_row in range(2, 2 + len(header_lines)):
        ws.cell(line_row, 2).alignment = Alignment(wrap_text=False)
    wb.calculation.fullCalcOnLoad = True
    buf = io.BytesIO(); wb.save(buf)
    return buf.getvalue()


def _sum_children(r, j, rownum):
    kids = [rownum[id(c)] for c in r["children"]]
    col = L(j)
    if kids == list(range(kids[0], kids[0] + len(kids))) and not any(c.get("children") for c in r["children"]):
        return f"=SUM({col}{kids[0]}:{col}{kids[-1]})"
    parts = [f"{col}{k}" for k in kids]
    if len(parts) > 250:                                       # Excel argument limit: fall back to SUM of ranges by chunks
        return "=" + "+".join(f"SUM({','.join(parts[i:i + 250])})" for i in range(0, len(parts), 250))
    return f"=SUM({','.join(parts)})"


def to_csv(rep: dict) -> bytes:
    cols, periods = rep["columns"], rep.get("periods") or []
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Row Type", "Level", "Parent"] + [c["label"] for c in cols] + [p["label"] for p in periods])
    for lvl, r, parent in _flatten(rep["rows"]):
        vals = []
        for c in cols:
            v = r["cells"].get(c["key"])
            if isinstance(v, date): v = v.isoformat()
            elif isinstance(v, float): v = round(v, 1)
            vals.append("" if v is None else v)
        per = [(round(x, 1) if x else 0) for x in r.get("periods") or []] if periods else []
        w.writerow([r.get("kind", ""), lvl, parent] + vals + per)
    t = rep.get("totals")
    if t:
        w.writerow(["total", "", ""] + [("" if t["cells"].get(c["key"]) is None else round(t["cells"][c["key"]], 1)) for c in cols]
                   + [round(x, 1) for x in t.get("periods", [])])
    return ("﻿" + buf.getvalue()).encode("utf-8")       # BOM so Excel opens UTF-8 names correctly
