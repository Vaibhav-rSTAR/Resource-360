import base64, hashlib, hmac, json, os, time
from fastapi import HTTPException, Depends, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from app.db import get_db
from app.models import User
from app.core.config import settings

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/token")
# Assignment / allocation write permissions (Resource Assignment Management requirement, 2026-11-27).
# NOTE: this deliberately extends PRD Rule D ("only Delivery Managers and Resource Managers") by also allowing the
# Super Administrator, per the newer requirement's permission table. Remove it from both sets to restore strict Rule D.
ALLOCATION_EDIT_ROLES = {"Super Administrator", "Delivery Manager", "Resource Manager"}
ORG_WIDE_EDIT_ROLES = {"Super Administrator", "Resource Manager"}   # Delivery Managers are portfolio-scoped
# Client / Project master data (Create, Edit, Close). Delivery Managers act only within their portfolio.
# There is intentionally NO delete permission: Close is a lifecycle change, and no Delete capability exists.
MASTER_DATA_ADMIN_ROLES = {"Super Administrator", "Resource Manager"}
# Resource Master: SA + RM manage employee profiles, skills and the Skill / Designation masters.
# Deleting an employee profile is a separate, explicitly granted permission (Super Administrator only by default).
RESOURCE_DELETE_ROLES = {"Super Administrator"}
# Audit History is accessible to authorized users (PRD 9): administrators, delivery leadership, allocation editors and PMO.
AUDIT_VIEW_ROLES = {"Super Administrator", "Director of Delivery", "Resource Manager", "Delivery Manager", "PMO"}
# View-only accounts (users.view_only, user decision 21 Dec 2026): e.g. a Delivery Manager with read-only access to the
# complete portfolio. Whatever the role, such a user sees the whole organization (planner, Heat Map, bench, reports,
# exports, audit history) and can change nothing: every data-changing request is refused in current_user.
READ_METHODS = {"GET", "HEAD", "OPTIONS"}


def is_view_only(user) -> bool:
    return bool(getattr(user, "view_only", False))

# PBKDF2-HMAC-SHA256 password hashing; no third-party password library required.
def hash_password(password: str) -> str:
    salt=os.urandom(16)
    digest=hashlib.pbkdf2_hmac('sha256',password.encode(),salt,310_000)
    return 'pbkdf2_sha256$310000$'+base64.urlsafe_b64encode(salt).decode()+'$'+base64.urlsafe_b64encode(digest).decode()

def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme,iterations,salt,digest=encoded.split('$',3)
        if scheme!='pbkdf2_sha256': return False
        actual=hashlib.pbkdf2_hmac('sha256',password.encode(),base64.urlsafe_b64decode(salt),int(iterations))
        return hmac.compare_digest(actual,base64.urlsafe_b64decode(digest))
    except Exception: return False

def _b64(data: bytes) -> str: return base64.urlsafe_b64encode(data).rstrip(b'=').decode()
def create_access_token(subject: str):
    header=_b64(json.dumps({'alg':'HS256','typ':'JWT'},separators=(',',':')).encode())
    payload=_b64(json.dumps({'sub':subject,'exp':int(time.time())+settings.access_token_minutes*60},separators=(',',':')).encode())
    signing=f'{header}.{payload}'.encode()
    signature=_b64(hmac.new(settings.jwt_secret.encode(),signing,hashlib.sha256).digest())
    return f'{header}.{payload}.{signature}'

def _decode_token(token: str):
    try:
        header,payload,signature=token.split('.')
        signing=f'{header}.{payload}'.encode()
        expected=_b64(hmac.new(settings.jwt_secret.encode(),signing,hashlib.sha256).digest())
        if not hmac.compare_digest(signature,expected): raise ValueError('signature')
        padded=payload+'='*((4-len(payload)%4)%4)
        data=json.loads(base64.urlsafe_b64decode(padded))
        if int(data.get('exp',0)) < int(time.time()): raise ValueError('expired')
        return data
    except Exception: raise HTTPException(status_code=401,detail='Invalid or expired credentials',headers={'WWW-Authenticate':'Bearer'})

def current_user(request: Request, token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    email=_decode_token(token).get('sub')
    user=db.query(User).filter(User.email==email,User.active==True).first()
    if not user: raise HTTPException(status_code=401,detail='Invalid or expired credentials',headers={'WWW-Authenticate':'Bearer'})
    if is_view_only(user) and request.method not in READ_METHODS:
        raise HTTPException(status_code=403,detail='This is a view-only account: it cannot change anything')
    return user

def require_roles(*roles):
    def dependency(user: User = Depends(current_user)):
        if user.role.name not in roles: raise HTTPException(status_code=403,detail='Insufficient role permissions')
        return user
    return dependency

def assert_allocation_editor(user: User):
    if user.role.name not in ALLOCATION_EDIT_ROLES or is_view_only(user):
        raise HTTPException(status_code=403,detail='Only Super Administrators, Delivery Managers and Resource Managers may modify allocations')
