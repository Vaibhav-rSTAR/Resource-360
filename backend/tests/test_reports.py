"""Reports & Analytics phase 1 (R1, R2, R3, R4, R5, R7): calculations, filters, access / portfolio scope, exports, audit,
read-only. Today is pinned to 2026-11-25 (current week 2026-11-23) by conftest."""
import csv, io, json
from datetime import date, timedelta
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select, func
from app.main import app
from app.db import Base, engine, SessionLocal
from app.models import (Role, User, Client, Project, Resource, ResourceProjectAssignment as RPA, ContractualAllocationCommitment as CAC,
                        WeeklyPlannedAllocation as WPA, AuditLog, UserPortfolioAccess)
from app.core.security import hash_password

client = TestClient(app)
IDS = {}
W = [date(2026, 11, 23) + timedelta(weeks=i) for i in range(6)]          # 23 Nov .. 28 Dec


def setup_module():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        roles = {n: Role(name=n) for n in ('Resource Manager', 'Delivery Manager', 'Employee')}
        db.add_all(roles.values()); db.flush()
        users = {e: User(email=e, password_hash=hash_password('pw-12345'), role_id=roles[r].id)
                 for e, r in (('rm@t.local', 'Resource Manager'), ('dm@t.local', 'Delivery Manager'), ('emp@t.local', 'Employee'))}
        db.add_all(users.values()); db.flush()
        acme, beta = Client(name='Acme'), Client(name='Beta')
        db.add_all([acme, beta]); db.flush()
        portal = Project(client_id=acme.id, name='Portal', status='Active', start_date=date(2026, 1, 1), end_date=date(2027, 12, 31))
        mobile = Project(client_id=beta.id, name='Mobile', status='Active', start_date=date(2026, 1, 1), end_date=date(2027, 12, 31))
        db.add_all([portal, mobile]); db.flush()
        ann, ben, cal = (Resource(employee_name=n, normalized_name=n.lower(), department='Eng') for n in ('Ann', 'Ben', 'Cal'))
        gone = Resource(employee_name='Gone', normalized_name='gone', employment_status='Separated', active=False)
        db.add_all([ann, ben, cal, gone]); db.flush()
        a1 = RPA(resource_id=ann.id, project_id=portal.id, role_name='Dev', billable_classification='Billable', lifecycle_status='Active',
                 start_date=date(2026, 11, 1), end_date=date(2026, 12, 9))                      # rolls off Wed 9 Dec
        a2 = RPA(resource_id=ann.id, project_id=mobile.id, role_name='QA', billable_classification='Non-Billable', lifecycle_status='Active',
                 start_date=date(2026, 11, 1), end_date=date(2027, 6, 30))
        b1 = RPA(resource_id=ben.id, project_id=portal.id, role_name='Dev', billable_classification='Billable', lifecycle_status='Active',
                 start_date=date(2026, 11, 1), end_date=date(2027, 6, 30))
        db.add_all([a1, a2, b1]); db.flush()
        db.add_all([CAC(assignment_id=a1.id, commitment_pct=100), CAC(assignment_id=a2.id, commitment_pct=25), CAC(assignment_id=b1.id, commitment_pct=50)])
        for w in W[:3]:
            db.add(WPA(assignment_id=a1.id, week_start=w, hours=40 if w < date(2026, 12, 7) else 24))   # 9 Dec = Wed -> 24h
            db.add(WPA(assignment_id=a2.id, week_start=w, hours=10))                                  # Ann: 50h -> over
        for w in W:
            db.add(WPA(assignment_id=b1.id, week_start=w, hours=20))
        db.add(WPA(assignment_id=b1.id, week_start=date(2026, 11, 16), hours=20))                     # history (past)
        db.add(UserPortfolioAccess(user_id=users['dm@t.local'].id, client_id=beta.id))                # DM sees Beta only
        db.commit()
        IDS.update(ann=ann.id, ben=ben.id, cal=cal.id, gone=gone.id, portal=portal.id, mobile=mobile.id, acme=acme.id, beta=beta.id,
                   a1=a1.id, a2=a2.id, b1=b1.id)
    finally:
        db.close()


TOKENS = {}


def h(email='rm@t.local'):
    if email not in TOKENS:
        TOKENS[email] = {'Authorization': 'Bearer ' + client.post('/api/auth/token', data={'username': email, 'password': 'pw-12345'}).json()['access_token']}
    return TOKENS[email]


def get(key, email='rm@t.local', **params):
    params.setdefault('start', '2026-11-23'); params.setdefault('end', '2026-12-20')     # 4 weeks
    r = client.get(f'/api/reports/{key}', params=params, headers=h(email))
    assert r.status_code == 200, r.text
    return r.json()


def by_name(rows, key='resource'):
    return {r['cells'][key]: r for r in rows}


