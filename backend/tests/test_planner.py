"""Allocation Planner: permissions, validation defaults, bulk/copy/release, audit and PRD test cases 8-11, 14."""
from datetime import date
from fastapi.testclient import TestClient
from sqlalchemy import select
from app.main import app
from app.db import Base, engine, SessionLocal
from app.models import (Role, User, Client, Project, Resource, ResourceProjectAssignment as RPA, UserPortfolioAccess,
                        WeeklyPlannedAllocation as WPA, ContractualAllocationCommitment as CAC, AuditLog)
from app.core.security import hash_password

client = TestClient(app)
IDS = {}
PW = 'correct-horse'


def setup_module():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        roles = {n: Role(name=n) for n in ['Resource Manager', 'Delivery Manager', 'Project Manager', 'Super Administrator']}
        db.add_all(roles.values()); db.flush()
        for email, role in [('rm', 'Resource Manager'), ('dm', 'Delivery Manager'), ('pm', 'Project Manager'), ('admin', 'Super Administrator')]:
            db.add(User(email=f'{email}@t.local', password_hash=hash_password(PW), role_id=roles[role].id))
        ca, cb = Client(name='Alpha'), Client(name='Beta'); db.add_all([ca, cb]); db.flush()
        p1 = Project(client_id=ca.id, name='P1', status='Active', start_date=date(2026, 11, 1), end_date=date(2027, 1, 31))
        p2 = Project(client_id=cb.id, name='P2', status='Active')
        p3 = Project(client_id=cb.id, name='P3 closed', status='Closed')
        db.add_all([p1, p2, p3]); db.flush()
        alex = Resource(employee_name='Alex', normalized_name='alex', weekly_capacity_hours=40)
        bea = Resource(employee_name='Bea', normalized_name='bea', weekly_capacity_hours=40)
        db.add_all([alex, bea]); db.flush()
        a1 = RPA(resource_id=alex.id, project_id=p1.id, role_name='Dev', billable_classification='Billable', assignment_status='Active')
        a2 = RPA(resource_id=alex.id, project_id=p2.id, role_name='Dev', billable_classification='Billable', assignment_status='Active')
        a3 = RPA(resource_id=bea.id, project_id=p1.id, role_name='QA', billable_classification='Non-Billable', assignment_status='Active')
        a4 = RPA(resource_id=bea.id, project_id=p3.id, role_name='QA', assignment_status='Active')
        db.add_all([a1, a2, a3, a4]); db.flush()
        db.add_all([CAC(assignment_id=a1.id, commitment_pct=100), CAC(assignment_id=a3.id, commitment_pct=50)])
        db.add(WPA(assignment_id=a1.id, week_start=date(2026, 11, 16), hours=40))  # historical week
        dm = db.scalar(select(User).where(User.email == 'dm@t.local'))
        db.add(UserPortfolioAccess(user_id=dm.id, client_id=ca.id))  # DM owns client Alpha (P1) only
        db.commit()
        IDS.update(p1=p1.id, p2=p2.id, p3=p3.id, alex=alex.id, bea=bea.id, a1=a1.id, a2=a2.id, a3=a3.id, a4=a4.id)
    finally:
        db.close()


def h(who):
    r = client.post('/api/auth/token', data={'username': f'{who}@t.local', 'password': PW})
    assert r.status_code == 200
    return {'Authorization': f'Bearer {r.json()["access_token"]}'}


def hours(aid, week):
    db = SessionLocal()
    try:
        row = db.scalar(select(WPA).where(WPA.assignment_id == aid, WPA.week_start == date.fromisoformat(week)))
        return row.hours if row else 0
    finally:
        db.close()


def put(who, aid, week, hrs, **kw):
    return client.put('/api/allocations', json={'assignment_id': aid, 'week_start': week, 'hours': hrs, **kw}, headers=h(who))


# --- permissions (PRD tests 10, 11; Super Admin allowed per the Resource Assignment Management requirement) ---
def test_only_authorized_roles_can_modify():
    assert put('pm', IDS['a1'], '2026-11-30', 8).status_code == 403
    assert put('admin', IDS['a1'], '2026-11-30', 8).status_code == 200
    assert put('rm', IDS['a1'], '2026-11-30', 8).status_code == 200
    assert put('dm', IDS['a1'], '2026-11-30', 10).status_code == 200      # DM inside portfolio
    assert put('dm', IDS['a2'], '2026-11-30', 10).status_code == 403      # DM outside portfolio
    assert hours(IDS['a1'], '2026-11-30') == 10


