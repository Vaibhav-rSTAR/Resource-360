"""Weekly hours are calculated from assignment start date, end date and commitment %, pro-rated by working days
(Mon-Fri) for weeks the assignment only partly covers. Test "today" is Wed 25 Nov 2026 (current week = 23 Nov)."""
from datetime import date
from fastapi.testclient import TestClient
from sqlalchemy import select
from app.main import app
from app.db import Base, engine, SessionLocal
from app.models import Role, User, Client, Project, Resource, ResourceProjectAssignment as RPA, WeeklyPlannedAllocation as WPA, ContractualAllocationCommitment as CAC
from app.core.security import hash_password
from app.services import allocation_rules as rules

client = TestClient(app)
IDS = {}


# ---------- the rule ----------
def test_user_example_week_of_16_nov_starting_18_nov_is_24h():
    assert rules.working_days_in_week(date(2026, 11, 16), start=date(2026, 11, 18)) == 3          # Wed, Thu, Fri
    assert rules.prorated_hours(40, date(2026, 11, 16), start=date(2026, 11, 18)) == 24


def test_rule_edge_cases():
    wk = date(2026, 11, 30)                                                                       # Mon
    assert rules.prorated_hours(40, wk) == 40                                                     # full week
    assert rules.prorated_hours(40, wk, end=date(2026, 12, 2)) == 24                              # ends Wed
    assert rules.prorated_hours(40, wk, start=date(2026, 12, 1), end=date(2026, 12, 3)) == 24     # Tue-Thu
    assert rules.prorated_hours(40, wk, start=date(2026, 12, 5)) == 0                             # starts Saturday
    assert rules.prorated_hours(40, wk, end=date(2026, 12, 6)) == 40                              # ends Sunday = full
    assert rules.full_week_hours(40, 50) == 20 and rules.prorated_hours(20, wk, start=date(2026, 12, 2)) == 12
    assert rules.prorated_hours(rules.full_week_hours(40, 30), wk, start=date(2026, 12, 2)) == 7   # 7.2 -> 0.5 step


# ---------- through the API ----------
def setup_module():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        role = Role(name='Resource Manager'); db.add(role); db.flush()
        db.add(User(email='rm@t.local', password_hash=hash_password('pw-12345'), role_id=role.id))
        c = Client(name='Acme'); db.add(c); db.flush()
        p = Project(client_id=c.id, name='Portal', status='Active', start_date=date(2026, 1, 1), end_date=date(2027, 6, 30))
        late = Project(client_id=c.id, name='Starts midweek', status='Active', start_date=date(2026, 12, 2), end_date=date(2027, 6, 30))
        db.add_all([p, late]); db.flush()
        people = [Resource(employee_name=n, normalized_name=n.lower()) for n in ('Ann', 'Ben', 'Cal', 'Dee', 'Eli')]
        db.add_all(people); db.flush()
        legacy = RPA(resource_id=people[4].id, project_id=late.id, role_name='Dev', lifecycle_status='Active')   # imported: no dates
        db.add(legacy); db.flush()
        db.commit()
        IDS.update(p=p.id, late=late.id, legacy=legacy.id, **{x.employee_name: x.id for x in people})
    finally:
        db.close()


H = {}


def h():
    if not H:
        H['h'] = {'Authorization': 'Bearer ' + client.post('/api/auth/token', data={'username': 'rm@t.local', 'password': 'pw-12345'}).json()['access_token']}
    return H['h']


def hours(aid):
    db = SessionLocal()
    try:
        return {w.week_start.isoformat(): w.hours for w in db.scalars(select(WPA).where(WPA.assignment_id == aid).order_by(WPA.week_start)).all()}
    finally:
        db.close()


def create(resource, **kw):
    body = {'project_id': IDS['p'], 'resource_id': IDS[resource], 'role_name': 'Dev', 'billable_classification': 'Billable',
            'start_date': '2026-12-02', 'end_date': '2026-12-17'}                                  # Wed 2 Dec -> Thu 17 Dec
    body.update(kw)
    r = client.post('/api/assignments', json=body, headers=h())
    assert r.status_code == 201, r.text
    return r.json()


def test_create_derives_hours_from_commitment_and_prorates():
    r = create('Ann', commitment_pct=100)                                                         # no weekly hours entered
    assert r['full_week_hours'] == 40 and r['prorated_weeks'] == 2
    assert hours(r['id']) == {'2026-11-30': 24, '2026-12-07': 40, '2026-12-14': 32}               # 3 days, 5 days, 4 days
    assert not [w for w in r['warnings'] if 'contractual' in w]                                  # pro-rated weeks match commitment
    r = create('Ben', commitment_pct=50)
    assert hours(r['id']) == {'2026-11-30': 12, '2026-12-07': 20, '2026-12-14': 16}


def test_entered_weekly_hours_are_full_week_and_prorated():
    r = create('Cal', weekly_hours=20, commitment_pct=None)
    assert hours(r['id']) == {'2026-11-30': 12, '2026-12-07': 20, '2026-12-14': 16}


