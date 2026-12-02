"""Excel sync (sync_excel_dates.py): matching, date / Commit % updates, project + client alignment, kept app values,
duplicate handling, weekly hours untouched, audit trail, preview writes nothing."""
import json, subprocess, sys
from datetime import date, datetime
from pathlib import Path
from openpyxl import Workbook
from sqlalchemy import select, func
from app.db import Base, engine, SessionLocal
from app.models import (Role, User, Client, Project, Resource, ResourceProjectAssignment as RPA, ContractualAllocationCommitment as CAC,
                        WeeklyPlannedAllocation as WPA, AuditLog)
from app.core.security import hash_password
import sync_excel_dates as sync

IDS = {}


def setup_module():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        role = Role(name='Resource Manager'); db.add(role); db.flush()
        db.add(User(email='rm@t.local', password_hash=hash_password('x-12345678'), role_id=role.id))
        c = Client(name='Acme'); db.add(c); db.flush()
        p = Project(client_id=c.id, name='Portal', status='Active', start_date=date(2026, 2, 1), end_date=date(2026, 12, 31))
        db.add(p); db.flush()
        names = ['Ann', 'Ben', 'Cal', 'Dee']
        people = {n: Resource(employee_name=n, normalized_name=n.lower()) for n in names}
        db.add_all(people.values()); db.flush()
        a = {n: RPA(resource_id=people[n].id, project_id=p.id, role_name='Dev', lifecycle_status='Active') for n in names}
        a['Cal'].start_date = date(2026, 3, 4)                                     # set in Resource360
        db.add_all(a.values()); db.flush()
        db.add_all([CAC(assignment_id=a['Ann'].id, commitment_pct=50), CAC(assignment_id=a['Ben'].id, commitment_pct=100),
                    CAC(assignment_id=a['Cal'].id, commitment_pct=100), CAC(assignment_id=a['Dee'].id, commitment_pct=100)])
        db.add(WPA(assignment_id=a['Ann'].id, week_start=date(2026, 11, 30), hours=20))
        db.commit()
        IDS.update(client=c.id, project=p.id, **{n: a[n].id for n in names})
    finally:
        db.close()


def make_workbook(path):
    wb = Workbook(); ws = wb.active; ws.title = 'Current Project Allocation'
    ws.append(['Client', 'Project', 'Status', 'Project \nStart date', 'Project \nEnd Date', 'Roles', 'Employee Name ', 'Billable', 'Allocation %age', 'Total'])
    ws.append([None] * 10)
    D = lambda y, m, d: datetime(y, m, d)
    ws.append(['Acme', 'Portal ', 'Active', D(2026, 1, 15), D(2026, 12, 31), 'Dev', 'Ann', 'Billable', 0.75, None])   # earlier than project, new %
    ws.append(['Acme', 'Portal', 'Active', D(2026, 2, 1), D(2027, 3, 31), 'Dev', 'Ben ', 'Billable', None, None])       # blank % ; later end
    ws.append(['Acme', 'Portal', 'Active', D(2026, 2, 1), D(2026, 12, 31), 'Dev', 'Cal', 'Billable', 1, None])           # app start kept
    ws.append(['Acme', 'Portal', 'Active', D(2026, 4, 1), 'On Hold', 'Dev', 'Dee', 'Billable', 1, None])                 # text end date
    ws.append(['Acme', 'Portal', 'Active', D(2026, 6, 1), D(2026, 9, 30), 'QA', None, 'Billable', 1, None])             # no name
    wb.save(path)


def get(model, i):
    db = SessionLocal()
    try:
        return db.get(model, i)
    finally:
        db.close()


def run(tmp_path, *extra):
    wb = tmp_path / 'wb.xlsx'
    if not wb.exists():
        make_workbook(wb)
    rep = tmp_path / f'rep{len(list(tmp_path.glob("rep*.json")))}.json'
    argv = sys.argv
    sys.argv = ['sync_excel_dates.py', str(wb), '--report', str(rep), *extra]
    try:
        sync.main()
    finally:
        sys.argv = argv
    return json.loads(rep.read_text(encoding='utf-8'))


