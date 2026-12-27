"""Job deletion/reset shared by the API, retention purge and erasure flows."""

import logging

from sqlalchemy.orm import Session

from app.models.job import Job
from app.models.rejected_row import RejectedRow
from app.models.summary import JobSummary
from app.models.transaction import Transaction
from app.models.webhook import WebhookDelivery
from app.services.storage import delete_job_source

logger = logging.getLogger("app.services.job_lifecycle")


def clear_job_data(db: Session, job: Job) -> None:
    """Delete child rows (portable: explicit deletes, not FK-cascade reliance)."""
    db.query(RejectedRow).filter(RejectedRow.job_id == job.id).delete(synchronize_session=False)
    db.query(Transaction).filter(Transaction.job_id == job.id).delete(synchronize_session=False)
    db.query(JobSummary).filter(JobSummary.job_id == job.id).delete(synchronize_session=False)
    db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).delete(synchronize_session=False)


def delete_job_everywhere(db: Session, job: Job, *, delete_source: bool = True) -> None:
    clear_job_data(db, job)
    db.delete(job)
    db.commit()
    if delete_source:
        delete_job_source(job)


def reset_job_for_reingest(db: Session, job: Job) -> None:
    clear_job_data(db, job)
    job.status = "pending"
    job.stage = None
    job.row_count_raw = None
    job.row_count_clean = None
    job.row_count_rejected = 0
    job.llm_failed_batches = 0
    job.processing_started_at = None
    job.completed_at = None
    job.error_message = None
    db.commit()