def test_planner_read_model_and_edit_flags():
    body = client.get('/api/planner?start=2026-11-25&weeks=4', headers=h('dm')).json()
    assert body['start'] == '2026-11-23' and len(body['weeks']) == 4 and body['current_week'] == '2026-11-23'
    projects = {p['name']: p for c in body['clients'] for p in c['projects']}
    assert projects['P1']['can_edit'] is True and projects['P2']['can_edit'] is False
    assert projects['P3 closed']['closed'] is True
    a1 = next(a for a in projects['P1']['assignments'] if a['id'] == IDS['a1'])
    assert a1['hours'][1] == 10 and a1['lifetime_total'] == 50 and a1['commitment_pct'] == 100
    ro = client.get('/api/planner?start=2026-11-23&weeks=4', headers=h('pm')).json()
    assert ro['can_edit_role'] is False and all(not p['can_edit'] for c in ro['clients'] for p in c['projects'])


# --- validation defaults ---
def test_past_weeks_locked_with_rm_override():
    r = put('rm', IDS['a1'], '2026-11-16', 20)
    assert r.status_code == 422 and 'Past weeks are locked' in str(r.json())
    assert put('dm', IDS['a1'], '2026-11-16', 20, override_past=True).status_code == 403
    assert put('rm', IDS['a1'], '2026-11-16', 36, override_past=True).status_code == 200
    assert put('rm', IDS['a1'], '2026-11-16', 40, override_past=True).status_code == 200  # restore
    db = SessionLocal()
    try:
        log = db.scalars(select(AuditLog).where(AuditLog.entity_id == str(IDS['a1']))).all()
        assert any('override_past' in (x.before_json or '') for x in log)
    finally:
        db.close()


def test_blocking_rules():
    assert put('rm', IDS['a1'], '2026-12-07', 7.25).status_code == 422             # not a 0.5 step
    assert put('rm', IDS['a1'], '2026-12-08', 8).status_code == 422                # not a Monday
    assert put('rm', IDS['a1'], '2027-02-01', 8).status_code == 422                # after project end
    assert put('rm', IDS['a4'], '2026-12-07', 8).status_code == 422                # closed project
    assert put('rm', IDS['a1'], '2026-12-07', 81).status_code == 422               # > 80
    assert put('rm', IDS['a1'], '2027-01-25', 8).status_code == 200                # week containing the end date is fine


def test_reducing_to_zero_allowed_outside_project_dates():
    db = SessionLocal()
    try:
        db.add(WPA(assignment_id=IDS['a1'], week_start=date(2027, 2, 8), hours=16)); db.commit()   # legacy bad data
    finally:
        db.close()
    assert put('rm', IDS['a1'], '2027-02-08', 8).status_code == 422
    assert put('rm', IDS['a1'], '2027-02-08', 0).status_code == 200
    assert hours(IDS['a1'], '2027-02-08') == 0


def test_concurrency_conflict():
    put('rm', IDS['a3'], '2026-12-14', 20)
    r = put('rm', IDS['a3'], '2026-12-14', 24, expected_hours=8)
    assert r.status_code == 409 and '20h' in r.json()['detail']
    assert put('rm', IDS['a3'], '2026-12-14', 24, expected_hours=20).status_code == 200


def test_warnings_over_capacity_and_commitment():
    put('rm', IDS['a1'], '2026-12-28', 40)
    r = put('rm', IDS['a2'], '2026-12-28', 8).json()
    assert any('over 40h capacity by 8h' in w for w in r['warnings'])
    r = put('rm', IDS['a3'], '2026-12-21', 30).json()                               # 50% commitment = 20h
    assert any('50% contractual commitment (20h)' in w for w in r['warnings'])
    assert put('rm', IDS['a3'], '2026-12-21', 20).json()['warnings'] == []


