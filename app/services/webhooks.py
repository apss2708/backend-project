"""Outbound webhooks: HMAC-signed POSTs with persisted delivery attempts.

Subscriptions are per-user (service subscriptions with user_id NULL receive
events for unowned/service jobs). Delivery itself runs in the Celery worker
(``deliver_webhook`` task) so API requests never block on subscriber latency.
"""

import hashlib
import hmac
import json
import logging
from typing import Any, Dict, Tuple

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.job import Job
from app.models.webhook import KNOWN_EVENTS, WebhookDelivery, WebhookSubscription

logger = logging.getLogger("app.services.webhooks")

__all__ = ["KNOWN_EVENTS", "sign_payload", "build_event_payload", "dispatch_event", "deliver_payload"]


def _broker_reachable() -> bool:
    """Fast-path check so a down broker doesn't stall job finalization on
    producer connection retries (~19s observed). Deliveries stay 'pending'
    in the DB and can be replayed once the broker returns."""
    try:
        import redis as _redis

        client = _redis.from_url(settings.REDIS_URL, socket_connect_timeout=1, socket_timeout=1)
        return bool(client.ping())
    except Exception:
        return False


def sign_payload(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def build_event_payload(event: str, job: Job) -> Dict[str, Any]:
    return {
        "event": event,
        "job_id": str(job.id),
        "status": job.status,
        "stage": job.stage,
        "filename": job.filename,
        "user_id": str(job.user_id) if job.user_id else None,
        "row_count_raw": job.row_count_raw,
        "row_count_clean": job.row_count_clean,
        "row_count_rejected": job.row_count_rejected,
        "error_message": job.error_message,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


def dispatch_event(db: Session, event: str, job: Job) -> int:
    """Create deliveries for matching subscriptions and enqueue them.

    Returns the number of deliveries created. Never raises: notification
    failures must not fail job processing.
    """
    created = 0
    try:
        subs = db.query(WebhookSubscription).filter(WebhookSubscription.active.is_(True)).all()
        matching = [
            s for s in subs
            if event in (s.events or []) or "*" in (s.events or [])
        ]
        # Scope: a user's subscriptions only get that user's jobs; unowned
        # (service-key/dev) jobs go to service subscriptions (user_id NULL).
        matching = [s for s in matching if s.user_id is None or s.user_id == job.user_id]
        if not matching:
            return 0
        from app.tasks.worker import deliver_webhook  # lazy: avoid import cycle

        delivery_ids = []
        for sub in matching:
            delivery = WebhookDelivery(
                subscription_id=sub.id, job_id=job.id, event=event,
                status="pending", attempts=0,
            )
            db.add(delivery)
            db.flush()
            delivery_ids.append(str(delivery.id))
        db.commit()
        if not _broker_reachable():
            logger.warning("Broker unreachable; webhook deliveries left pending for replay")
            return len(delivery_ids)
        for delivery_id in delivery_ids:
            try:
                deliver_webhook.apply_async((delivery_id,), retry=False)
            except Exception as e:  # broker down: delivery stays pending for replay
                logger.warning(f"Failed to enqueue webhook delivery {delivery_id}: {e}")
            created += 1
    except Exception as e:
        logger.warning(f"Webhook dispatch failed for job {job.id} event={event}: {e}")
        try:
            db.rollback()
        except Exception:
            pass
    return created


def deliver_payload(url: str, secret: str, event: str, payload: Dict[str, Any]) -> Tuple[bool, int | None, str | None]:
    """POST one signed webhook. Returns (ok, status_code, error)."""
    body = json.dumps(payload, sort_keys=True).encode()
    headers = {
        "Content-Type": "application/json",
        "X-Webhook-Event": event,
        "X-Webhook-Signature": sign_payload(secret, body),
    }
    try:
        resp = httpx.post(url, content=body, headers=headers, timeout=settings.WEBHOOK_TIMEOUT_SECONDS)
        ok = 200 <= resp.status_code < 300
        return ok, resp.status_code, None if ok else f"HTTP {resp.status_code}"
    except Exception as e:
        return False, None, str(e)
