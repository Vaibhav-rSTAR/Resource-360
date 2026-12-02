from datetime import date
from fastapi.testclient import TestClient
from sqlalchemy import select
from app.main import app
from app.db import Base, engine, SessionLocal
from app.models import Role, User, Client, Project, Resource, ResourceProjectAssignment, UserPortfolioAccess, WeeklyPlannedAllocation
from app.core.security import hash_password

client=TestClient(app)

def setup_module():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    db=SessionLocal()
    try:
        dm=Role(name='Delivery Manager'); pm=Role(name='Project Manager')
        db.add_all([dm,pm]); db.flush()
        db.add_all([User(email='dm@test.local',password_hash=hash_password('correct-horse'),role_id=dm.id),User(email='pm@test.local',password_hash=hash_password('correct-horse'),role_id=pm.id)])
        c=Client(name='Test Client'); db.add(c); db.flush()
        p=Project(client_id=c.id,name='Test Project',status='Active',start_date=date(2026,11,1),end_date=date(2027,3,31)); db.add(p)
        r=Resource(employee_name='Alex Resource',normalized_name='alex resource',primary_role='Developer'); db.add(r); db.flush()
        assignment=ResourceProjectAssignment(resource_id=r.id,project_id=p.id,role_name='Developer',billable_classification='Billable'); db.add(assignment); db.flush()
        dm_user=db.scalar(select(User).where(User.email=='dm@test.local'))
        db.add(UserPortfolioAccess(user_id=dm_user.id,client_id=c.id))
        db.commit()
    finally: db.close()

def token(email):
    response=client.post('/api/auth/token',data={'username':email,'password':'correct-horse'})
    assert response.status_code==200
    return response.json()['access_token']

def test_login_and_role_based_allocation_write():
    dm_token=token('dm@test.local'); pm_token=token('pm@test.local')
    db=SessionLocal()
    try: assignment=db.scalar(select(ResourceProjectAssignment))
    finally: db.close()
    payload={'assignment_id':assignment.id,'week_start':'2026-11-23','hours':24}
    ok=client.put('/api/allocations',json=payload,headers={'Authorization':f'Bearer {dm_token}'})
    assert ok.status_code==200
    denied=client.put('/api/allocations',json={**payload,'hours':30},headers={'Authorization':f'Bearer {pm_token}'})
    assert denied.status_code==403

def test_heatmap_aggregates_weekly_plan():
    t=token('dm@test.local')
    r=client.get('/api/heatmap?week_start=2026-11-23',headers={'Authorization':f'Bearer {t}'})
    assert r.status_code==200
    row=r.json()['resources'][0]
    assert row['planned_hours']==24
    assert row['planned_pct']==60
    assert row['available_hours']==16
    d=row['details'][0]
    assert d['project_start']=='2026-11-01' and d['project_end']=='2027-03-31'

def test_availability_horizons():
    t=token('dm@test.local'); h={'Authorization':f'Bearer {t}'}
    for days,weeks in ((30,5),(60,9),(90,13)):
        r=client.get(f'/api/availability?start=2026-11-23&days={days}',headers=h)
        assert r.status_code==200
        body=r.json(); row=body['resources'][0]
        assert len(body['weeks'])==weeks
        assert row['capacity_hours']==40*weeks
        assert row['planned_hours']==24                     # only the 24h week from the allocation test
        assert row['available_hours']==16+40*(weeks-1)
        assert row['free_weeks']==weeks-1 and row['over_allocated_weeks']==0
        assert row['first_available_week']=='2026-11-23' and row['first_free_week']=='2026-11-30'
        assert row['weeks'][0]['planned_pct']==60
        assert row['details'][0]['project_start']=='2026-11-01' and row['details'][0]['project_end']=='2027-03-31'
    # A mid-week start snaps to that week's Monday
    r=client.get('/api/availability?start=2026-11-25&days=30',headers=h)
    assert r.json()['weeks'][0]=='2026-11-23'
    assert client.get('/api/availability?start=2026-11-23&days=3',headers=h).status_code==422
    # Overall: from the start week to the last week with any planned hours (only the 24h week of 23 Nov exists here)
    o=client.get('/api/availability?start=2026-11-23&overall=true',headers=h).json()
    assert o['overall'] is True and o['weeks']==['2026-11-23'] and o['end']=='2026-11-29'
    assert o['resources'][0]['planned_hours']==24 and o['resources'][0]['capacity_hours']==40

def test_past_project_end_warning():
    db=SessionLocal()
    try:
        c=db.scalar(select(Client))
        p=Project(client_id=c.id,name='Ended Project',status='Closed',end_date=date(2026,11,20)); db.add(p)
        r=Resource(employee_name='Blake Ended',normalized_name='blake ended',primary_role='QA'); db.add(r); db.flush()
        a=ResourceProjectAssignment(resource_id=r.id,project_id=p.id,role_name='QA',billable_classification='Billable'); db.add(a); db.flush()
        db.add_all([WeeklyPlannedAllocation(assignment_id=a.id,week_start=date(2026,11,16),hours=8),   # week contains the end date -> OK
                    WeeklyPlannedAllocation(assignment_id=a.id,week_start=date(2026,11,23),hours=10),  # starts after end -> flagged
                    WeeklyPlannedAllocation(assignment_id=a.id,week_start=date(2026,11,30),hours=6)])  # flagged
        db.commit()
    finally: db.close()
    h={'Authorization':f'Bearer {token("dm@test.local")}'}
    def blake(week):
        rows=client.get(f'/api/heatmap?week_start={week}',headers=h).json()['resources']
        return next(x for x in rows if x['resource']=='Blake Ended')['details'][0]
    assert blake('2026-11-16')['past_project_end'] is False
    assert blake('2026-11-23')['past_project_end'] is True
    alex=next(x for x in client.get('/api/heatmap?week_start=2026-11-23',headers=h).json()['resources'] if x['resource']=='Alex Resource')
    assert alex['details'][0]['past_project_end'] is False
    av=client.get('/api/availability?start=2026-11-16&days=30',headers=h).json()['resources']
    b=next(x for x in av if x['resource']=='Blake Ended')
    assert b['details'][0]['past_project_end_weeks']==2 and b['details'][0]['past_project_end_hours']==16
    assert b['past_project_end_hours']==16
