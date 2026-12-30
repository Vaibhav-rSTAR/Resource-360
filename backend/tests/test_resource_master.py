"""Resource Master Management - requirement section 15 tests (profiles, skills, designations, lifecycle, delete, integration)."""
from datetime import date
from fastapi.testclient import TestClient
from sqlalchemy import select, func, event
from sqlalchemy.orm import Session
from app.main import app
from app.db import Base, engine, SessionLocal
from app.models import (Role, User, Client, Project, Resource, Skill, ResourceSkill, ResourceProjectAssignment as RPA,
                        WeeklyPlannedAllocation as WPA, WeeklyActualHours, UserPortfolioAccess, AuditLog)
from app.core.security import hash_password

client = TestClient(app)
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
        c = Client(name='Alpha'); db.add(c); db.flush()
        p = Project(client_id=c.id, name='Alpha App', status='Active', start_date=date(2026, 1, 1), end_date=date(2027, 12, 31))
        db.add(p); db.flush()
        legacy = Resource(employee_name='Lee Legacy', normalized_name='lee legacy', primary_role='Developer')   # imported: only a name
        db.add(legacy); db.flush()
        a = RPA(resource_id=legacy.id, project_id=p.id, role_name='Developer', lifecycle_status='Active')
        db.add(a); db.flush()
        db.add_all([WPA(assignment_id=a.id, week_start=date(2026, 11, 16), hours=40), WPA(assignment_id=a.id, week_start=date(2026, 11, 23), hours=40),
                    WPA(assignment_id=a.id, week_start=date(2026, 12, 7), hours=40)])
        dm = db.scalar(select(User).where(User.email == 'dm@t.local'))
        db.add(UserPortfolioAccess(user_id=dm.id, client_id=c.id))
        db.commit()
        IDS.update(client=c.id, project=p.id, legacy=legacy.id, a_legacy=a.id)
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


def new_emp(who='rm', **kw):
    body = {'employee_id': 'E100', 'first_name': 'Asha', 'last_name': 'Rao', 'email': 'asha.rao@rstar.test', 'location': 'Pune',
            'department': 'Engineering', 'employment_type': 'Employee', 'job_family': 'Development', 'date_of_joining': '2024-06-03',
            'total_experience_years': 6, 'relevant_experience_years': 4}
    body.update(kw)
    return client.post('/api/resources', json=body, headers=h(who))


def emp(rid, who='rm'):
    return client.get(f'/api/resources/{rid}', headers=h(who)).json()


def audit(rid, who='rm'):
    return client.get(f'/api/audit?entity=resource&entity_id={rid}&page_size=100', headers=h(who)).json()['items']


# ---------------- masters ----------------
def test_skill_and_designation_masters():
    assert client.post('/api/skills', json={'name': 'Python', 'category': 'Technical'}, headers=h('pm')).status_code == 403
    for n, cat in [('Python', 'Technical'), ('React', 'Technical'), ('Business Analysis', 'Functional'), ('Insurance', 'Domain'), ('AWS', 'Technical')]:
        r = client.post('/api/skills', json={'name': n, 'category': cat}, headers=h('rm'))
        assert r.status_code == 201
        IDS[n] = r.json()['id']
    assert client.post('/api/skills', json={'name': 'python'}, headers=h('rm')).status_code == 409          # duplicate skill
    assert client.post('/api/skills', json={'name': 'X', 'category': 'Bogus'}, headers=h('rm')).status_code == 422
    for n, fam in [('Software Engineer', 'Development'), ('Senior Software Engineer', 'Development'), ('Technical Lead', 'Development')]:
        r = client.post('/api/designations', json={'name': n, 'job_family': fam, 'level': 'L2'}, headers=h('rm'))
        assert r.status_code == 201
        IDS[n] = r.json()['id']
    assert client.post('/api/designations', json={'name': 'software engineer'}, headers=h('rm')).status_code == 409  # duplicate
    assert client.put(f'/api/designations/{IDS["Technical Lead"]}', json={'description': 'Leads a team'}, headers=h('rm')).status_code == 200


