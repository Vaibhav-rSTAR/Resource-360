"""recalc_weekly_hours.py: weekly hours = capacity x Allocation % x working days in [start, end] / 5."""
import json, sys
from datetime import date
from sqlalchemy import select
from app.db import Base, engine, SessionLocal
from app.models import (Role, User, Client, Project, Resource, ResourceProjectAssignment as RPA, ContractualAllocationCommitment as CAC,
                        WeeklyPlannedAllocation as WPA, WeeklyActualHours, AuditLog)
from app.core.security import hash_password
import recalc_weekly_hours as recalc

IDS = {}


def setup_module():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        role = Role(name='Resource Manager'); db.add(role); db.flush()
        db.add(User(email='rm@t.local', password_hash=hash_password('x-12345678'), role_id=role.id))
        c = Client(name='Acme'); db.add(c); db.flush()
        p = Project(client_id=c.id, name='Portal', status='Active', start_date=date(2026, 1, 1), end_date=date(2027, 12, 31)); db.add(p); db.flush()
        ppl = [Resource(employee_name=n, normalized_name=n.lower()) for n in ('Ann', 'Ben', 'Cal')]; db.add_all(ppl); db.flush()
        a = RPA(resource_id=ppl[0].id, project_id=p.id, role_name='Dev', lifecycle_status='Active', start_date=date(2026, 11, 18), end_date=date(2026, 12, 9))
        b = RPA(resource_id=ppl[1].id, project_id=p.id, role_name='Dev', lifecycle_status='Active')                       # no dates -> skipped
        c2 = RPA(resource_id=ppl[2].id, project_id=p.id, role_name='Dev', lifecycle_status='Active', start_date=date(2026, 11, 16), end_date=date(2026, 11, 27))  # no % -> skipped
        db.add_all([a, b, c2]); db.flush()
        db.add_all([CAC(assignment_id=a.id, commitment_pct=50), CAC(assignment_id=b.id, commitment_pct=100)])
        db.add_all([WPA(assignment_id=a.id, week_start=date(2026, 11, 16), hours=40), WPA(assignment_id=a.id, week_start=date(2026, 12, 14), hours=16),  # outside end
                    WPA(assignment_id=b.id, week_start=date(2026, 11, 23), hours=33)])
        db.add(WeeklyActualHours(assignment_id=a.id, week_start=date(2026, 11, 16), hours=30))
        db.commit()
        IDS.update(a=a.id, b=b.id, c=c2.id)
    finally:
        db.close()


def run(tmp_path, *extra):
    rep = tmp_path / f'r{len(list(tmp_path.glob("r*.json")))}.json'
    argv = sys.argv; sys.argv = ['recalc_weekly_hours.py', '--report', str(rep), *extra]
    try:
        recalc.main()
    finally:
        sys.argv = argv
    return json.loads(rep.read_text(encoding='utf-8'))


def hours(aid):
    db = SessionLocal()
    try:
        return {w.week_start.isoformat(): w.hours for w in db.scalars(select(WPA).where(WPA.assignment_id == aid))}
    finally:
        db.close()


def test_preview_then_commit(tmp_path):
    r = run(tmp_path)
    assert r['summary']['mode'].startswith('PREVIEW') and hours(IDS['a'])['2026-11-16'] == 40          # nothing written
    assert r['summary']['assignments_skipped'] == 2
    r = run(tmp_path, '--commit', '--user', 'rm@t.local')
    # 50% of 40h = 20h per full week: Wed 18 Nov start (3 days) -> 12h; ends Wed 9 Dec (3 days) -> 12h; outside week cleared
    assert hours(IDS['a']) == {'2026-11-16': 12, '2026-11-23': 20, '2026-11-30': 20, '2026-12-07': 12}
    assert hours(IDS['b']) == {'2026-11-23': 33}                                                         # skipped: no dates
    db = SessionLocal()
    try:
        assert db.scalar(select(WeeklyActualHours.hours)) == 30                                          # actual untouched
        log = db.scalar(select(AuditLog).where(AuditLog.action == 'recalc_hours'))
        assert log.entity_id == str(IDS['a']) and json.loads(log.before_json)['weeks'][0]['hours'] == 40
    finally:
        db.close()
    assert run(tmp_path)['summary']['weeks_changed'] == 0                                                # idempotent
