"""Planning horizon (5 Jan 2026 - 31 Dec 2027, weekly) across the planner, writes, heat map and availability."""
from datetime import date, timedelta
from fastapi.testclient import TestClient
from sqlalchemy import select
from app.main import app
from app.db import Base, engine, SessionLocal
from app.models import (Role, User, Client, Project, Resource, ResourceProjectAssignment as RPA,
                        WeeklyPlannedAllocation as WPA, ContractualAllocationCommitment as CAC)
from app.core.security import hash_password
from app.services import planning_horizon as H

client = TestClient(app)
IDS = {}
PW = 'correct-horse'
FIRST, LAST, END = date(2026, 1, 5), date(2027, 12, 27), date(2027, 12, 31)


def setup_module():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        rm = Role(name='Resource Manager'); db.add(rm); db.flush()
        db.add(User(email='rm@t.local', password_hash=hash_password(PW), role_id=rm.id))
        c = Client(name='Alpha'); db.add(c); db.flush()
        long_p = Project(client_id=c.id, name='Long', status='Active', start_date=date(2026, 1, 1), end_date=date(2028, 6, 30))
        short_p = Project(client_id=c.id, name='Short', status='Active', start_date=date(2026, 1, 1), end_date=date(2027, 1, 31))
        db.add_all([long_p, short_p]); db.flush()
        alex = Resource(employee_name='Alex', normalized_name='alex', weekly_capacity_hours=40)
        bea = Resource(employee_name='Bea', normalized_name='bea', weekly_capacity_hours=40)
        db.add_all([alex, bea]); db.flush()
        a1 = RPA(resource_id=alex.id, project_id=long_p.id, role_name='Dev', billable_classification='Billable', assignment_status='Active')
        a2 = RPA(resource_id=alex.id, project_id=short_p.id, role_name='Dev', billable_classification='Billable', assignment_status='Active')
        db.add_all([a1, a2]); db.flush()
        db.add(CAC(assignment_id=a1.id, commitment_pct=100))
        # Existing plan data, including the first horizon week and a historical week, must never change.
        db.add_all([WPA(assignment_id=a1.id, week_start=FIRST, hours=40), WPA(assignment_id=a1.id, week_start=date(2026, 11, 16), hours=32),
                    WPA(assignment_id=a2.id, week_start=date(2026, 12, 7), hours=8)])
        db.commit()
        IDS.update(c=c.id, long=long_p.id, short=short_p.id, alex=alex.id, bea=bea.id, a1=a1.id, a2=a2.id)
    finally:
        db.close()


def h():
    r = client.post('/api/auth/token', data={'username': 'rm@t.local', 'password': PW})
    return {'Authorization': f'Bearer {r.json()["access_token"]}'}


def put(aid, week, hrs):
    return client.put('/api/allocations', json={'assignment_id': aid, 'week_start': week, 'hours': hrs}, headers=h())


def rows():
    db = SessionLocal()
    try:
        return sorted((r.assignment_id, r.week_start, r.hours) for r in db.scalars(select(WPA)).all())
    finally:
        db.close()


# 1-5: timeline shape
def test_horizon_periods_are_exact_weekly_buckets_ending_31_dec_2027():
    weeks = H.weeks()
    assert weeks[0] == FIRST                                  # existing start unchanged
    assert weeks[-1] == LAST and LAST <= END <= LAST + timedelta(days=6)  # last period covers 31 Dec 2027
    assert len(weeks) == len(set(weeks)) == 104               # no duplicates
    assert all((b - a).days == 7 for a, b in zip(weeks, weeks[1:]))
    assert all(w.weekday() == 0 for w in weeks)               # existing Monday anchor kept
    assert date(2026, 11, 30) in weeks and date(2026, 12, 7) in weeks  # pre-existing weeks unchanged


def test_horizon_api_is_single_source_of_truth():
    d = client.get('/api/planning-horizon', headers=h()).json()
    assert d == {'start_date': '2026-01-05', 'end_date': '2027-12-31', 'first_week': '2026-01-05', 'last_week': '2027-12-27',
                 'last_week_end': '2028-01-02', 'interval_days': 7, 'week_count': 104}


