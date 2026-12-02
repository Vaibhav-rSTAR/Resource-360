"""Resource Assignment Management: requirement section 10 test cases 1-18 (numbered in comments)."""
from datetime import date
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from app.main import app
from app.db import Base, engine, SessionLocal
from app.models import (Role, User, Client, Project, Resource, ResourceProjectAssignment as RPA, UserPortfolioAccess,
                        WeeklyPlannedAllocation as WPA, WeeklyActualHours, ContractualAllocationCommitment as CAC, AuditLog)
from app.core.security import hash_password
import app.api.planner as planner_api

client = TestClient(app)
safe_client = TestClient(app, raise_server_exceptions=False)
PW = 'correct-horse'
IDS = {}


def setup_module():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        roles = {n: Role(name=n) for n in ['Super Administrator', 'Resource Manager', 'Delivery Manager', 'Project Manager']}
        db.add_all(roles.values()); db.flush()
        for who, role in [('admin', 'Super Administrator'), ('rm', 'Resource Manager'), ('dm', 'Delivery Manager'), ('pm', 'Project Manager')]:
            db.add(User(email=f'{who}@t.local', password_hash=hash_password(PW), role_id=roles[role].id))
        alpha, beta = Client(name='Alpha'), Client(name='Beta'); db.add_all([alpha, beta]); db.flush()
        p1 = Project(client_id=alpha.id, name='P1', status='Active', start_date=date(2026, 11, 1), end_date=date(2027, 6, 30))
        p2 = Project(client_id=beta.id, name='P2', status='Active')
        p3 = Project(client_id=alpha.id, name='P3 inactive', status='Inactive')
        db.add_all([p1, p2, p3]); db.flush()
        people = {n: Resource(employee_name=n, normalized_name=n.lower(), weekly_capacity_hours=40) for n in ['Alex', 'Bea', 'Cy', 'Dan', 'Eve']}
        people['Gone'] = Resource(employee_name='Gone', normalized_name='gone', weekly_capacity_hours=40, active=False)
        db.add_all(people.values()); db.flush()
        dm = db.scalar(select(User).where(User.email == 'dm@t.local'))
        db.add(UserPortfolioAccess(user_id=dm.id, client_id=alpha.id))       # DM manages client Alpha (P1) only
        db.commit()
        IDS.update(alpha=alpha.id, beta=beta.id, p1=p1.id, p2=p2.id, p3=p3.id, **{n.lower(): r.id for n, r in people.items()})
    finally:
        db.close()


def h(who):
    r = client.post('/api/auth/token', data={'username': f'{who}@t.local', 'password': PW})
    return {'Authorization': f'Bearer {r.json()["access_token"]}'}


def new(who='rm', **kw):
    body = {'client_id': IDS['alpha'], 'project_id': IDS['p1'], 'resource_id': IDS['alex'], 'role_name': 'Developer',
            'billable_classification': 'Billable', 'commitment_pct': 50, 'start_date': '2026-11-23', 'end_date': '2027-01-31',
            'weekly_hours': 20, 'comments': 'Initial staffing'}
    body.update(kw)
    return client.post('/api/assignments', json=body, headers=h(who))


def detail(aid, who='rm'):
    return client.get(f'/api/assignments/{aid}', headers=h(who)).json()


def hours(aid, week):
    db = SessionLocal()
    try:
        row = db.scalar(select(WPA).where(WPA.assignment_id == aid, WPA.week_start == date.fromisoformat(week)))
        return row.hours if row else 0
    finally:
        db.close()


def heat(week, name):
    rows = client.get(f'/api/heatmap?week_start={week}', headers=h('pm')).json()['resources']
    return next(x for x in rows if x['resource'] == name)


