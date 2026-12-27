import secrets
from datetime import datetime
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.user import User
from app.models.webhook import KNOWN_EVENTS, WebhookDelivery, WebhookSubscription
from app.services.audit import record_audit

router = APIRouter(tags=["Webhooks"])


class WebhookCreateRequest(BaseModel):
    url: str
    events: List[str]


class WebhookOut(BaseModel):
    id: UUID
    url: str
    events: list
    active: bool
    created_at: Optional[datetime] = None


class WebhookCreatedOut(WebhookOut):
    secret: str


class WebhookDeliveryOut(BaseModel):
    id: UUID
    subscription_id: UUID
    job_id: Optional[UUID] = None
    event: str
    status: str
    attempts: int
    status_code: Optional[int] = None
    created_at: Optional[datetime] = None


def _scope(db: Session, current_user: Optional[User]):
    query = db.query(WebhookSubscription)
    if current_user is not None:
        query = query.filter(WebhookSubscription.user_id == current_user.id)
    else:
        query = query.filter(WebhookSubscription.user_id.is_(None))
    return query


@router.post("/webhooks", response_model=WebhookCreatedOut, status_code=201)
def create_webhook(
    payload: WebhookCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    url = (payload.url or "").strip()
    if not (url.startswith("https://") or url.startswith("http://")):
        raise HTTPException(status_code=400, detail="Webhook URL must be http(s)")
    events = [e.strip() for e in (payload.events or []) if e and e.strip()]
    if not events:
        raise HTTPException(status_code=400, detail="At least one event is required")
    invalid = [e for e in events if e != "*" and e not in KNOWN_EVENTS]
    if invalid:
        raise HTTPException(status_code=400, detail=f"Unknown events: {', '.join(invalid)}. Known: {', '.join(sorted(KNOWN_EVENTS))} or *")
    sub = WebhookSubscription(
        user_id=current_user.id if current_user else None,
        url=url, secret=secrets.token_urlsafe(32), events=events, active=True,
    )
    db.add(sub)
    db.commit()
    db.refresh(sub)
    record_audit(db, "webhook.created", request=request, user_id=sub.user_id, detail={"events": events})
    return WebhookCreatedOut(
        id=sub.id, url=sub.url, events=sub.events or [], active=sub.active,
        created_at=sub.created_at, secret=sub.secret,
    )


@router.get("/webhooks", response_model=List[WebhookOut])
def list_webhooks(
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    subs = _scope(db, current_user).order_by(WebhookSubscription.created_at.desc()).all()
    return [
        WebhookOut(id=s.id, url=s.url, events=s.events or [], active=s.active, created_at=s.created_at)
        for s in subs
    ]


@router.delete("/webhooks/{subscription_id}", status_code=204)
def delete_webhook(
    subscription_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    sub = _scope(db, current_user).filter(WebhookSubscription.id == subscription_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Webhook subscription not found")
    sub_id = sub.id
    db.query(WebhookDelivery).filter(WebhookDelivery.subscription_id == sub_id).delete(synchronize_session=False)
    db.delete(sub)
    db.commit()
    record_audit(db, "webhook.deleted", request=request, user_id=current_user.id if current_user else None, detail={"subscription_id": str(sub_id)})
    from fastapi.responses import Response

    return Response(status_code=204)


@router.get("/webhooks/deliveries", response_model=List[WebhookDeliveryOut])
def list_deliveries(
    job_id: Optional[UUID] = Query(None),
    subscription_id: Optional[UUID] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    sub_ids = [s.id for s in _scope(db, current_user).all()]
    query = db.query(WebhookDelivery).filter(WebhookDelivery.subscription_id.in_(sub_ids))
    if subscription_id:
        query = query.filter(WebhookDelivery.subscription_id == subscription_id)
    if job_id:
        query = query.filter(WebhookDelivery.job_id == job_id)
    rows = query.order_by(WebhookDelivery.created_at.desc()).offset(offset).limit(limit).all()
    return [
        WebhookDeliveryOut(
            id=d.id, subscription_id=d.subscription_id, job_id=d.job_id, event=d.event,
            status=d.status, attempts=d.attempts, status_code=d.status_code, created_at=d.created_at,
        )
        for d in rows
    ]
