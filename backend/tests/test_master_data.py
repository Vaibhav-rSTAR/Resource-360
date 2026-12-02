"""Client & Project Management (Create / Edit / Close) - requirement section 16 tests."""
from datetime import date
from fastapi.testclient import TestClient
from sqlalchemy import select, func, event
from sqlalchemy.orm import Session
from app.main import app
from app.db import Base, engine, SessionLocal
from app.models import (Role, User, Client, Project, Resource, ResourceProjectAssignment as RPA, UserPortfolioAccess,
                        WeeklyPlannedAllocation as WPA, AuditLog)
from app.core.security import hash_password
import app.api.master_data as md

client = TestClient(app)
safe = TestClient(app, raise_server_exceptions=False)
PW = 'correct-horse'
IDS = {}


def setup_module():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        roles = {n: Role(name=n) for n in ['Super Administrator', 'Resource Manager', 'Delivery Manager', 'Project Manager', 'PMO']}
        db.add_all(roles.values()); db.flush()
        for who, role in [('admin', 'Super Administrator'), ('rm', 'Resource Manager'), ('dm', 'Delivery Manager'), ('pm', 'Project Manager'), ('pmo', 'PMO')]:
            db.add(User(email=f'{who}@t.local', password_hash=hash_password(PW), role_id=roles[role].id))
        legacy = Client(name='Legacy Co')                                    # imported client: no code
        db.add(legacy); db.flush()
        lp = Project(client_id=legacy.id, name='Legacy Project', status='Active', start_date=date(2026, 1, 1), end_date=date(2027, 6, 30))
        db.add(lp); db.flush()
        alex = Resource(employee_name='Alex', normalized_name='alex'); bea = Resource(employee_name='Bea', normalized_name='bea')
        db.add_all([alex, bea]); db.flush()
        a = RPA(resource_id=alex.id, project_id=lp.id, role_name='Dev', billable_classification='Billable', lifecycle_status='Active')
        db.add(a); db.flush()
        db.add_all([WPA(assignment_id=a.id, week_start=date(2026, 11, 16), hours=40),       # history
                    WPA(assignment_id=a.id, week_start=date(2026, 11, 30), hours=40),
                    WPA(assignment_id=a.id, week_start=date(2026, 12, 7), hours=40),
                    WPA(assignment_id=a.id, week_start=date(2027, 1, 4), hours=40)])
        dm = db.scalar(select(User).where(User.email == 'dm@t.local'))
        db.add(UserPortfolioAccess(user_id=dm.id, client_id=legacy.id))
        db.commit()
        users = {u.email.split('@')[0]: u.id for u in db.scalars(select(User)).all()}
        IDS.update(legacy=legacy.id, lp=lp.id, alex=alex.id, bea=bea.id, a_legacy=a.id, **{f'u_{k}': v for k, v in users.items()})
    finally:
        db.close()


def h(who):
    return {'Authorization': f'Bearer {client.post("/api/auth/token", data={"username": f"{who}@t.local", "password": PW}).json()["access_token"]}'}


def count(model):
    db = SessionLocal()
    try:
        return db.scalar(select(func.count()).select_from(model))
    finally:
        db.close()


def new_client(who='rm', **kw):
    body = {'name': 'Acme Corp', 'code': 'ACME', 'description': 'Manufacturing', 'client_partner_user_id': IDS['u_admin'],
            'account_manager_user_id': IDS['u_rm'], 'start_date': '2026-01-01', 'end_date': '2028-12-31', 'comments': 'New logo'}
    body.update(kw)
    return client.post('/api/clients', json=body, headers=h(who))


def new_project(who='rm', **kw):
    body = {'client_id': IDS.get('acme'), 'name': 'Acme Portal', 'code': 'ACME-P1', 'project_manager_user_id': IDS['u_pm'],
            'delivery_manager_user_id': IDS['u_dm'], 'project_type': 'Fixed Price', 'billable_classification': 'Billable',
            'start_date': '2026-11-02', 'end_date': '2027-03-31', 'sow_start_date': '2026-11-01', 'sow_end_date': '2027-03-31'}
    body.update(kw)
    return client.post('/api/projects', json=body, headers=h(who))