# 1. create a valid assignment (+ 16 audit)
def test_create_valid_assignment():
    r = new()
    assert r.status_code == 201, r.text
    body = r.json()
    assert body['weeks_filled'] == 10 and body['version'] == 1        # 23 Nov .. 25 Jan
    IDS['a_alex'] = body['id']
    d = detail(body['id'])
    assert d['lifecycle_status'] == 'Active' and d['commitment_pct'] == 50 and d['start_date'] == '2026-11-23'
    assert d['comments'] == 'Initial staffing' and d['lifetime_total'] == 200
    audit = client.get(f'/api/assignments/{body["id"]}/history', headers=h('rm')).json()
    assert audit[0]['action'] == 'create' and audit[0]['changed_by'] == 'rm@t.local' and audit[0]['effective_date'] == '2026-11-23'
    assert (audit[0]['assignment_id'], audit[0]['client'], audit[0]['project'], audit[0]['resource']) == (body['id'], 'Alpha', 'P1', 'Alex')


def test_create_validation():
    assert new(billable_classification=None, resource_id=IDS['bea']).status_code == 422          # mandatory
    assert new(resource_id=IDS['bea'], end_date='2026-11-01').status_code == 422                 # end before start
    assert new(resource_id=IDS['bea'], client_id=IDS['beta']).status_code == 422                 # project not in client
    assert new(resource_id=99999).status_code == 404                                              # not in Resource Master
    assert new(resource_id=IDS['bea'], start_date='2026-10-01').status_code == 422                # before project start
    assert new(resource_id=IDS['bea'], weekly_hours=-5).status_code == 422                        # negative hours
    past = new(resource_id=IDS['eve'], start_date='2026-11-02', end_date='2026-12-13', weekly_hours=8).json()
    assert past['past_weeks_skipped'] == 3 and past['weeks_filled'] == 3                          # history not back-filled


# 15. duplicates
def test_duplicate_detected():
    r = new()
    assert r.status_code == 409 and 'Duplicate assignment' in r.json()['detail']


# 2. update + 5/8 history preserved + concurrency
def test_update_assignment_effective_dated():
    aid = IDS['a_alex']
    db = SessionLocal()
    try:   # simulate a historical week (before the current week of 23 Nov)
        db.get(RPA, aid).start_date = date(2026, 11, 9)
        db.add(WPA(assignment_id=aid, week_start=date(2026, 11, 16), hours=40)); db.commit()
    finally:
        db.close()
    v = detail(aid)['version']
    r = client.put(f'/api/assignments/{aid}', json={'version': v, 'role_name': 'Senior Developer', 'billable_classification': 'Non-Billable',
                                                    'commitment_pct': 100, 'commitment_effective_from': '2027-01-04',
                                                    'weekly_hours': 30, 'weekly_effective_from': '2026-12-07',
                                                    'comments': 'Scope increase', 'reason': 'Client CR-12'}, headers=h('rm'))
    assert r.status_code == 200, r.text
    assert r.json()['version'] == v + 1
    d = detail(aid)
    assert d['role'] == 'Senior Developer' and d['billable'] == 'Non-Billable'
    assert [(c['pct'], c['from'], c['to']) for c in d['commitments']] == [(50, '2026-11-23', '2027-01-03'), (100, '2027-01-04', None)]
    assert hours(aid, '2026-11-16') == 40 and hours(aid, '2026-11-23') == 20 and hours(aid, '2026-11-30') == 20   # history untouched
    assert hours(aid, '2026-12-07') == 30 and hours(aid, '2027-01-25') == 30
    stale = client.put(f'/api/assignments/{aid}', json={'version': v, 'comments': 'late edit'}, headers=h('rm'))
    assert stale.status_code == 409                                                               # concurrency
    shorten = client.put(f'/api/assignments/{aid}', json={'version': v + 1, 'end_date': '2026-11-15'}, headers=h('rm'))
    assert shorten.status_code == 422                                                             # would hide past hours