def test_catalog_lists_phase1_available_and_phase2_planned():
    r = client.get('/api/reports/catalog', headers=h()).json()
    avail = {x['code'] for x in r['reports'] if x['available']}
    assert avail == {'R1', 'R2', 'R3', 'R4', 'R5', 'R7'} and len(r['reports']) == 11 and not r['scoped']
    assert client.get('/api/reports/planned-actual', headers=h()).status_code == 404


def test_roles_without_report_access_are_rejected():
    assert client.get('/api/reports/catalog', headers=h('emp@t.local')).status_code == 403
    assert client.get('/api/reports/resource-allocation', headers=h('emp@t.local')).status_code == 403
    assert client.get('/api/reports/resource-allocation/export', headers=h('emp@t.local')).status_code == 403


def test_r1_resource_allocation_groups_assignments_and_totals():
    d = get('resource-allocation')
    rows = by_name(d['rows'])
    assert set(rows) == {'Ann', 'Ben', 'Cal'}                                    # separated 'Gone' excluded by default
    ann = rows['Ann']
    assert ann['periods'] == [50, 50, 34, 0] and ann['cells']['total'] == 134
    assert {c['cells']['project'] for c in ann['children']} == {'Portal', 'Mobile'}
    assert rows['Cal']['cells']['alloc_status'] == 'On Bench' and rows['Cal']['children'] == []
    assert d['totals']['periods'] == [70, 70, 54, 20] and d['totals']['cells']['total'] == 214
    pct = {c['cells']['project']: c['cells']['pct'] for c in ann['children']}
    assert pct == {'Portal': 100, 'Mobile': 25}


def test_r1_filters_client_billable_and_allocation_status():
    d = get('resource-allocation', client_ids=str(IDS['beta']))
    assert set(by_name(d['rows'])) == {'Ann'} and d['totals']['cells']['total'] == 30       # only Mobile hours
    d = get('resource-allocation', billable='Billable')
    assert set(by_name(d['rows'])) == {'Ann', 'Ben'} and by_name(d['rows'])['Ann']['cells']['total'] == 104
    d = get('resource-allocation', allocation_status='On Bench')
    assert set(by_name(d['rows'])) == {'Cal'}
    d = get('resource-allocation', employment='All')
    assert 'Gone' in by_name(d['rows'])


def test_monthly_view_splits_weeks_by_working_days():
    d = get('resource-allocation', start='2026-11-23', end='2026-12-06', granularity='month')
    assert [p['key'] for p in d['periods']] == ['2026-11', '2026-12']
    ben = by_name(d['rows'])['Ben']
    # week of 30 Nov: Mon 30 Nov in November (1 day), Tue-Fri in December (4 days) -> 20h split 4h / 16h
    assert ben['periods'] == [24, 16]


def test_r2_project_allocation_client_project_resource_tree():
    d = get('project-allocation')
    clients = by_name(d['rows'], 'name')
    assert list(clients) == ['Acme', 'Beta']
    portal = clients['Acme']['children'][0]
    assert portal['cells']['name'] == 'Portal' and {x['cells']['name'] for x in portal['children']} == {'Ann', 'Ben'}
    assert clients['Acme']['cells']['total'] == 104 + 80 and clients['Beta']['cells']['total'] == 30


def test_r3_summary_statuses_match_weekly_capacity_rule():
    d = get('allocation-summary', start='2026-11-23', end='2026-11-29')      # one week = Heat Map week
    rows = by_name(d['rows'])
    assert rows['Ann']['cells']['alloc_status'] == 'Over-allocated'          # 50h / 40h
    assert rows['Ben']['cells']['alloc_status'] == 'Partially allocated'     # 20h
    assert rows['Cal']['cells']['alloc_status'] == 'On Bench'
    assert rows['Ann']['cells']['current_week'] == 50 and round(rows['Ann']['cells']['util']) == 125
    tiles = {t['label']: t['value'] for t in d['tiles']}
    assert tiles['Over-allocated'] == 1 and tiles['On Bench'] == 1 and tiles['Partially allocated'] == 1


def test_r4_bench_partial_and_rolling_off():
    d = get('bench-availability', start='2026-11-23', end='2026-12-31')
    rows = by_name(d['rows'])
    assert rows['Cal']['cells']['category'] == 'On Bench' and rows['Cal']['cells']['bench_weeks'] is None   # no history
    assert rows['Ben']['cells']['category'] == 'Partially Available' and rows['Ben']['cells']['available_now'] == 20
    assert rows['Ann']['cells']['category'] == 'Rolling off' and rows['Ann']['cells']['next_rolloff'] == '2026-12-09'
    assert rows['Ann']['cells']['rolloff_project'] == 'Acme / Portal'


