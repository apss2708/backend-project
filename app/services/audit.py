"""Audit logging for security-relevant actions (DPDP readiness).

Best-effort by design: an audit failure must never fail the user-visible
operation, so writes are wrapped and rolled back on error.
"""

import logging
from typing import Any, Dict, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog

logger = logging.getLogger("app.services.audit")


def record_audit(
    db: Session,
    action: str,
    request=None,
    job_id: Optional[UUID] = None,
    user_id: Optional[UUID] = None,
    detail: Optional[Dict[str, Any]] = None,
) -> Optional[AuditLog]:
    try:
        if user_id is None and request is not None:
            user_id = getattr(request.state, "user_id", None)
        ip = None
        user_agent = None
        if request is not None:
            ip = request.client.host if getattr(request, "client", None) else None
            user_agent = (request.headers.get("user-agent") or "")[:512] or None
        entry = AuditLog(
            user_id=user_id, job_id=job_id, action=action,
            ip=ip, user_agent=user_agent, detail=detail,
        )
        db.add(entry)
        db.commit()
        return entry
    except Exception as e:  # pragma: no cover - exercised only on DB trouble
        logger.warning(f"Audit write failed for action={action}: {e}")
        try:
            db.rollback()
        except Exception:
            pass
        return None