# 7, 8, 9, 10, 11: calculations through the API
def test_aggregation_capacity_contractual_and_actual():
    a = new(resource_id=IDS['dan'], role_name='Dev', weekly_hours=20, commitment_pct=50).json()['id']
    b = new(resource_id=IDS['dan'], client_id=IDS['beta'], project_id=IDS['p2'], role_name='Dev', weekly_hours=20, commitment_pct=None).json()['id']
    row = heat('2026-12-07', 'Dan')
    assert row['planned_hours'] == 40 and row['planned_pct'] == 100 and row['available_hours'] == 0      # 20+20 = 100%
    c = new(resource_id=IDS['dan'], role_name='QA', weekly_hours=4, commitment_pct=None, confirm_overlap=True).json()['id']  # 2nd role on P1
    client.put('/api/allocations', json={'assignment_id': b, 'week_start': '2026-12-07', 'hours': 12}, headers=h('rm'))
    assert heat('2026-12-07', 'Dan')['planned_pct'] == 90                                                # 20+12+4 = 90%
    client.put('/api/allocations', json={'assignment_id': c, 'week_start': '2026-12-14', 'hours': 0}, headers=h('rm'))
    client.put('/api/allocations', json={'assignment_id': a, 'week_start': '2026-12-14', 'hours': 40}, headers=h('rm'))
    w = client.put('/api/allocations', json={'assignment_id': b, 'week_start': '2026-12-14', 'hours': 8}, headers=h('rm')).json()
    assert any('over 40h capacity by 8h' in x for x in w['warnings'])                                     # 40+8 alert
    row = heat('2026-12-14', 'Dan')
    assert row['planned_pct'] == 120 and row['over_allocation_hours'] == 8
    assert detail(a)['commitment_pct'] == 50                                                             # contractual unchanged
    db = SessionLocal()
    try:
        db.add(WeeklyActualHours(assignment_id=a, week_start=date(2026, 12, 21), hours=32)); db.commit()
    finally:
        db.close()
    client.put('/api/allocations', json={'assignment_id': b, 'week_start': '2026-12-21', 'hours': 20}, headers=h('rm'))
    client.put('/api/allocations', json={'assignment_id': c, 'week_start': '2026-12-21', 'hours': 0}, headers=h('rm'))   # 20+20 planned
    row = heat('2026-12-21', 'Dan')
    assert row['planned_pct'] == 100 and row['actual_pct'] == 80                                         # actual is independent
    alloc = client.get(f'/api/assignments/{a}/allocations?from_week=2026-12-14&to_week=2026-12-14', headers=h('pm')).json()
    assert alloc['weeks'][0]['person_total_hours'] == 48 and alloc['weeks'][0]['over_allocated'] is True