# ---------------- clients ----------------
def test_client_create_validate_duplicates():
    assert new_client(code=None).status_code == 422                                        # mandatory code
    assert new_client(name='').status_code == 422                                          # mandatory name
    assert new_client(end_date='2025-01-01').status_code == 422                            # end before start
    assert new_client(client_partner_user_id=99999).status_code == 422                     # must be existing user
    r = new_client()
    assert r.status_code == 201, r.text
    IDS['acme'] = r.json()['id']
    assert new_client(name='Other', code='acme').status_code == 409                        # duplicate code (case-insensitive)
    assert new_client(name='ACME corp', code='ACME2').status_code == 409                   # duplicate name
    listed = {c['id']: c for c in client.get('/api/clients', headers=h('pm')).json()}
    c = listed[IDS['acme']]
    assert c['code'] == 'ACME' and c['status'] == 'Active' and c['client_partner'] == 'admin@t.local' and c['account_manager'] == 'rm@t.local'
    db = SessionLocal()
    try:
        assert db.get(Client, IDS['acme']).description == 'Manufacturing'                  # persisted
    finally:
        db.close()


def test_client_edit():
    c = client.get(f'/api/clients/{IDS["acme"]}', headers=h('rm')).json()
    r = client.put(f'/api/clients/{IDS["acme"]}', json={'version': c['version'], 'name': 'Acme Corporation', 'comments': 'Renamed'}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['version'] == c['version'] + 1
    assert client.put(f'/api/clients/{IDS["acme"]}', json={'version': c['version'], 'comments': 'stale'}, headers=h('rm')).status_code == 409
    v = r.json()['version']
    assert client.put(f'/api/clients/{IDS["acme"]}', json={'version': v, 'status': 'Closed'}, headers=h('rm')).status_code == 422  # use Close
    assert client.put(f'/api/clients/{IDS["acme"]}', json={'version': v, 'account_manager_user_id': 4242}, headers=h('rm')).status_code == 422
    assert client.get(f'/api/clients/{IDS["acme"]}', headers=h('pm')).json()['name'] == 'Acme Corporation'


def test_client_permissions():
    assert new_client('pm', name='X', code='X1').status_code == 403
    assert new_client('dm', name='X', code='X1').status_code == 403                        # DMs cannot create clients
    legacy = client.get(f'/api/clients/{IDS["legacy"]}', headers=h('dm')).json()
    assert client.put(f'/api/clients/{IDS["legacy"]}', json={'version': legacy['version'], 'code': 'LEG'}, headers=h('dm')).status_code == 200  # in portfolio
    acme = client.get(f'/api/clients/{IDS["acme"]}', headers=h('dm')).json()
    assert client.put(f'/api/clients/{IDS["acme"]}', json={'version': acme['version'], 'comments': 'dm'}, headers=h('dm')).status_code == 403
    assert client.post(f'/api/clients/{IDS["acme"]}/close', json={'version': acme['version'], 'effective_date': '2026-12-01', 'reason': 'x'}, headers=h('pm')).status_code == 403


# ---------------- projects ----------------
def test_project_create_validate():
    assert new_project(start_date='2027-04-01', end_date='2027-03-01').status_code == 422   # start after end
    assert new_project(project_type='Bogus').status_code == 422
    assert new_project(start_date=None).status_code == 422                                   # mandatory start
    r = new_project()
    assert r.status_code == 201, r.text
    IDS['acme_p1'] = r.json()['id']
    assert r.json()['status'] == 'Active'                                                   # started already -> Active
    assert new_project(name='Other', code='acme-p1').status_code == 409                    # duplicate code
    assert new_project(code='ACME-P9').status_code == 409                                   # duplicate name in client
    p2 = new_project(name='Acme Future', code='ACME-P2', start_date='2027-02-01', end_date='2027-06-30').json()
    IDS['acme_p2'] = p2['id']
    assert p2['status'] == 'Planned'
    assert new_project('pm', name='PM try', code='PM-1').status_code == 403
    assert new_project('dm', name='DM try', code='DM-1').status_code == 403                 # Acme outside DM portfolio
    assert new_project('dm', client_id=IDS['legacy'], name='DM project', code='DM-1').status_code == 201  # inside portfolio


def test_new_project_usable_in_assignment_management():                                    # integration 1, 2
    projects = {p['id']: p for p in client.get('/api/projects', headers=h('pm')).json()}
    assert projects[IDS['acme_p1']]['accepts_assignments'] is True and projects[IDS['acme_p1']]['client'] == 'Acme Corporation'
    r = client.post('/api/assignments', json={'client_id': IDS['acme'], 'project_id': IDS['acme_p1'], 'resource_id': IDS['bea'], 'role_name': 'QA',
                                              'billable_classification': 'Billable', 'start_date': '2026-11-23', 'end_date': '2027-03-28',
                                              'weekly_hours': 20}, headers=h('rm'))
    assert r.status_code == 201, r.text
    IDS['a_bea'] = r.json()['id']
    pl = client.get('/api/planner?start=2026-11-23&weeks=4', headers=h('pm')).json()
    assert any(p['id'] == IDS['acme_p1'] for c in pl['clients'] for p in c['projects'])


def test_project_edit_status_and_rename_propagates():
    p = client.get(f'/api/projects/{IDS["acme_p1"]}', headers=h('rm')).json()
    r = client.put(f'/api/projects/{IDS["acme_p1"]}', json={'version': p['version'], 'name': 'Acme Customer Portal', 'project_type': 'Time & Material'}, headers=h('rm'))
    assert r.status_code == 200
    v = r.json()['version']
    assert client.put(f'/api/projects/{IDS["acme_p1"]}', json={'version': v, 'status': 'Planned'}, headers=h('rm')).status_code == 422   # Active->Planned
    assert client.put(f'/api/projects/{IDS["acme_p1"]}', json={'version': v, 'status': 'Closed'}, headers=h('rm')).status_code == 422    # use Close
    assert client.put(f'/api/projects/{IDS["acme_p1"]}', json={'version': v, 'status': 'Cancelled'}, headers=h('rm')).status_code == 422 # not from Active
    assert client.put(f'/api/projects/{IDS["acme_p1"]}', json={'version': v, 'status': 'On Hold'}, headers=h('rm')).status_code == 200
    rows = client.get('/api/heatmap?week_start=2026-11-30', headers=h('pm')).json()['resources']
    assert any(d['project'] == 'Acme Customer Portal' for x in rows for d in x['details'])  # rename reflected
    a = client.get(f'/api/assignments/{IDS["a_bea"]}', headers=h('pm')).json()
    assert a['project'] == 'Acme Customer Portal'


def test_project_date_change_impact_is_shown_and_nothing_deleted():
    p = client.get(f'/api/projects/{IDS["acme_p1"]}', headers=h('rm')).json()
    before = count(WPA)
    r = client.put(f'/api/projects/{IDS["acme_p1"]}', json={'version': p['version'], 'end_date': '2026-12-31'}, headers=h('rm'))
    assert r.status_code == 409 and r.json()['detail']['code'] == 'date_impact'
    imp = r.json()['detail']['impact'][0]
    assert imp['resource'] == 'Bea' and imp['weeks_outside'] == 12 and imp['hours_outside'] == 240
    assert client.get(f'/api/projects/{IDS["acme_p1"]}', headers=h('rm')).json()['end_date'] == '2027-03-31'   # unchanged
    r = client.put(f'/api/projects/{IDS["acme_p1"]}', json={'version': p['version'], 'end_date': '2026-12-31', 'confirm_date_impact': True}, headers=h('rm'))
    assert r.status_code == 200 and count(WPA) == before                                   # allocations untouched
    v = r.json()['version']
    client.put(f'/api/projects/{IDS["acme_p1"]}', json={'version': v, 'end_date': '2027-03-31'}, headers=h('rm'))   # restore


def test_project_close_requires_release_confirmation_and_releases_future_only():
    p = client.get(f'/api/projects/{IDS["lp"]}', headers=h('rm')).json()
    assert p['active_assignments'] == 1 and p['future_hours'] == 120
    body = {'version': p['version'], 'effective_date': '2026-12-07', 'reason': 'Engagement completed', 'comments': 'Wrap-up'}
    r = client.post(f'/api/projects/{IDS["lp"]}/close', json=body, headers=h('rm'))
    assert r.status_code == 409 and r.json()['detail']['code'] == 'active_assignments' and r.json()['detail']['future_hours'] == 80
    assert client.get(f'/api/projects/{IDS["lp"]}', headers=h('rm')).json()['status'] == 'Active'            # nothing changed
    rows_before, assignments_before, projects_before = count(WPA), count(RPA), count(Project)
    r = client.post(f'/api/projects/{IDS["lp"]}/close', json={**body, 'release_assignments': True}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['assignments_released'] == 1 and r.json()['hours_released'] == 80
    d = client.get(f'/api/projects/{IDS["lp"]}', headers=h('pm')).json()
    assert d['status'] == 'Closed' and d['close_reason'] == 'Engagement completed' and d['closed_date'] == '2026-12-07' and d['closed_by'] == 'rm@t.local'
    assert count(Project) == projects_before and count(RPA) == assignments_before                           # nothing deleted
    assert count(WPA) == rows_before - 2                                                                     # only 7 Dec + 4 Jan released
    a = client.get(f'/api/assignments/{IDS["a_legacy"]}', headers=h('rm')).json()
    assert a['lifecycle_status'] == 'Released' and a['release_reason'] == 'Project closed'
    assert {x['week_start'] for x in a['allocations']} == {'2026-11-16', '2026-11-30'}                       # history + pre-closure kept
    hm = client.get('/api/heatmap?week_start=2026-11-16', headers=h('pm')).json()['resources']
    assert next(x for x in hm if x['resource'] == 'Alex')['planned_hours'] == 40                             # historical reporting intact
    av = client.get('/api/availability?start=2026-12-07&days=30', headers=h('pm')).json()['resources']
    assert next(x for x in av if x['resource'] == 'Alex')['planned_hours'] == 0                              # availability updated


def test_closed_project_blocks_new_work():
    r = client.post('/api/assignments', json={'project_id': IDS['lp'], 'resource_id': IDS['bea'], 'role_name': 'Late', 'billable_classification': 'Billable',
                                              'start_date': '2026-11-23', 'end_date': '2026-12-31'}, headers=h('rm'))
    assert r.status_code == 422
    p = client.get(f'/api/projects/{IDS["lp"]}', headers=h('rm')).json()
    assert client.put(f'/api/projects/{IDS["lp"]}', json={'version': p['version'], 'comments': 'x'}, headers=h('rm')).status_code == 422
    assert client.post(f'/api/projects/{IDS["lp"]}/close', json={'version': p['version'], 'effective_date': '2026-12-07', 'reason': 'x'}, headers=h('rm')).status_code == 422
    assert any(x['id'] == IDS['lp'] for x in client.get('/api/projects', headers=h('pm')).json())          # still listed


def test_project_close_without_assignments_and_permissions():
    p = client.get(f'/api/projects/{IDS["acme_p2"]}', headers=h('rm')).json()
    body = {'version': p['version'], 'effective_date': '2026-11-25', 'reason': 'Cancelled before start'}
    assert client.post(f'/api/projects/{IDS["acme_p2"]}/close', json=body, headers=h('pm')).status_code == 403
    assert client.post(f'/api/projects/{IDS["acme_p2"]}/close', json=body, headers=h('dm')).status_code == 403   # outside portfolio
    r = client.post(f'/api/projects/{IDS["acme_p2"]}/close', json=body, headers=h('admin'))
    assert r.status_code == 200 and r.json()['assignments_released'] == 0


def test_project_close_rolls_back_on_failure(monkeypatch):
    p = client.get(f'/api/projects/{IDS["acme_p1"]}', headers=h('rm')).json()
    rows_before = count(WPA)
    def boom(*a, **k):
        raise RuntimeError('simulated release failure')
    monkeypatch.setattr(md, 'release_core', boom)
    r = safe.post(f'/api/projects/{IDS["acme_p1"]}/close', json={'version': p['version'], 'effective_date': '2026-12-07', 'reason': 'x',
                                                                 'release_assignments': True}, headers=h('rm'))
    assert r.status_code == 500
    after = client.get(f'/api/projects/{IDS["acme_p1"]}', headers=h('rm')).json()
    assert after['status'] == 'On Hold' and after['version'] == p['version'] and count(WPA) == rows_before
    assert client.get(f'/api/assignments/{IDS["a_bea"]}', headers=h('rm')).json()['lifecycle_status'] == 'Active'


# ---------------- client closure ----------------
def test_client_close_blocked_by_open_projects_then_allowed():
    c = client.get(f'/api/clients/{IDS["acme"]}', headers=h('rm')).json()
    body = {'version': c['version'], 'effective_date': '2026-12-31', 'reason': 'Contract ended'}
    r = client.post(f'/api/clients/{IDS["acme"]}/close', json=body, headers=h('rm'))
    assert r.status_code == 409 and r.json()['detail']['code'] == 'open_projects'
    assert [x['name'] for x in r.json()['detail']['projects']] == ['Acme Customer Portal']                  # P2 already closed
    p = client.get(f'/api/projects/{IDS["acme_p1"]}', headers=h('rm')).json()
    client.post(f'/api/projects/{IDS["acme_p1"]}/close', json={'version': p['version'], 'effective_date': '2026-12-28', 'reason': 'Engagement completed',
                                                               'release_assignments': True}, headers=h('rm'))
    clients_before, projects_before, assignments_before = count(Client), count(Project), count(RPA)
    r = client.post(f'/api/clients/{IDS["acme"]}/close', json={**body, 'comments': 'Final invoice sent'}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['projects_kept'] == 2
    assert (count(Client), count(Project), count(RPA)) == (clients_before, projects_before, assignments_before)   # nothing deleted
    d = client.get(f'/api/clients/{IDS["acme"]}', headers=h('pm')).json()
    assert d['status'] == 'Closed' and d['close_reason'] == 'Contract ended' and d['closed_by'] == 'rm@t.local' and len(d['projects']) == 2
    assert new_project(name='After close', code='ACME-P3').status_code == 422                                # no new projects
    assert client.put(f'/api/clients/{IDS["acme"]}', json={'version': d['version'], 'comments': 'x'}, headers=h('rm')).status_code == 422
    hm = client.get('/api/heatmap?week_start=2026-11-30', headers=h('pm')).json()['resources']
    assert any(dd['project'] == 'Acme Customer Portal' for x in hm for dd in x['details'])                    # history still reported


def test_client_close_does_not_close_projects_or_release_assignments():
    r = new_client(name='Keep Co', code='KEEP').json()
    p = new_project(client_id=r['id'], name='Keep Done', code='KEEP-1').json()
    db = SessionLocal()
    try:
        db.get(Project, p['id']).status = 'Completed'; db.commit()                      # completed project with an active assignment
    finally:
        db.close()
    db = SessionLocal()
    try:
        a = RPA(resource_id=IDS['bea'], project_id=p['id'], role_name='Support', lifecycle_status='Active'); db.add(a); db.commit(); aid = a.id
    finally:
        db.close()
    c = client.get(f'/api/clients/{r["id"]}', headers=h('rm')).json()
    assert c['active_assignment_count'] == 1
    res = client.post(f'/api/clients/{r["id"]}/close', json={'version': c['version'], 'effective_date': '2026-12-31', 'reason': 'Contract ended'}, headers=h('rm'))
    assert res.status_code == 200 and res.json()['active_assignments_kept'] == 1
    assert client.get(f'/api/projects/{p["id"]}', headers=h('rm')).json()['status'] == 'Completed'        # not auto-closed
    assert client.get(f'/api/assignments/{aid}', headers=h('rm')).json()['lifecycle_status'] == 'Active'  # not auto-released
    r2 = client.post('/api/assignments', json={'project_id': p['id'], 'resource_id': IDS['alex'], 'role_name': 'New', 'billable_classification': 'Billable',
                                               'start_date': '2026-11-23', 'end_date': '2026-12-31'}, headers=h('rm'))
    assert r2.status_code == 422                                                                            # closed client: no new assignments


# ---------------- close vs delete ----------------
def test_no_delete_capability_and_close_never_deletes_records():
    for path in (f'/api/clients/{IDS["legacy"]}', f'/api/projects/{IDS["lp"]}'):
        assert client.delete(path, headers=h('admin')).status_code == 405                                  # no Delete endpoint exists
    assert not [r for r in app.routes if 'DELETE' in getattr(r, 'methods', set()) and ('/clients' in r.path or '/projects' in r.path)]
    assert client.get('/api/master-data/meta', headers=h('rm')).json()['delete_supported'] is False
    deleted = []
    def spy(session, ctx, instances):
        deleted.extend(type(o).__name__ for o in session.deleted)
    event.listen(Session, 'before_flush', spy)
    try:
        r = new_client(name='Spy Co', code='SPY').json()
        p = new_project(client_id=r['id'], name='Spy P', code='SPY-1').json()
        a = client.post('/api/assignments', json={'project_id': p['id'], 'resource_id': IDS['alex'], 'role_name': 'Dev', 'billable_classification': 'Billable',
                                                  'start_date': '2026-11-23', 'end_date': '2027-01-31', 'weekly_hours': 10}, headers=h('rm')).json()
        deleted.clear()
        pd = client.get(f'/api/projects/{p["id"]}', headers=h('rm')).json()
        client.post(f'/api/projects/{p["id"]}/close', json={'version': pd['version'], 'effective_date': '2026-12-07', 'reason': 'x', 'release_assignments': True}, headers=h('rm'))
        cd = client.get(f'/api/clients/{r["id"]}', headers=h('rm')).json()
        client.post(f'/api/clients/{r["id"]}/close', json={'version': cd['version'], 'effective_date': '2026-12-31', 'reason': 'x'}, headers=h('rm'))
    finally:
        event.remove(Session, 'before_flush', spy)
    assert not {'Client', 'Project', 'ResourceProjectAssignment', 'AuditLog'} & set(deleted)
    assert set(deleted) <= {'WeeklyPlannedAllocation'}    # only future weekly rows, via the assignment-release workflow


# ---------------- audit ----------------
def test_client_and_project_changes_in_audit_history():
    assert client.get('/api/audit?entity=client', headers=h('pm')).status_code == 403
    cl = client.get(f'/api/audit?entity=client&entity_id={IDS["acme"]}', headers=h('pmo')).json()['items']
    assert [x['action'] for x in cl] == ['close', 'update', 'create']
    close = cl[0]
    assert close['changed_by'] == 'rm@t.local' and close['effective_date'] == '2026-12-31' and close['reason'].startswith('Contract ended')
    assert close['before']['status'] == 'Active' and close['after']['status'] == 'Closed' and close['client'] == 'Acme Corporation'
    pr = client.get(f'/api/audit?entity=project&entity_id={IDS["lp"]}', headers=h('rm')).json()['items']
    assert pr[0]['action'] == 'close' and pr[0]['after']['assignments_released'] == 1 and pr[0]['project'] == 'Legacy Project'
    assert client.get('/api/audit?entity=all&q=acme', headers=h('rm')).json()['total'] >= 5


def test_imported_project_without_start_date_or_code_can_be_edited():
    db = SessionLocal()
    try:
        p = Project(client_id=IDS['legacy'], name='Undated Internal', status='Active')       # imported: no code, no dates
        db.add(p); db.commit(); pid = p.id
    finally:
        db.close()
    d = client.get(f'/api/projects/{pid}', headers=h('rm')).json()
    assert d['can_manage'] is True and d['start_date'] is None
    r = client.put(f'/api/projects/{pid}', json={'version': d['version'], 'description': 'Internal work', 'project_type': 'Internal'}, headers=h('rm'))
    assert r.status_code == 200, r.text
    d = client.get(f'/api/projects/{pid}', headers=h('rm')).json()
    assert d['description'] == 'Internal work' and d['project_type'] == 'Internal' and d['start_date'] is None