def test_bulk_set_prorates_partial_weeks_unless_disabled():
    aid = create('Dee', commitment_pct=None)['id']                                                # no hours yet
    r = client.post('/api/allocations/bulk', json={'assignment_id': aid, 'from_week': '2026-11-30', 'to_week': '2026-12-14', 'hours': 40}, headers=h())
    assert r.status_code == 200 and r.json()['prorated_weeks'] == 2
    assert hours(aid) == {'2026-11-30': 24, '2026-12-07': 40, '2026-12-14': 32}
    r = client.post('/api/allocations/bulk', json={'assignment_id': aid, 'from_week': '2026-11-30', 'to_week': '2026-12-14', 'hours': 40, 'prorate': False}, headers=h())
    assert hours(aid) == {'2026-11-30': 40, '2026-12-07': 40, '2026-12-14': 40}


def test_edit_weekly_hours_prorates_last_week():
    a = create('Ann', role_name='Reviewer', commitment_pct=None, confirm_overlap=True, start_date='2026-11-23', end_date='2026-12-09')   # ends Wed
    v = client.get(f'/api/assignments/{a["id"]}', headers=h()).json()['version']
    r = client.put(f'/api/assignments/{a["id"]}', json={'version': v, 'weekly_hours': 10, 'weekly_effective_from': '2026-11-23'}, headers=h())
    assert r.status_code == 200, r.text
    assert hours(a['id']) == {'2026-11-23': 10, '2026-11-30': 10, '2026-12-07': 6}                # 3 of 5 days


def test_bulk_range_past_the_dates_is_still_rejected_not_zeroed():
    aid = create('Ben', role_name='Ops', commitment_pct=None, confirm_overlap=True)['id']          # Wed 2 Dec -> Thu 17 Dec
    r = client.post('/api/allocations/bulk', json={'assignment_id': aid, 'from_week': '2026-12-14', 'to_week': '2026-12-28', 'hours': 40}, headers=h())
    assert r.status_code == 422 and len(r.json()['detail']['errors']) == 2                        # 21 & 28 Dec are after the end
    assert hours(aid) == {}                                                                       # nothing saved


def test_project_dates_limit_imported_assignments_without_dates():
    r = client.post('/api/allocations/bulk', json={'assignment_id': IDS['legacy'], 'from_week': '2026-11-30', 'to_week': '2026-12-07', 'hours': 40}, headers=h())
    assert r.status_code == 200
    assert hours(IDS['legacy']) == {'2026-11-30': 24, '2026-12-07': 40}                          # project starts Wed 2 Dec


# ---------- changing assignment dates re-pro-rates the new first / last week (reported bug) ----------
def test_changing_start_date_reprorates_first_week():
    a = create('Cal', role_name='Moved', commitment_pct=100, confirm_overlap=True, start_date='2026-11-30', end_date='2026-12-18')   # full weeks
    assert hours(a['id']) == {'2026-11-30': 40, '2026-12-07': 40, '2026-12-14': 40}
    v = client.get(f'/api/assignments/{a["id"]}', headers=h()).json()['version']
    r = client.put(f'/api/assignments/{a["id"]}', json={'version': v, 'start_date': '2026-12-02', 'end_date': '2026-12-16', 'confirm_overlap': True}, headers=h())  # Wed -> Wed
    assert r.status_code == 200, r.text
    assert hours(a['id']) == {'2026-11-30': 24, '2026-12-07': 40, '2026-12-14': 24}
    v = r.json()['version']                                                                        # moving back restores the full-week rate
    client.put(f'/api/assignments/{a["id"]}', json={'version': v, 'start_date': '2026-11-30', 'end_date': '2026-12-18', 'confirm_overlap': True}, headers=h())
    assert hours(a['id']) == {'2026-11-30': 40, '2026-12-07': 40, '2026-12-14': 40}


def test_extending_end_date_fills_the_new_weeks():
    a = create('Ben', role_name='Extend', commitment_pct=50, confirm_overlap=True, start_date='2026-11-30', end_date='2026-12-09')   # ends Wed
    assert hours(a['id']) == {'2026-11-30': 20, '2026-12-07': 12}
    v = client.get(f'/api/assignments/{a["id"]}', headers=h()).json()['version']
    r = client.put(f'/api/assignments/{a["id"]}', json={'version': v, 'end_date': '2026-12-24', 'confirm_overlap': True}, headers=h())  # Thu 24 Dec
    assert r.status_code == 200, r.text
    assert hours(a['id']) == {'2026-11-30': 20, '2026-12-07': 20, '2026-12-14': 20, '2026-12-21': 16}
    v = r.json()['version']                                                                        # shortening again clears / re-pro-rates
    client.put(f'/api/assignments/{a["id"]}', json={'version': v, 'end_date': '2026-12-15', 'confirm_overlap': True}, headers=h())
    assert hours(a['id']) == {'2026-11-30': 20, '2026-12-07': 20, '2026-12-14': 8}