# 3, 4, 6, 5: release
def test_release_is_logical_and_preserves_history():
    aid = new(resource_id=IDS['bea'], weekly_hours=16).json()['id']
    db = SessionLocal()
    try:
        db.add(WPA(assignment_id=aid, week_start=date(2026, 11, 16), hours=40)); db.commit()
    finally:
        db.close()
    v = detail(aid)['version']
    assert client.post(f'/api/assignments/{aid}/release', json={'version': v, 'effective_date': '2026-12-07'}, headers=h('rm')).status_code == 422  # reason
    r = client.post(f'/api/assignments/{aid}/release', json={'version': v, 'effective_date': '2026-12-07', 'reason': 'Planned roll-off',
                                                             'comments': 'Moving to P2'}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['status'] == 'Released' and r.json()['released_weeks'] == 8
    d = detail(aid)
    assert d['lifecycle_status'] == 'Released' and d['release_reason'] == 'Planned roll-off' and d['end_date'] == '2026-12-06'
    assert hours(aid, '2026-11-16') == 40 and hours(aid, '2026-11-30') == 16 and hours(aid, '2026-12-07') == 0 and hours(aid, '2027-01-25') == 0
    db = SessionLocal()
    try:
        assert db.get(RPA, aid) is not None and db.get(Resource, IDS['bea']) is not None   # not deleted; Resource Master intact
    finally:
        db.close()
    # Release dated in the future (7 Dec): still assigned until then (PRD 3.4) - weeks before it stay editable.
    assert d['effective_status'] == 'Active' and d['release_scheduled'] is True
    assert client.put('/api/allocations', json={'assignment_id': aid, 'week_start': '2026-11-30', 'hours': 8}, headers=h('rm')).status_code == 200
    assert client.put('/api/allocations', json={'assignment_id': aid, 'week_start': '2026-12-07', 'hours': 8}, headers=h('rm')).status_code == 422
    listed = client.get(f'/api/assignments?resource_id={IDS["bea"]}', headers=h('pm')).json()['items']
    assert any(x['id'] == aid and x['release_scheduled'] for x in listed)                    # appears as assigned until release
    d = detail(aid)
    assert client.put(f'/api/assignments/{aid}', json={'version': d['version'], 'comments': 'x'}, headers=h('rm')).status_code == 422
    assert client.post(f'/api/assignments/{aid}/release', json={'version': d['version'], 'effective_date': '2026-12-14', 'reason': 'x'}, headers=h('rm')).status_code == 422
    assert new(resource_id=IDS['bea'], start_date='2027-02-01', end_date='2027-03-31').status_code == 201  # re-assign after release
    actions = [x['action'] for x in client.get(f'/api/assignments/{aid}/history', headers=h('rm')).json()]
    assert actions[:3] == ['upsert', 'release', 'create']


def test_release_before_start_is_cancelled():
    aid = new(resource_id=IDS['cy'], start_date='2027-01-04', end_date='2027-02-28', weekly_hours=10).json()['id']
    r = client.post(f'/api/assignments/{aid}/release', json={'version': 1, 'effective_date': '2026-12-01', 'reason': 'Assignment cancelled'}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['status'] == 'Cancelled' and r.json()['released_hours'] == 80


# 12, 13, 14: authorization
def test_permissions():
    aid = IDS['a_alex']
    v = detail(aid)['version']
    p2 = dict(client_id=IDS['beta'], project_id=IDS['p2'], resource_id=IDS['eve'], role_name='Analyst')
    assert new('pm', resource_id=IDS['eve'], role_name='X').status_code == 403
    assert client.put(f'/api/assignments/{aid}', json={'version': v, 'comments': 'pm'}, headers=h('pm')).status_code == 403
    assert client.post(f'/api/assignments/{aid}/release', json={'version': v, 'effective_date': '2027-01-04', 'reason': 'x'}, headers=h('pm')).status_code == 403
    assert client.put(f'/api/assignments/{aid}/allocations', json={'changes': [{'week_start': '2027-01-04', 'hours': 1}]}, headers=h('pm')).status_code == 403
    assert new('dm', **p2).status_code == 403                                                            # outside DM portfolio
    assert new('dm', resource_id=IDS['eve'], role_name='DM-added', confirm_overlap=True).status_code == 201  # inside portfolio
    assert client.put(f'/api/assignments/{aid}', json={'version': v, 'comments': 'dm edit'}, headers=h('dm')).status_code == 200
    assert new('rm', **p2).status_code == 201                                                            # RM organization-wide
    assert new('admin', **{**p2, 'role_name': 'Architect'}, confirm_overlap=True).status_code == 201    # Super Admin per requirement
    assert client.put(f'/api/assignments/{aid}', json={'version': v + 1, 'override_past': True, 'comments': 'x'}, headers=h('dm')).status_code == 403


def test_weekly_allocation_batch_api():
    aid = IDS['a_alex']
    r = client.put(f'/api/assignments/{aid}/allocations', json={'changes': [{'week_start': '2027-01-04', 'hours': 24, 'expected_hours': 30},
                                                                          {'week_start': '2027-01-11', 'hours': 24, 'expected_hours': 30}]}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['changed'] == 2
    stale = client.put(f'/api/assignments/{aid}/allocations', json={'changes': [{'week_start': '2027-01-18', 'hours': 10, 'expected_hours': 0},
                                                                              {'week_start': '2027-01-25', 'hours': 10}]}, headers=h('rm'))
    assert stale.status_code == 409 and hours(aid, '2027-01-25') == 30                                   # all-or-nothing
    neg = client.put(f'/api/assignments/{aid}/allocations', json={'changes': [{'week_start': '2027-01-18', 'hours': -1}]}, headers=h('rm'))
    assert neg.status_code == 422


# 17: transaction rollback
def test_failed_transaction_rolls_back(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('simulated failure after allocations were written')
    monkeypatch.setattr(planner_api, 'write_audit', boom)
    r = safe_client.post('/api/assignments', headers=h('rm'), json={'client_id': IDS['alpha'], 'project_id': IDS['p1'], 'resource_id': IDS['cy'],
                         'role_name': 'Rollback', 'billable_classification': 'Billable', 'start_date': '2026-11-23', 'end_date': '2026-12-31', 'weekly_hours': 8})
    assert r.status_code == 500
    db = SessionLocal()
    try:
        assert db.scalar(select(RPA).where(RPA.role_name == 'Rollback')) is None
        assert db.scalar(select(CAC).join(RPA, RPA.id == CAC.assignment_id).where(RPA.role_name == 'Rollback')) is None
    finally:
        db.close()


# 18: dependent modules read the same records
def test_changes_reflected_across_modules():
    aid = new(resource_id=IDS['eve'], role_name='Sync', start_date='2027-03-01', end_date='2027-03-28', weekly_hours=12).json()['id']
    assert heat('2027-03-01', 'Eve')['planned_hours'] == 12
    av = client.get('/api/availability?start=2027-03-01&days=28', headers=h('pm')).json()
    assert next(x for x in av['resources'] if x['resource'] == 'Eve')['planned_hours'] == 48
    pl = client.get('/api/planner?start=2027-03-01&weeks=4', headers=h('pm')).json()
    assert any(a['id'] == aid and a['hours'] == [12, 12, 12, 12] for c in pl['clients'] for p in c['projects'] for a in p['assignments'])
    lst = client.get('/api/assignments?q=sync&start=2027-03-01&weeks=4', headers=h('pm')).json()
    assert lst['total'] == 1 and lst['items'][0]['window_total'] == 48
    client.post(f'/api/assignments/{aid}/release', json={'version': 1, 'effective_date': '2027-03-15', 'reason': 'Planned roll-off'}, headers=h('rm'))
    assert heat('2027-03-15', 'Eve')['planned_hours'] == 0 and heat('2027-03-08', 'Eve')['planned_hours'] == 12
    av = client.get('/api/availability?start=2027-03-01&days=28', headers=h('pm')).json()
    assert next(x for x in av['resources'] if x['resource'] == 'Eve')['planned_hours'] == 24
    still = client.get('/api/assignments?q=sync', headers=h('pm')).json()                                  # assigned until 15 Mar
    assert still['total'] == 1 and still['items'][0]['release_scheduled'] is True
    assert client.get('/api/assignments?q=sync&status=Released', headers=h('pm')).json()['total'] == 0
    # A release effective today is in effect immediately: no longer listed as active.
    now_id = new(resource_id=IDS['eve'], role_name='Now', start_date='2027-03-29', end_date='2027-04-30', weekly_hours=8).json()['id']
    client.post(f'/api/assignments/{now_id}/release', json={'version': 1, 'effective_date': '2026-11-25', 'reason': 'Assignment cancelled'}, headers=h('rm'))
    assert client.get('/api/assignments?q=now', headers=h('pm')).json()['total'] == 0
    assert client.get('/api/assignments?q=now&status=Cancelled', headers=h('pm')).json()['total'] == 1


def test_list_filter_sort_paginate():
    r = client.get('/api/assignments?status=All&sort=resource&order=asc&page_size=3&page=1', headers=h('pm')).json()
    assert r['page_size'] == 3 and len(r['items']) == 3 and r['pages'] == -(-r['total'] // 3)
    names = [x['resource'] for x in r['items']]
    assert names == sorted(names, key=str.lower)
    only_beta = client.get(f'/api/assignments?client_id={IDS["beta"]}&status=All', headers=h('pm')).json()
    assert only_beta['total'] >= 1 and all(x['client'] == 'Beta' for x in only_beta['items'])
    dan = client.get(f'/api/assignments?resource_id={IDS["dan"]}', headers=h('pm')).json()
    assert dan['total'] == 3 and {x['resource'] for x in dan['items']} == {'Dan'}
    assert client.get('/api/assignments?sort=nonsense', headers=h('pm')).status_code == 422


# ---- PRD [Excel Capability] gap fixes ----
def test_inactive_project_and_inactive_employee_rejected():                       # PRD 8.1
    r = new(project_id=IDS['p3'], resource_id=IDS['cy'], role_name='Any')
    assert r.status_code == 422 and 'inactive project' in r.json()['detail']
    r = new(resource_id=IDS['gone'], role_name='Any')
    assert r.status_code == 422 and 'inactive in Resource Master' in r.json()['detail']


def test_overlapping_assignment_detected_and_confirmable():                        # PRD 5.4, 8.10, AC13
    r = new(role_name='Tester', resource_id=IDS['alex'])                           # Alex already on P1 23 Nov - 31 Jan
    body = r.json()['detail']
    assert r.status_code == 409 and body['code'] == 'overlap' and body['conflicts'][0]['id'] == IDS['a_alex']
    assert new(role_name='Tester', resource_id=IDS['alex'], start_date='2027-02-01', end_date='2027-03-31').status_code == 201  # no overlap
    assert new(role_name='Reviewer', resource_id=IDS['alex'], confirm_overlap=True).status_code == 201                         # confirmed
    v = detail(IDS['a_alex'])['version']
    r = client.put(f'/api/assignments/{IDS["a_alex"]}', json={'version': v, 'end_date': '2027-03-31'}, headers=h('rm'))
    assert r.status_code == 409 and r.json()['detail']['code'] == 'overlap'      # extending into the 'Tester' period


def test_audit_history_access_and_content():                                       # PRD 9, AC12
    assert client.get(f'/api/assignments/{IDS["a_alex"]}/history', headers=h('pm')).status_code == 403
    assert client.get('/api/audit', headers=h('pm')).status_code == 403
    a1 = client.get(f'/api/assignments/{IDS["a_alex"]}/history', headers=h('admin')).json()
    assert a1 == client.get(f'/api/assignments/{IDS["a_alex"]}/audit', headers=h('admin')).json()      # /history == /audit
    upd = next(x for x in a1 if x['action'] == 'update' and 'role' in (x['before'] or {}))
    assert upd['before']['role'] == 'Developer' and upd['after']['role'] == 'Senior Developer' and upd['reason'] == 'Client CR-12'
    assert upd['effective_date'] and upd['changed_by'] == 'rm@t.local' and upd['client'] == 'Alpha' and upd['resource'] == 'Alex'
    g = client.get('/api/audit?action=release&page_size=100', headers=h('rm')).json()
    assert g['total'] >= 3 and all(x['action'] == 'release' and x['resource'] for x in g['items'])
    assert client.get('/api/audit?q=alex', headers=h('rm')).json()['total'] >= 2


def test_project_status_and_role_filters_and_role_list():                          # PRD 3.1
    roles = client.get('/api/assignment-roles', headers=h('pm')).json()
    assert {'Senior Developer', 'Dev', 'QA'} <= set(roles)
    qa = client.get('/api/assignments?role=QA&status=All', headers=h('pm')).json()
    assert qa['total'] >= 1 and all(x['role'] == 'QA' for x in qa['items'])
    active_proj = client.get('/api/assignments?project_status=Active&status=All&page_size=200', headers=h('pm')).json()
    assert active_proj['total'] >= 1 and all(x['project_status'] == 'Active' for x in active_proj['items'])
    assert client.get('/api/assignments?project_status=Inactive&status=All', headers=h('pm')).json()['total'] == 0
