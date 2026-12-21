import os
from sqlalchemy import select
from app.db import Base, engine, SessionLocal
from app.models import Role, User
from app.core.security import hash_password

Base.metadata.create_all(engine)
db=SessionLocal()
try:
    role_names=["Super Administrator","Director of Delivery","Delivery Manager","Resource Manager","Program Manager","Project Manager","PMO","Executive Leadership"]
    roles={}
    for name in role_names:
        role=db.scalar(select(Role).where(Role.name==name))
        if not role: role=Role(name=name); db.add(role); db.flush()
        roles[name]=role
    email=os.getenv('R360_ADMIN_EMAIL','admin@resource360.local')
    password=os.getenv('R360_ADMIN_PASSWORD')
    if not password: raise SystemExit('Set R360_ADMIN_PASSWORD before running seed.py')
    user=db.scalar(select(User).where(User.email==email))
    if not user: db.add(User(email=email,password_hash=hash_password(password),role_id=roles['Super Administrator'].id))
    db.commit(); print(f'Admin provisioned: {email}')
    # Optional view-only Delivery Manager (sees the complete portfolio, changes nothing). Its password always follows
    # R360_VIEWER_PASSWORD: change the value and run seed.py again to reset it.
    viewer_email=os.getenv('R360_VIEWER_EMAIL','viewer@resource360.local')
    viewer_password=os.getenv('R360_VIEWER_PASSWORD')
    if viewer_password:
        viewer=db.scalar(select(User).where(User.email==viewer_email))
        if not viewer:
            viewer=User(email=viewer_email,role_id=roles['Delivery Manager'].id); db.add(viewer)
        viewer.password_hash=hash_password(viewer_password); viewer.view_only=True; viewer.active=True
        db.commit(); print(f'View-only viewer provisioned: {viewer_email}')
finally: db.close()