# Planner grid / list views
def test_planner_shows_dec_2026_through_dec_2027_and_stops_at_horizon():
    d = client.get('/api/planner?start=2026-11-30&weeks=26', headers=h()).json()
    assert d['weeks'][0] == '2026-11-30' and '2026-12-07' in d['weeks'] and d['weeks'][-1] == '2027-05-24'
    end = client.get('/api/planner?start=2027-12-27&weeks=12', headers=h()).json()
    assert len(end['weeks']) == 12 and end['weeks'][-1] == '2027-12-27'       # window shifted back, never past the horizon
    assert all((date.fromisoformat(b) - date.fromisoformat(a)).days == 7 for a, b in zip(end['weeks'], end['weeks'][1:]))
    lst = client.get('/api/assignments?start=2028-03-06&weeks=4', headers=h()).json()
    assert lst['weeks'] == ['2027-12-06', '2027-12-13', '2027-12-20', '2027-12-27']
    early = client.get('/api/planner?start=2025-06-02&weeks=4', headers=h()).json()
    assert early['weeks'][0] == '2026-01-05'


# 6-11: writes in new weeks, persistence, capacity
def test_new_2027_weeks_can_be_added_edited_and_persist_without_touching_existing_rows():
    before = rows()
    r = put(IDS['a1'], '2027-11-01', 24)
    assert r.status_code == 200, r.text
    assert put(IDS['a1'], '2027-12-27', 16).status_code == 200            # final period (covers 31 Dec 2027)
    assert put(IDS['a1'], '2027-11-01', 30).status_code == 200            # edit
    after = rows()
    assert (IDS['a1'], date(2027, 11, 1), 30) in after and (IDS['a1'], date(2027, 12, 27), 16) in after
    assert set(before) <= set(after)                                       # existing allocation hours preserved
    # persisted & visible to a fresh read (new session/login)
    d = client.get(f'/api/assignments/{IDS["a1"]}/allocations?from_week=2027-11-01&to_week=2027-12-27', headers=h()).json()
    got = {w['week_start']: w['hours'] for w in d['weeks']}
    assert got['2027-11-01'] == 30 and got['2027-12-27'] == 16 and len(got) == 9


def test_capacity_over_allocation_warning_in_new_week():
    r = put(IDS['a1'], '2027-10-04', 48).json()
    assert any('over 40h capacity by 8h' in w for w in r['warnings'])
    under = put(IDS['a1'], '2027-10-11', 20).json()
    assert not any('capacity' in w for w in under['warnings'])            # under-allocated: no over-capacity warning
    assert any('100% contractual commitment (40h)' in w for w in under['warnings'])


def test_weeks_beyond_horizon_are_rejected_but_clearing_is_allowed():
    r = put(IDS['a1'], '2028-01-03', 8)
    assert r.status_code == 422 and 'beyond the planning horizon' in r.text
    assert put(IDS['a1'], '2028-01-03', 0).status_code == 200


# 12-13: project / assignment dates
def test_project_ending_before_horizon_gets_no_new_2027_hours():
    r = put(IDS['a2'], '2027-06-07', 8)
    assert r.status_code == 422 and 'after the project end' in r.text


def test_assignment_into_2028_fills_only_horizon_weeks_and_keeps_its_dates():
    r = client.post('/api/assignments', json={'client_id': IDS['c'], 'project_id': IDS['long'], 'resource_id': IDS['bea'],
                                              'role_name': 'QA', 'billable_classification': 'Billable', 'commitment_pct': 50,
                                              'start_date': '2027-11-29', 'end_date': '2028-03-31', 'weekly_hours': 20}, headers=h())
    assert r.status_code == 201, r.text
    aid = r.json()['id']
    weeks = [w for a, w, _ in rows() if a == aid]
    assert weeks == [date(2027, 11, 29) + timedelta(days=7 * i) for i in range(5)]   # through 27 Dec 2027 only
    d = client.get(f'/api/assignments/{aid}', headers=h()).json()
    assert d['end_date'] == '2028-03-31'                                   # assignment end not changed


# 14: dependent modules
def test_heat_map_and_availability_cover_extended_horizon():
    hm = client.get('/api/heatmap?week_start=2027-12-27', headers=h())
    assert hm.status_code == 200
    assert client.get('/api/heatmap?week_start=2028-01-03', headers=h()).status_code == 422
    av = client.get('/api/availability?start=2027-12-01&days=90', headers=h()).json()
    assert av['weeks'][0] == '2027-11-29' and av['weeks'][-1] == '2027-12-27' and av['end'] == '2028-01-02'
    alex = next(r for r in av['resources'] if r['resource'] == 'Alex')
    assert alex['capacity_hours'] == 40 * 5
    overall = client.get('/api/availability?start=2026-11-30&overall=true', headers=h()).json()
    assert overall['weeks'][-1] == '2027-12-27'
