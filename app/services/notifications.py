"""Completion/failure notifications: webhooks, generic alert URL, email.

All channels are best-effort — failures are logged, never raised into the
pipeline. Email is sent only when EMAIL_NOTIFICATIONS_ENABLED and SMTP_HOST
are configured and the job has an owner with an email address.
"""

import logging
import smtplib
from email.message import EmailMessage
from typing import Optional

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.job import Job
from app.models.user import User
from app.services.webhooks import build_event_payload, dispatch_event

logger = logging.getLogger("app.services.notifications")


def _send_email_sync(to: str, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.SMTP_FROM
    msg["To"] = to
    msg.set_content(body)
    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=10) as smtp:
        if settings.SMTP_USE_TLS:
            smtp.starttls()
        if settings.SMTP_USER:
            smtp.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
        smtp.send_message(msg)


def _notify_email(db: Session, job: Job, event: str) -> None:
    if not (settings.EMAIL_NOTIFICATIONS_ENABLED and settings.SMTP_HOST and job.user_id):
        return
    user: Optional[User] = db.query(User).filter(User.id == job.user_id).first()
    if not user or "@" not in (user.email or ""):
        return
    subject = f"[Transaction Pipeline] Job {job.id} {event.split('.')[-1]}"
    body = (
        f"Job {job.id} ({job.filename}) finished with status '{job.status}'.\n"
        f"Rows: raw={job.row_count_raw} clean={job.row_count_clean} rejected={job.row_count_rejected}\n"
        f"{job.error_message or ''}\n"
    )
    _send_email_sync(user.email, subject, body)


def _notify_alert_url(job: Job, event: str) -> None:
    if event != "job.failed" or not settings.ALERT_WEBHOOK_URL:
        return
    httpx.post(
        settings.ALERT_WEBHOOK_URL,
        json={"alert": "job_failed", **build_event_payload(event, job)},
        timeout=settings.WEBHOOK_TIMEOUT_SECONDS,
    )


def notify_job_event(db: Session, job: Job, event: str) -> None:
    """Fan out one job event to webhooks, alert URL and email. Fail-open."""
    try:
        dispatch_event(db, event, job)
    except Exception as e:
        logger.warning(f"Webhook fan-out failed for job {job.id}: {e}")
    try:
        _notify_alert_url(job, event)
    except Exception as e:
        logger.warning(f"Alert webhook failed for job {job.id}: {e}")
    try:
        _notify_email(db, job, event)
    except Exception as e:
        logger.warning(f"Email notification failed for job {job.id}: {e}")
