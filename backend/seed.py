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
finally: db.close()