def test_preview_writes_nothing(tmp_path):
    r = run(tmp_path)
    s = r['summary']
    assert s['mode'].startswith('PREVIEW') and s['source_rows_reviewed'] == 5 and s['records_unmatched'] == 1
    assert get(RPA, IDS['Ann']).start_date is None and get(Project, IDS['project']).start_date == date(2026, 2, 1)


def test_commit_applies_dates_commit_pct_and_alignment(tmp_path):
    r = run(tmp_path, '--commit', '--user', 'rm@t.local')
    by_emp = {x['employee']: x for x in r['assignments']}
    ann, ben, cal, dee = (get(RPA, IDS[n]) for n in ('Ann', 'Ben', 'Cal', 'Dee'))
    assert (ann.start_date, ann.end_date) == (date(2026, 1, 15), date(2026, 12, 31))       # source dates used even if outside project
    assert (ben.start_date, ben.end_date) == (date(2026, 2, 1), date(2027, 3, 31))
    assert cal.start_date == date(2026, 3, 4) and cal.end_date == date(2026, 12, 31)      # app-set start kept; end filled
    assert 'kept' in ' '.join(by_emp['Cal']['issues'])
    assert dee.start_date == date(2026, 4, 1) and dee.end_date is None                   # 'On Hold' not used as a date
    db = SessionLocal()
    try:
        pcts = {a: db.scalar(select(CAC.commitment_pct).where(CAC.assignment_id == IDS[a])) for a in ('Ann', 'Ben')}
        assert pcts == {'Ann': 75, 'Ben': 100}                                             # blank source % does not clear
        p, c = db.get(Project, IDS['project']), db.get(Client, IDS['client'])
        assert (p.start_date, p.end_date) == (date(2026, 1, 15), date(2027, 3, 31))      # project spans its resource rows
        assert (c.start_date, c.end_date) == (date(2026, 1, 15), date(2027, 3, 31))      # client spans its projects
        assert db.scalar(select(WPA.hours).where(WPA.assignment_id == IDS['Ann'])) == 20  # weekly hours untouched
        assert db.scalar(select(func.count()).select_from(RPA)) == 4                       # nothing created
        log = db.scalars(select(AuditLog).where(AuditLog.action == 'excel_sync')).all()
        types = sorted(l.entity_type for l in log)
        assert types.count('resource_project_assignment') == 4 and 'project' in types and 'client' in types
        ann_log = next(l for l in log if l.entity_type == 'resource_project_assignment' and l.entity_id == str(IDS['Ann']))
        after = json.loads(ann_log.after_json)
        assert after['commit_pct'] == 75 and 'row 3' in after['source'] and json.loads(ann_log.before_json)['commit_pct'] == 50
    finally:
        db.close()


def test_second_run_is_idempotent(tmp_path):
    r = run(tmp_path, '--commit', '--user', 'rm@t.local')
    assert r['summary']['records_to_update'] == 0 and r['summary']['project_date_alignments'] == 0 and r['summary']['client_date_alignments'] == 0


def test_duplicate_source_rows_are_not_applied(tmp_path):
    wb = tmp_path / 'wb.xlsx'
    make_workbook(wb)
    from openpyxl import load_workbook
    w = load_workbook(wb); ws = w['Current Project Allocation']
    ws.append(['Acme', 'Portal', 'Active', datetime(2026, 7, 1), datetime(2026, 8, 31), 'Dev', 'Ben', 'Billable', 0.5, None])
    w.save(wb)
    r = run(tmp_path)
    ben = [x for x in r['assignments'] if x['employee'] and x['employee'].strip() == 'Ben']
    assert len(ben) == 2 and all(x['status'] == 'review' and not x['changes'] for x in ben)


def test_missing_sheet_or_column_stops(tmp_path):
    wb = Workbook(); wb.active.title = 'Something else'; p = tmp_path / 'bad.xlsx'; wb.save(p)
    try:
        sync.read_source(str(p), 'Current Project Allocation')
        assert False, 'should stop'
    except SystemExit as e:
        assert 'not found' in str(e)
