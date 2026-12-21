"""View-only accounts (users.view_only): a Delivery Manager with read-only access to the complete portfolio sees the whole
organization and can change nothing; a normal Delivery Manager keeps portfolio-scoped editing."""
from datetime import date
from fastapi.testclient import TestClient
from app.main import app
from app.db import Base, engine, SessionLocal
from app.models import (Role, User, Client, Project, Resource, ResourceProjectAssignment as RPA, UserPortfolioAccess,
                        WeeklyPlannedAllocation as WPA, ContractualAllocationCommitment as CAC)
from app.core.security import hash_password

client = TestClient(app)
IDS = {}
PW = 'correct-horse'


def setup_module():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        roles = {n: Role(name=n) for n in ['Super Administrator', 'Resource Manager', 'Delivery Manager']}
        db.add_all(roles.values()); db.flush()
        users = {}
        for who, role, ro in [('admin', 'Super Administrator', False), ('dm', 'Delivery Manager', False),
                              ('viewer', 'Delivery Manager', True)]:
            users[who] = User(email=f'{who}@t.local', password_hash=hash_password(PW), role_id=roles[role].id, view_only=ro)
        db.add_all(users.values())
        ca, cb = Client(name='Alpha'), Client(name='Beta'); db.add_all([ca, cb]); db.flush()
        p1 = Project(client_id=ca.id, name='P1', status='Active', start_date=date(2026, 11, 1), end_date=date(2027, 3, 31))
        p2 = Project(client_id=cb.id, name='P2', status='Active', start_date=date(2026, 11, 1), end_date=date(2027, 3, 31))
        db.add_all([p1, p2]); db.flush()
        alex = Resource(employee_name='Alex', normalized_name='alex', weekly_capacity_hours=40)
        bea = Resource(employee_name='Bea', normalized_name='bea', weekly_capacity_hours=40)
        db.add_all([alex, bea]); db.flush()
        a1 = RPA(resource_id=alex.id, project_id=p1.id, role_name='Dev', billable_classification='Billable',
                 assignment_status='Active', start_date=date(2026, 11, 1), end_date=date(2027, 3, 31))
        a2 = RPA(resource_id=bea.id, project_id=p2.id, role_name='QA', billable_classification='Billable',
                 assignment_status='Active', start_date=date(2026, 11, 1), end_date=date(2027, 3, 31))
        db.add_all([a1, a2]); db.flush()
        db.add_all([CAC(assignment_id=a1.id, commitment_pct=100), CAC(assignment_id=a2.id, commitment_pct=100),
                    WPA(assignment_id=a1.id, week_start=date(2026, 11, 30), hours=40),
                    WPA(assignment_id=a2.id, week_start=date(2026, 11, 30), hours=40)])
        db.add(UserPortfolioAccess(user_id=users['dm'].id, client_id=ca.id))          # normal DM: Alpha only
        db.commit()
        IDS.update(p1=p1.id, p2=p2.id, ca=ca.id, a1=a1.id, a2=a2.id, alex=alex.id)
    finally:
        db.close()


def h(who):
    r = client.post('/api/auth/token', data={'username': f'{who}@t.local', 'password': PW})
    assert r.status_code == 200
    return {'Authorization': f'Bearer {r.json()["access_token"]}'}


def test_view_only_flag_is_reported():
    me = client.get('/api/auth/me', headers=h('viewer')).json()
    assert me['role'] == 'Delivery Manager' and me['view_only'] is True
    assert client.get('/api/auth/me', headers=h('dm')).json()['view_only'] is False


def test_view_only_planner_shows_everything_and_no_edit_rights():
    r = client.get('/api/planner', params={'start': '2026-11-30', 'weeks': 4}, headers=h('viewer')).json()
    assert r['view_only'] is True and r['can_edit_role'] is False and r['can_override_past'] is False
    projects = [p for c in r['clients'] for p in c['projects']]
    assert {p['name'] for p in projects} == {'P1', 'P2'}
    assert not any(p['can_edit'] for p in projects)


def test_view_only_cannot_change_anything():
    v = h('viewer')
    attempts = [
        client.put('/api/allocations', json={'assignment_id': IDS['a1'], 'week_start': '2026-12-07', 'hours': 8}, headers=v),
        client.post('/api/clients', json={'name': 'Gamma'}, headers=v),
        client.put(f'/api/resources/{IDS["alex"]}', json={'version': 1, 'location': 'Pune'}, headers=v),
    ]
    for r in attempts:
        assert r.status_code == 403, r.text
        assert 'view-only' in r.text


def test_normal_delivery_manager_still_edits_own_portfolio_only():
    d = h('dm')
    assert client.put('/api/allocations', json={'assignment_id': IDS['a1'], 'week_start': '2026-12-07', 'hours': 8}, headers=d).status_code == 200
    assert client.put('/api/allocations', json={'assignment_id': IDS['a2'], 'week_start': '2026-12-07', 'hours': 8}, headers=d).status_code == 403


def test_view_only_sees_whole_organization_in_reports_and_master_data():
    v = h('viewer')
    meta = client.get('/api/reports/meta', headers=v).json()
    assert {p['name'] for p in meta['projects']} == {'P1', 'P2'}
    scoped = client.get('/api/reports/meta', headers=h('dm')).json()
    assert {p['name'] for p in scoped['projects']} == {'P1'}
    md = client.get('/api/master-data/meta', headers=v).json()
    assert md['can_create_client'] is False and md['can_create_project'] is False
    clients = client.get('/api/clients', headers=v).json()
    assert clients and not any(c['can_manage'] for c in clients)
    rm = client.get('/api/resource-master/meta', headers=v).json()
    assert rm['can_create'] is False and rm['can_manage_masters'] is False and rm['can_delete'] is False