# ---------------- employee profile ----------------
def test_create_employee_and_validation():
    assert new_emp(employee_id=None).status_code == 422                     # mandatory
    assert new_emp(first_name='').status_code == 422
    assert new_emp(email='not-an-email').status_code == 422
    assert new_emp(relevant_experience_years=9).status_code == 422          # relevant > total
    assert new_emp(designation_id=99999).status_code == 422                 # invalid designation reference
    assert new_emp(employment_type='Pirate').status_code == 422
    assert new_emp('pm').status_code == 403 and new_emp('dm').status_code == 403
    r = new_emp(designation_id=IDS['Software Engineer'])
    assert r.status_code == 201, r.text
    IDS['asha'] = r.json()['id']
    assert new_emp(email='other@rstar.test').status_code == 409             # duplicate employee id
    assert new_emp(employee_id='E101').status_code == 409                   # duplicate email
    assert new_emp(employee_id='e100', email='x@rstar.test').status_code == 409  # case-insensitive
    d = emp(IDS['asha'])
    assert d['name'] == 'Asha Rao' and d['designation'] == 'Software Engineer' and d['employment_status'] == 'Active' and d['assignable']
    assert d['availability'] == 'Available' and d['current_allocation_pct'] == 0 and d['assignments'] == []
    db = SessionLocal()
    try:
        assert db.get(Resource, IDS['asha']).email == 'asha.rao@rstar.test'                       # persisted
    finally:
        db.close()
    assert count(RPA) == 1                                                                       # no assignment auto-created


def test_edit_employee_and_name_propagates():
    v = emp(IDS['legacy'])['version']
    r = client.put(f'/api/resources/{IDS["legacy"]}', json={'version': v, 'first_name': 'Lee', 'last_name': 'Legacy-Smith', 'employee_id': 'E007',
                                                           'email': 'lee@rstar.test', 'location': 'Mohali'}, headers=h('rm'))
    assert r.status_code == 200, r.text
    assert client.put(f'/api/resources/{IDS["legacy"]}', json={'version': v, 'location': 'x'}, headers=h('rm')).status_code == 409   # stale
    hm = client.get('/api/heatmap?week_start=2026-11-23', headers=h('pm')).json()['resources']
    assert any(x['resource'] == 'Lee Legacy-Smith' for x in hm)                                  # heat map uses Resource Master
    a = client.get(f'/api/assignments/{IDS["a_legacy"]}', headers=h('pm')).json()
    assert a['resource'] == 'Lee Legacy-Smith' and a['role'] == 'Developer'                      # assignment untouched otherwise
    d = emp(IDS['legacy'])
    assert d['current_allocation_pct'] == 100 and d['availability'] == 'Allocated'               # derived, not stored
    upd = next(x for x in audit(IDS['legacy']) if x['action'] == 'update')
    assert upd['before']['name'] == 'Lee Legacy' and upd['after']['name'] == 'Lee Legacy-Smith' and upd['changed_by'] == 'rm@t.local'


def test_dm_scope_and_pm_cannot_edit():
    v = emp(IDS['legacy'])['version']
    assert client.put(f'/api/resources/{IDS["legacy"]}', json={'version': v, 'contact_number': '123'}, headers=h('dm')).status_code == 200   # assigned in portfolio
    v2 = emp(IDS['asha'])['version']
    assert client.put(f'/api/resources/{IDS["asha"]}', json={'version': v2, 'contact_number': '1'}, headers=h('dm')).status_code == 403    # not in scope
    assert client.put(f'/api/resources/{IDS["asha"]}', json={'version': v2, 'contact_number': '1'}, headers=h('pm')).status_code == 403


# ---------------- skills ----------------
def test_employee_skills_lifecycle():
    r = client.post(f'/api/resources/{IDS["asha"]}/skills', json={'skills': [
        {'skill_id': IDS['Python'], 'proficiency': 'Advanced', 'years_experience': 5, 'is_primary': True},
        {'skill_id': IDS['React'], 'proficiency': 'Intermediate', 'years_experience': 2},
        {'skill_id': IDS['Insurance'], 'proficiency': 'Beginner', 'years_experience': 1}]}, headers=h('rm'))
    assert r.status_code == 201 and r.json()['added'] == 3
    assert client.post(f'/api/resources/{IDS["asha"]}/skills', json={'skills': [{'skill_id': IDS['Python']}]}, headers=h('rm')).status_code == 409
    assert client.post(f'/api/resources/{IDS["asha"]}/skills', json={'skills': [{'skill_id': IDS['AWS'], 'proficiency': 'Guru'}]}, headers=h('rm')).status_code == 422
    assert client.put(f'/api/resources/{IDS["asha"]}/skills/{IDS["React"]}', json={'proficiency': 'Advanced', 'years_experience': 3}, headers=h('rm')).status_code == 200
    assert client.put(f'/api/resources/{IDS["asha"]}/skills/{IDS["React"]}', json={'is_primary': True}, headers=h('rm')).status_code == 200
    skills = {s['name']: s for s in emp(IDS['asha'])['skills']}
    assert skills['React']['is_primary'] and not skills['Python']['is_primary'] and skills['React']['proficiency'] == 'Advanced'
    assert emp(IDS['asha'])['primary_skill'] == 'React'
    assert client.delete(f'/api/resources/{IDS["asha"]}/skills/{IDS["Insurance"]}', headers=h('rm')).status_code == 200
    master = {s['name']: s for s in client.get('/api/skills', headers=h('pm')).json()}
    assert 'Insurance' in master and master['Insurance']['employees'] == 0                  # master record kept
    acts = [x['action'] for x in audit(IDS['asha'])]
    assert {'skill_add', 'skill_update', 'skill_remove'} <= set(acts)