# --- bulk / copy / release, and history protection (PRD test 8) ---
def test_bulk_set_skip_existing_and_all_or_nothing():
    r = client.post('/api/allocations/bulk', json={'assignment_id': IDS['a3'], 'from_week': '2027-01-04', 'to_week': '2027-01-25',
                                                   'hours': 20, 'skip_existing': False}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['changed'] == 4
    put('rm', IDS['a3'], '2027-01-11', 12)
    r = client.post('/api/allocations/bulk', json={'assignment_id': IDS['a3'], 'from_week': '2027-01-04', 'to_week': '2027-01-25',
                                                   'hours': 16, 'skip_existing': True}, headers=h('rm')).json()
    assert r['skipped'] == 4 and r['changed'] == 0      # all 4 weeks already have hours
    assert hours(IDS['a3'], '2027-01-11') == 12
    r = client.post('/api/allocations/bulk', json={'assignment_id': IDS['a3'], 'from_week': '2027-01-18', 'to_week': '2027-02-15',
                                                   'hours': 10}, headers=h('rm'))
    assert r.status_code == 422 and len(r.json()['detail']['errors']) == 3          # 3 weeks after project end
    assert hours(IDS['a3'], '2027-01-18') == 20                                      # nothing saved
    assert hours(IDS['a1'], '2026-11-16') == 40                                      # history untouched


def test_copy_pattern():
    for wk, hr in [('2026-11-30', 10), ('2026-12-07', 20), ('2026-12-14', 0), ('2026-12-21', 30)]:
        put('rm', IDS['a1'], wk, hr)
    r = client.post('/api/allocations/copy', json={'source_assignment_id': IDS['a1'], 'source_from': '2026-11-30', 'source_to': '2026-12-21',
                                                   'target_from': '2027-01-04'}, headers=h('rm'))
    assert r.status_code == 200
    assert [hours(IDS['a1'], w) for w in ['2027-01-04', '2027-01-11', '2027-01-18', '2027-01-25']] == [10, 20, 0, 30]
    overlap = client.post('/api/allocations/copy', json={'source_assignment_id': IDS['a1'], 'source_from': '2026-11-30',
                                                         'source_to': '2026-12-21', 'target_from': '2026-12-14'}, headers=h('rm'))
    assert overlap.status_code == 422
    denied = client.post('/api/allocations/copy', json={'source_assignment_id': IDS['a1'], 'source_from': '2026-11-30', 'source_to': '2026-12-21',
                                                        'target_assignment_id': IDS['a2'], 'target_from': '2027-01-04'}, headers=h('dm'))
    assert denied.status_code == 403                                                 # DM can't write outside portfolio


def test_release_keeps_history():
    v = client.get(f'/api/assignments/{IDS["a1"]}', headers=h('rm')).json()['version']
    body = {'version': v, 'reason': 'Planned roll-off'}
    assert client.post(f'/api/assignments/{IDS["a1"]}/release', json={**body, 'effective_date': '2026-11-16'}, headers=h('rm')).status_code == 422
    r = client.post(f'/api/assignments/{IDS["a1"]}/release', json={**body, 'effective_date': '2026-12-07'}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['released_weeks'] >= 4 and r.json()['status'] == 'Released'
    assert hours(IDS['a1'], '2026-12-07') == 0 and hours(IDS['a1'], '2027-01-11') == 0   # weeks from the release date
    assert hours(IDS['a1'], '2026-11-30') == 10 and hours(IDS['a1'], '2026-11-16') == 40  # earlier weeks kept
    db = SessionLocal()
    try:
        a = db.get(RPA, IDS['a1'])
        assert a.lifecycle_status == 'Released' and a.end_date == date(2026, 12, 6)       # logical deletion, row kept
    finally:
        db.close()


# --- resource assignment ---
def test_create_assignment_rules():
    body = {'project_id': IDS['p2'], 'resource_id': IDS['bea'], 'role_name': 'Dev', 'billable_classification': 'Billable', 'commitment_pct': 50,
            'start_date': '2026-11-23', 'end_date': '2027-03-31', 'weekly_hours': 0}   # 0 = plan later (empty would derive 20h from 50%)
    assert client.post('/api/assignments', json=body, headers=h('pm')).status_code == 403
    assert client.post('/api/assignments', json=body, headers=h('dm')).status_code == 403   # P2 outside DM portfolio
    r = client.post('/api/assignments', json=body, headers=h('rm'))
    assert r.status_code == 201
    assert client.post('/api/assignments', json=body, headers=h('rm')).status_code == 409
    assert client.post('/api/assignments', json={**body, 'project_id': IDS['p3']}, headers=h('rm')).status_code == 422
    assert put('rm', r.json()['id'], '2026-12-07', 20).status_code == 200


# --- heat map reflects planner changes (PRD test 14) ---
def test_heatmap_reflects_planner_changes():
    put('rm', IDS['a3'], '2027-01-04', 32)
    row = next(x for x in client.get('/api/heatmap?week_start=2027-01-04', headers=h('pm')).json()['resources'] if x['resource'] == 'Bea')
    assert row['planned_hours'] == 32 and row['planned_pct'] == 80