def test_r5_over_allocation_weeks_and_contributors():
    d = get('over-allocation')
    rows = by_name(d['rows'])
    assert set(rows) == {'Ann'}
    weeks = rows['Ann']['children']
    assert [w['cells']['week'] for w in weeks] == ['2026-11-23', '2026-11-30'] and [w['cells']['over'] for w in weeks] == [10, 10]
    assert 'Acme / Portal (40h)' in weeks[0]['cells']['assignments'] and d['totals']['cells']['over'] == 20


def test_r7_demand_vs_capacity_and_group_split():
    d = get('demand-capacity')
    first = d['rows'][0]['cells']
    assert first['headcount'] == 3 and first['capacity'] == 120 and first['planned'] == 70 and first['over'] == 1 and first['bench'] == 1
    assert first['available'] == 20 + 40 and first['over_hours'] == 10
    assert d['chart']['data'][0]['planned'] == 70
    d = get('demand-capacity', group_by='department')
    assert [c['cells']['period'] for c in d['rows'][0]['children']] == ['(No department)', 'Eng'] or d['rows'][0]['children'][-1]['cells']['period'] == 'Eng'


def test_delivery_manager_sees_only_portfolio():
    cat = client.get('/api/reports/catalog', headers=h('dm@t.local')).json()
    assert cat['scoped']
    d = get('resource-allocation', 'dm@t.local')
    rows = by_name(d['rows'])
    assert set(rows) == {'Ann'} and rows['Ann']['cells']['total'] == 30            # Mobile (Beta) hours only
    meta = client.get('/api/reports/meta', headers=h('dm@t.local')).json()
    assert [c['name'] for c in meta['clients']] == ['Beta'] and [r['name'] for r in meta['resources']] == ['Ann']
    d = get('resource-allocation', 'dm@t.local', client_ids=str(IDS['acme']))       # cannot widen scope with filters
    assert d['rows'] == []


def test_export_xlsx_matches_screen_and_is_audited():
    db = SessionLocal()
    try:
        before = (db.scalar(select(func.count()).select_from(WPA)), db.scalar(select(func.sum(WPA.hours))), db.scalar(select(func.count()).select_from(RPA)))
    finally:
        db.close()
    r = client.get('/api/reports/resource-allocation/export', params={'format': 'xlsx', 'start': '2026-11-23', 'end': '2026-12-20'}, headers=h())
    assert r.status_code == 200 and 'Resource360-Resource-Allocation-' in r.headers['content-disposition']
    wb = load_workbook(io.BytesIO(r.content)); ws = wb.active
    hdr = next(i for i in range(1, 20) if ws.cell(i, 1).value == 'Level')
    labels = [ws.cell(hdr, j).value for j in range(2, ws.max_column + 1)]
    assert labels[0] == 'Resource' and 'Total Planned (h)' in labels
    names = [ws.cell(i, 2).value for i in range(hdr + 1, ws.max_row + 1) if ws.cell(i, 1).value == 0]
    assert names == ['Ann', 'Ben', 'Cal']
    ann_row = next(i for i in range(hdr + 1, ws.max_row + 1) if ws.cell(i, 2).value == 'Ann')
    tot_col = labels.index('Total Planned (h)') + 2
    assert str(ws.cell(ann_row, tot_col).value).startswith('=SUM(')                 # group totals are formulas
    assert any(str(ws.cell(i, 2).value) == 'TOTAL' for i in range(hdr, ws.max_row + 1))
    assert 'Filters:' in ' '.join(str(ws.cell(i, 2).value) for i in range(2, hdr))
    r = client.get('/api/reports/over-allocation/export', params={'format': 'csv', 'start': '2026-11-23', 'end': '2026-12-20'}, headers=h())
    rows = list(csv.reader(io.StringIO(r.content.decode('utf-8-sig'))))
    assert rows[0][:4] == ['Row Type', 'Level', 'Parent', 'Resource'] and rows[1][3] == 'Ann' and rows[-1][0] == 'total'
    db = SessionLocal()
    try:
        logs = db.scalars(select(AuditLog).where(AuditLog.entity_type == 'report', AuditLog.action == 'export').order_by(AuditLog.id)).all()
        assert len(logs) == 2 and json.loads(logs[0].after_json)['format'] == 'xlsx' and 'Period' in json.loads(logs[0].after_json)['filters']
        after = (db.scalar(select(func.count()).select_from(WPA)), db.scalar(select(func.sum(WPA.hours))), db.scalar(select(func.count()).select_from(RPA)))
        assert after == before                                                         # read-only
    finally:
        db.close()


def test_period_validation():
    r = client.get('/api/reports/resource-allocation', params={'start': '2026-12-01', 'end': '2026-11-01'}, headers=h())
    assert r.status_code == 422
    r = client.get('/api/reports/resource-allocation', params={'start': '2026-01-05', 'end': '2028-06-30'}, headers=h())
    assert r.status_code == 422