def test_skill_search():
    client.post(f'/api/resources/{IDS["legacy"]}/skills', json={'skills': [{'skill_id': IDS['Python'], 'proficiency': 'Intermediate', 'years_experience': 2}]}, headers=h('rm'))
    py = client.get(f'/api/resources?skill_ids={IDS["Python"]}', headers=h('pm')).json()
    assert {x['name'] for x in py} == {'Asha Rao', 'Lee Legacy-Smith'}
    both = client.get(f'/api/resources?skill_ids={IDS["Python"]},{IDS["React"]}&skill_match=all', headers=h('pm')).json()
    assert [x['name'] for x in both] == ['Asha Rao']
    adv = client.get(f'/api/resources?skill_ids={IDS["Python"]}&min_proficiency=Advanced', headers=h('pm')).json()
    assert [x['name'] for x in adv] == ['Asha Rao']
    yrs = client.get(f'/api/resources?skill_category=Technical&min_years=3', headers=h('pm')).json()
    assert [x['name'] for x in yrs] == ['Asha Rao']
    prim = client.get(f'/api/resources?skill_ids={IDS["React"]}&primary_only=true', headers=h('pm')).json()
    assert [x['name'] for x in prim] == ['Asha Rao']


def test_skill_deactivation_keeps_links():
    r = client.post(f'/api/skills/{IDS["AWS"]}/deactivate', headers=h('rm'))
    assert r.status_code == 200
    assert client.post(f'/api/resources/{IDS["asha"]}/skills', json={'skills': [{'skill_id': IDS['AWS']}]}, headers=h('rm')).status_code == 422
    assert client.delete(f'/api/skills/{IDS["AWS"]}', headers=h('admin')).status_code == 405      # no master delete


# ---------------- designation ----------------
def test_designation_change_is_effective_dated_and_independent_of_assignment_role():
    v = emp(IDS['legacy'])['version']
    r = client.put(f'/api/resources/{IDS["legacy"]}', json={'version': v, 'designation_id': IDS['Software Engineer'], 'designation_effective_date': '2025-01-01'}, headers=h('rm'))
    assert r.status_code == 200
    v = r.json()['version']
    r = client.put(f'/api/resources/{IDS["legacy"]}', json={'version': v, 'designation_id': IDS['Senior Software Engineer'], 'designation_effective_date': '2026-11-01',
                                                           'reason': 'Promotion'}, headers=h('rm'))
    assert r.status_code == 200
    d = emp(IDS['legacy'])
    assert d['designation'] == 'Senior Software Engineer'
    assert [(x['designation'], x['effective_from'], x['effective_to']) for x in d['designation_history']] == [
        ('Senior Software Engineer', '2026-11-01', None), ('Software Engineer', '2025-01-01', '2026-10-31')]
    assert client.get(f'/api/assignments/{IDS["a_legacy"]}', headers=h('pm')).json()['role'] == 'Developer'   # assignment role unchanged
    ch = [x for x in audit(IDS['legacy']) if x['action'] == 'designation_change']
    assert ch[0]['after']['designation'] == 'Senior Software Engineer' and ch[0]['reason'] == 'Promotion' and ch[0]['effective_date'] == '2026-11-01'
    assert client.put(f'/api/resources/{IDS["legacy"]}', json={'version': r.json()['version'], 'designation_id': 4242}, headers=h('rm')).status_code == 422
    dl = {x['name']: x for x in client.get('/api/designations', headers=h('pm')).json()}
    assert dl['Senior Software Engineer']['employees'] == 1
    assert client.post(f'/api/designations/{IDS["Software Engineer"]}/deactivate', headers=h('rm')).json()['employees_keeping_designation'] == 1


