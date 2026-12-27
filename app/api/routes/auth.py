"""Per-user auth: register/login (local JWT), current user, data export/erasure.

External OIDC tokens are verified in core.security.get_current_user; local
accounts are issued HS256 JWTs signed with JWT_SECRET (or API_KEY fallback).
"""

import json
import logging
from datetime import datetime
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import check_rate_limit, identity_of
from app.core.security import create_access_token, get_current_user, hash_password, require_user, verify_password
from app.models.audit_log import AuditLog
from app.models.job import Job
from app.models.transaction import Transaction
from app.models.user import User
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.services.audit import record_audit
from app.services.job_lifecycle import delete_job_everywhere

logger = logging.getLogger("app.api.routes.auth")

router = APIRouter(tags=["Auth"])


class RegisterRequest(BaseModel):
    email: str
    password: str = Field(min_length=8)


class LoginRequest(BaseModel):
    email: str
    password: str


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    created_at: Optional[datetime] = None


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


def _normalize_email(email: str) -> str:
    normalized = (email or "").strip().lower()
    if "@" not in normalized or "." not in normalized.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Invalid email address")
    return normalized


def _auth_rate_limit(request: Request) -> None:
    check_rate_limit(identity_of(request), "auth", settings.RATE_LIMIT_AUTH_PER_MINUTE)


@router.post("/auth/register", response_model=TokenResponse, status_code=201)
def register(payload: RegisterRequest, request: Request, db: Session = Depends(get_db)):
    _auth_rate_limit(request)
    email = _normalize_email(payload.email)
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="An account with this email already exists")
    try:
        user = User(email=email, password_hash=hash_password(payload.password))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not create account: {e}")
    db.add(user)
    db.commit()
    db.refresh(user)
    try:
        token = create_access_token(user)
    except ValueError as e:
        raise HTTPException(status_code=503, detail=f"Token issuance unavailable: {e}")
    record_audit(db, "auth.register", request=request, user_id=user.id)
    return TokenResponse(access_token=token, user=UserOut.model_validate(user))


@router.post("/auth/login", response_model=TokenResponse)
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)):
    _auth_rate_limit(request)
    email = _normalize_email(payload.email)
    user = db.query(User).filter(User.email == email).first()
    # Verify against a dummy-format hash path too (verify_password returns
    # False for empty/OIDC hashes) — same generic error either way.
    if not user or not verify_password(payload.password, user.password_hash or ""):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    try:
        token = create_access_token(user)
    except ValueError as e:
        raise HTTPException(status_code=503, detail=f"Token issuance unavailable: {e}")
    record_audit(db, "auth.login", request=request, user_id=user.id)
    return TokenResponse(access_token=token, user=UserOut.model_validate(user))


@router.get("/auth/me", response_model=UserOut)
def me(request: Request, db: Session = Depends(get_db), current_user: Optional[User] = Depends(get_current_user)):
    user = require_user(request)
    return UserOut.model_validate(user)


@router.get("/users/me/export")
def export_my_data(
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    """Download everything we hold about the caller (DPDP/GDPR access right)."""
    user = require_user(request)
    jobs = db.query(Job).filter(Job.user_id == user.id).order_by(Job.created_at).all()
    transactions = []
    for job in jobs:
        for t in db.query(Transaction).filter(Transaction.job_id == job.id).all():
            transactions.append(
                {
                    "job_id": str(job.id), "txn_id": t.txn_id,
                    "date": t.date.isoformat() if t.date else None,
                    "merchant": t.merchant, "amount": str(t.amount) if t.amount is not None else None,
                    "currency": t.currency, "status": t.status, "category": t.category,
                    "account_id": t.account_id, "is_anomaly": bool(t.is_anomaly),
                }
            )
    payload = {
        "user": {"id": str(user.id), "email": user.email, "created_at": user.created_at.isoformat() if user.created_at else None},
        "jobs": [
            {
                "job_id": str(j.id), "filename": j.filename, "status": j.status,
                "row_count_raw": j.row_count_raw, "row_count_clean": j.row_count_clean,
                "row_count_rejected": j.row_count_rejected,
                "created_at": j.created_at.isoformat() if j.created_at else None,
            }
            for j in jobs
        ],
        "transactions": transactions,
        "exported_at": datetime.now().isoformat(),
    }
    record_audit(db, "users.data_exported", request=request, user_id=user.id)
    return Response(
        content=json.dumps(payload, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="my-data.json"'},
    )


@router.delete("/users/me", status_code=204)
def delete_my_account(
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    """Erasure: delete the caller's jobs (files included), subscriptions and
    account. Audit rows are anonymized (user_id nulled), not deleted, so the
    erasure itself remains auditable."""
    user = require_user(request)
    user_id = user.id
    for job in db.query(Job).filter(Job.user_id == user.id).all():
        delete_job_everywhere(db, job, delete_source=True)
    for sub in db.query(WebhookSubscription).filter(WebhookSubscription.user_id == user.id).all():
        db.query(WebhookDelivery).filter(WebhookDelivery.subscription_id == sub.id).delete(synchronize_session=False)
        db.delete(sub)
    db.query(AuditLog).filter(AuditLog.user_id == user.id).update({"user_id": None}, synchronize_session=False)
    db.delete(user)
    db.commit()
    record_audit(db, "users.account_deleted", request=request, user_id=None, detail={"deleted_user_id": str(user_id)})
    return Response(status_code=204)