def test_extending_end_date_uses_planned_full_week_hours():
    a = create('Dee', role_name='ExtendManual', commitment_pct=None, weekly_hours=30, confirm_overlap=True, start_date='2026-11-30', end_date='2026-12-11')
    assert hours(a['id']) == {'2026-11-30': 30, '2026-12-07': 30}
    _edit(a['id'], end_date='2026-12-25', confirm_overlap=True)
    assert hours(a['id']) == {'2026-11-30': 30, '2026-12-07': 30, '2026-12-14': 30, '2026-12-21': 30}


def test_past_first_week_needs_override_when_dates_change():
    db = SessionLocal()
    try:   # an assignment that already has history: 40h in the past week of 16 Nov
        x = RPA(resource_id=IDS['Dee'], project_id=IDS['p'], role_name='Hist', lifecycle_status='Active', start_date=date(2026, 11, 16), end_date=date(2026, 12, 31))
        db.add(x); db.flush()
        db.add_all([WPA(assignment_id=x.id, week_start=date(2026, 11, 16), hours=40), WPA(assignment_id=x.id, week_start=date(2026, 11, 23), hours=40)])
        db.commit(); aid = x.id
    finally:
        db.close()
    r = client.put(f'/api/assignments/{aid}', json={'version': 1, 'start_date': '2026-11-18', 'confirm_overlap': True}, headers=h())       # start Wed 18 Nov
    assert r.status_code == 200 and any('past week' in w and '24h' in w for w in r.json()['warnings'])
    assert hours(aid)['2026-11-16'] == 40                                                           # history kept without override
    r = client.put(f'/api/assignments/{aid}', json={'version': 2, 'start_date': '2026-11-17', 'override_past': True, 'confirm_overlap': True}, headers=h())
    assert r.status_code == 200
    assert hours(aid)['2026-11-16'] == 32                                                           # Tue-Fri = 4 days (from the 40h full week)


# ---------- changing the contractual % recalculates weekly hours (reported bug) ----------
def _edit(aid, **body):
    v = client.get(f'/api/assignments/{aid}', headers=h()).json()['version']
    r = client.put(f'/api/assignments/{aid}', json={'version': v, **body}, headers=h())
    assert r.status_code == 200, r.text
    return r.json()


def test_commitment_change_recalculates_weekly_hours():
    a = create('Eli', role_name='Commit', commitment_pct=100, start_date='2026-11-23', end_date='2026-12-16')   # ends Wed 16 Dec
    assert hours(a['id']) == {'2026-11-23': 40, '2026-11-30': 40, '2026-12-07': 40, '2026-12-14': 24}
    _edit(a['id'], commitment_pct=50, commitment_effective_from='2026-11-30')                    # from Monday
    assert hours(a['id']) == {'2026-11-23': 40, '2026-11-30': 20, '2026-12-07': 20, '2026-12-14': 12}
    _edit(a['id'], commitment_pct=100, commitment_effective_from='2026-12-09')                   # from Wednesday
    assert hours(a['id']) == {'2026-11-23': 40, '2026-11-30': 20, '2026-12-07': 32, '2026-12-14': 24}   # 2 days x 4h + 3 days x 8h
    d = client.get(f'/api/assignments/{a["id"]}', headers=h()).json()
    assert [(c['pct'], c['from']) for c in d['commitments']] == [(100, '2026-11-23'), (50, '2026-11-30'), (100, '2026-12-09')]


def test_commitment_recalculation_can_be_skipped_or_reapplied():
    a = create('Eli', role_name='Opt', commitment_pct=100, start_date='2026-11-30', end_date='2026-12-11', confirm_overlap=True)
    _edit(a['id'], commitment_pct=50, commitment_effective_from='2026-11-30', recalculate_hours=False, confirm_overlap=True)
    assert hours(a['id']) == {'2026-11-30': 40, '2026-12-07': 40}                                # opted out: unchanged
    client.put('/api/allocations', json={'assignment_id': a['id'], 'week_start': '2026-12-07', 'hours': 33}, headers=h())   # manual edit
    _edit(a['id'], commitment_pct=50, commitment_effective_from='2026-11-30')                    # same %, re-apply
    assert hours(a['id']) == {'2026-11-30': 20, '2026-12-07': 20}


def test_commitment_change_cannot_rewrite_past_weeks_without_override():
    a = create('Eli', role_name='Past', commitment_pct=100, start_date='2026-11-23', end_date='2026-12-04', confirm_overlap=True)
    v = client.get(f'/api/assignments/{a["id"]}', headers=h()).json()['version']
    r = client.put(f'/api/assignments/{a["id"]}', json={'version': v, 'commitment_pct': 50, 'commitment_effective_from': '2026-11-16'}, headers=h())
    assert r.status_code == 422                                                                  # effective date in a past week
    assert hours(a['id']) == {'2026-11-23': 40, '2026-11-30': 40}