# ---------------- employment lifecycle ----------------
def test_deactivate_blocks_new_assignments_and_reactivate():
    v = emp(IDS['asha'])['version']
    r = client.post(f'/api/resources/{IDS["asha"]}/deactivate', json={'version': v, 'reason': 'Long leave'}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['status'] == 'Inactive'
    blocked = client.post('/api/assignments', json={'project_id': IDS['project'], 'resource_id': IDS['asha'], 'role_name': 'QA', 'billable_classification': 'Billable',
                                                    'start_date': '2026-11-23', 'end_date': '2026-12-31'}, headers=h('rm'))
    assert blocked.status_code == 422 and 'Inactive' in blocked.json()['detail']
    v = emp(IDS['asha'])['version']
    assert client.put(f'/api/resources/{IDS["asha"]}', json={'version': v, 'employment_status': 'Active'}, headers=h('rm')).status_code == 200   # reactivate
    assert emp(IDS['asha'])['assignable'] is True
    assert 'reactivate' in [x['action'] for x in audit(IDS['asha'])]


def test_set_inactive_via_edit():
    d = emp(IDS['asha'])
    r = client.put(f'/api/resources/{IDS["asha"]}', json={'version': d['version'], 'employment_status': 'Inactive'}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['status'] == 'saved'
    d = emp(IDS['asha'])
    assert d['employment_status'] == 'Inactive' and d['assignable'] is False
    assert 'deactivate' in [x['action'] for x in audit(IDS['asha'])]
    r = client.put(f'/api/resources/{IDS["asha"]}', json={'version': d['version'], 'employment_status': 'Active'}, headers=h('rm'))
    assert r.status_code == 200 and emp(IDS['asha'])['assignable'] is True


def test_separation_resolves_future_assignments_and_keeps_history():
    v = emp(IDS['legacy'])['version']
    r = client.put(f'/api/resources/{IDS["legacy"]}', json={'version': v, 'employment_status': 'On Notice', 'date_of_exit': '2026-11-30'}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['warnings']                                         # future work past planned exit flagged
    v = r.json()['version']
    body = {'version': v, 'date_of_exit': '2026-12-04', 'reason': 'Resignation'}
    r = client.post(f'/api/resources/{IDS["legacy"]}/separate', json=body, headers=h('rm'))
    assert r.status_code == 409 and r.json()['detail']['code'] == 'active_assignments' and r.json()['detail']['future_hours'] == 40
    assert emp(IDS['legacy'])['employment_status'] == 'On Notice'                                # nothing changed
    r = client.post(f'/api/resources/{IDS["legacy"]}/separate', json={**body, 'release_assignments': True}, headers=h('rm'))
    assert r.status_code == 200 and r.json()['assignments_released'] == 1 and r.json()['hours_released'] == 40
    d = emp(IDS['legacy'])
    assert d['employment_status'] == 'Separated' and d['date_of_exit'] == '2026-12-04' and not d['assignable']
    a = client.get(f'/api/assignments/{IDS["a_legacy"]}', headers=h('rm')).json()
    assert a['lifecycle_status'] == 'Released' and {x['week_start'] for x in a['allocations']} == {'2026-11-16', '2026-11-23'}   # history kept
    hm = client.get('/api/heatmap?week_start=2026-11-16', headers=h('pm')).json()['resources']
    assert next(x for x in hm if x['resource'] == 'Lee Legacy-Smith')['planned_hours'] == 40               # historical reporting intact
    assert client.put(f'/api/resources/{IDS["legacy"]}', json={'version': d['version'], 'location': 'x'}, headers=h('rm')).status_code == 422  # read-only
    assert client.post('/api/assignments', json={'project_id': IDS['project'], 'resource_id': IDS['legacy'], 'role_name': 'Back', 'billable_classification': 'Billable',
                                                 'start_date': '2026-11-23', 'end_date': '2026-12-31'}, headers=h('rm')).status_code == 422


# ---------------- delete ----------------
def test_delete_rules():
    dep = client.get(f'/api/resources/{IDS["legacy"]}/dependencies', headers=h('rm')).json()
    # Separated with exit 4 Dec -> release effective 5 Dec, still in the future: counts as active until then.
    assert dep['eligible'] is False and dep['active_assignments'] == 1 and dep['planned_allocation_records'] == 2
    v = emp(IDS['legacy'])['version']
    r = client.delete(f'/api/resources/{IDS["legacy"]}?version={v}&reason=cleanup', headers=h('admin'))
    assert r.status_code == 409 and r.json()['detail']['code'] == 'has_dependencies'               # history blocks delete
    # active assignment blocks delete
    asha = emp(IDS['asha'])
    a = client.post('/api/assignments', json={'project_id': IDS['project'], 'resource_id': IDS['asha'], 'role_name': 'QA', 'billable_classification': 'Billable',
                                              'start_date': '2026-11-23', 'end_date': '2026-12-31'}, headers=h('rm'))
    assert a.status_code == 201, a.text
    dep = client.get(f'/api/resources/{IDS["asha"]}/dependencies', headers=h('rm')).json()
    assert dep['active_assignments'] == 1 and not dep['eligible']
    # utilization history blocks delete
    t = new_emp(employee_id='E300', first_name='Tom', last_name='Hours', email='tom@rstar.test').json()
    db = SessionLocal()
    try:
        x = RPA(resource_id=t['id'], project_id=IDS['project'], role_name='Ops', lifecycle_status='Released'); db.add(x); db.flush()
        db.add(WeeklyActualHours(assignment_id=x.id, week_start=date(2026, 11, 9), hours=32)); db.commit()
    finally:
        db.close()
    dep = client.get(f'/api/resources/{t["id"]}/dependencies', headers=h('rm')).json()
    assert dep['actual_utilization_records'] == 1 and not dep['eligible']
    # eligible employee: only Super Admin may delete; RM / DM / PM cannot
    e = new_emp(employee_id='E200', first_name='Ed', last_name='Mistake', email='ed@rstar.test').json()
    client.post(f'/api/resources/{e["id"]}/skills', json={'skills': [{'skill_id': IDS['Python']}]}, headers=h('rm'))
    for who in ('rm', 'dm', 'pm'):
        assert client.delete(f'/api/resources/{e["id"]}?version=1&reason=typo', headers=h(who)).status_code == 403
    before = (count(RPA), count(WPA), count(WeeklyActualHours), count(Skill), count(AuditLog))
    deleted = []
    spy = lambda session, ctx, inst: deleted.extend(type(o).__name__ for o in session.deleted)
    event.listen(Session, 'before_flush', spy)
    try:
        r = client.delete(f'/api/resources/{e["id"]}?version=1&reason=Duplicate profile created by mistake', headers=h('admin'))
    finally:
        event.remove(Session, 'before_flush', spy)
    assert r.status_code == 200 and r.json()['status'] == 'deleted'
    assert set(deleted) <= {'Resource'}
    assert (count(RPA), count(WPA), count(WeeklyActualHours), count(Skill)) == before[:4]          # no cascade into history / masters
    assert count(AuditLog) == before[4] + 1
    gone = audit(e['id'], 'admin')
    assert gone[0]['action'] == 'delete' and gone[0]['before']['employee_id'] == 'E200' and gone[0]['reason'].startswith('Duplicate')
    assert client.get(f'/api/resources/{e["id"]}', headers=h('rm')).status_code == 404
    # separate operations: deactivate / separate never delete
    assert client.get(f'/api/resources/{IDS["legacy"]}', headers=h('rm')).status_code == 200      # separated profile still exists


# ---------------- integration ----------------
def test_new_employee_usable_in_assignment_management_and_directory():
    r = new_emp(employee_id='E400', first_name='Nia', last_name='New', email='nia@rstar.test', designation_id=IDS['Technical Lead']).json()
    listed = {x['id']: x for x in client.get('/api/resources', headers=h('pm')).json()}
    assert listed[r['id']]['assignable'] and listed[r['id']]['designation'] == 'Technical Lead'
    a = client.post('/api/assignments', json={'project_id': IDS['project'], 'resource_id': r['id'], 'role_name': 'Architect', 'billable_classification': 'Billable',
                                              'start_date': '2026-11-23', 'end_date': '2026-12-27', 'weekly_hours': 20}, headers=h('rm'))
    assert a.status_code == 201
    row = next(x for x in client.get('/api/resources?availability=Partially%20Available', headers=h('pm')).json() if x['id'] == r['id'])
    assert row['current_allocation_pct'] == 50 and row['designation'] == 'Technical Lead'
    assert next(x for x in client.get('/api/assignments?q=nia', headers=h('pm')).json()['items'])['role'] == 'Architect'   # role != designation
    meta = client.get('/api/resource-master/meta', headers=h('rm')).json()
    assert meta['can_create'] and not meta['can_delete'] and 'Pune' in meta['locations']
    assert client.get('/api/audit?entity=designation', headers=h('rm')).json()['total'] >= 4
