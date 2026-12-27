import datetime
import hashlib
import os

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import models, record, safe_login, schemas, auth
from ..database import get_db
from ..auth import limiter
from ..email_utils import email_enabled, send_email

router = APIRouter(prefix="/auth", tags=["auth"])

FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://find-me.wittyhub.co").rstrip("/")


def find_user(email: str, db: Session):
    """Email addresses are matched without regard to capitals."""
    return db.query(models.User).filter(func.lower(models.User.email) == email.strip().lower()).first()


def token_hash(token: str) -> str:
    """Only this is stored, so a leaked database holds no usable reset links."""
    return hashlib.sha256(token.encode()).hexdigest()


@router.post("/signup", response_model=schemas.TokenResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/hour")
def signup(request: Request, payload: schemas.SignupRequest, db: Session = Depends(get_db)):
    """
    Creates a brand new Organization (the paying customer) plus its first
    admin User, and returns a real access token — this is what the
    onboarding wizard's first step calls. Rate-limited to 5/hour per IP
    to blunt automated account-creation abuse.
    """
    existing = find_user(payload.email, db)
    if existing:
        raise HTTPException(status_code=400, detail="An account with this email already exists")

    org = models.Organization(name=payload.organization_name)
    db.add(org)
    db.flush()  # assigns org.id without committing yet

    user = models.User(
        organization_id=org.id,
        email=payload.email.lower(),
        hashed_password=auth.hash_password(payload.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    db.refresh(org)

    token = auth.create_access_token(user_id=user.id, organization_id=org.id)
    return schemas.TokenResponse(access_token=token, organization_id=org.id, organization_name=org.name)


@router.post("/login", response_model=schemas.TokenResponse)
@limiter.limit("10/minute")
def login(request: Request, code: str = Form("", max_length=20), form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    """
    Standard OAuth2 password-flow login (this is also what powers the
    'Authorize' button in the /docs page). email goes in the 'username'
    field per the OAuth2 spec form fields. Rate-limited to 10/minute per
    IP — generous for real use, tight enough to blunt brute-forcing.
    """
    user = find_user(form_data.username, db)
    if not user or not auth.verify_password(form_data.password, user.hashed_password):
        if user:
            record.write(db, "Wrong password", org=user.organization_id, key=f"o{user.id}", who=user.email, role="owner", ip=auth.client_ip(request))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    safe_login.check(db, user, f"o{user.id}", code)
    record.write(db, "Signed in", org=user.organization_id, key=f"o{user.id}", who=user.email, role="owner", ip=auth.client_ip(request))
    org = db.query(models.Organization).filter(models.Organization.id == user.organization_id).first()
    token = auth.create_access_token(user_id=user.id, organization_id=user.organization_id, token_no=user.token_no or 0)
    return schemas.TokenResponse(access_token=token, organization_id=org.id, organization_name=org.name)


@router.post("/forgot-password", response_model=schemas.MessageResponse)
@limiter.limit("5/hour")
def forgot_password(
    request: Request,
    payload: schemas.ForgotPasswordRequest,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Gives the same answer whether or not the email has an account, so it
    can't be used to find out who does. The email goes out after the reply
    for the same reason: otherwise a slower answer would give it away.
    """
    if not email_enabled():
        raise HTTPException(status_code=503, detail="Password reset isn't switched on yet. Please contact support.")
    user = find_user(payload.email, db)
    if user:
        token = auth.generate_reset_token()
        user.reset_token = token_hash(token)
        user.reset_token_expires_at = datetime.datetime.utcnow() + datetime.timedelta(
            minutes=auth.RESET_TOKEN_EXPIRE_MINUTES
        )
        db.commit()
        # After the # so the token never reaches a web server's logs.
        link = f"{FRONTEND_URL}/#reset={token}"
        background.add_task(
            send_email,
            to=user.email,
            subject="Reset your find-me password",
            body=(
                f"Someone asked to reset the password for this find-me account.\n\n"
                f"Choose a new password here (works once, for {auth.RESET_TOKEN_EXPIRE_MINUTES} minutes):\n{link}\n\n"
                f"If that wasn't you, ignore this email. Your password hasn't changed."
            ),
        )
    return schemas.MessageResponse(message="If that email has an account, a reset link has been sent.")


@router.post("/reset-password", response_model=schemas.MessageResponse)
@limiter.limit("10/hour")
def reset_password(request: Request, payload: schemas.ResetPasswordRequest, db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.reset_token == token_hash(payload.token)).first()
    if not user or not user.reset_token_expires_at or user.reset_token_expires_at < datetime.datetime.utcnow():
        raise HTTPException(status_code=400, detail="That reset link has expired or was already used")
    user.hashed_password = auth.hash_password(payload.new_password)
    user.token_no = (user.token_no or 0) + 1  # whoever knew the old password is signed out
    user.reset_token = None
    user.reset_token_expires_at = None
    db.commit()
    return schemas.MessageResponse(message="Password updated. You can now sign in.")
