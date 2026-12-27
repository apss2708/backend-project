"""Prometheus metrics.

Process-level series (HTTP requests, Python runtime) come from the default
prometheus_client registry. Business series (jobs by status, transactions,
anomalies, rejected rows, LLM-failed batches) are derived from the database
on each scrape, so the API and workers stay consistent without a shared
multiprocess metrics directory.

Suggested alert rules (see README): failed-job rate > threshold, llm_failed_batches
growing, any job stuck in processing.
"""

import logging
from typing import Optional

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Gauge, generate_latest
from sqlalchemy import func
from sqlalchemy.orm import Session

logger = logging.getLogger("app.core.metrics")

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests by method, normalized path and status",
    ["method", "path", "status"],
)
JOBS_BY_STATUS = Gauge("jobs_by_status", "Jobs by status", ["status"])
TRANSACTIONS_TOTAL = Gauge("transactions_total", "Cleaned transactions stored")
ANOMALIES_TOTAL = Gauge("anomalies_total", "Anomalous transactions stored")
REJECTED_ROWS_TOTAL = Gauge("rejected_rows_total", "Rows quarantined during cleaning")
LLM_FAILED_BATCHES_TOTAL = Gauge("llm_failed_batches_total", "LLM classification batches that fell back")


def record_http_request(method: str, path: str, status: int) -> None:
    try:
        HTTP_REQUESTS.labels(method=method, path=path, status=str(status)).inc()
    except Exception:  # metrics must never break traffic
        logger.debug("Failed to record HTTP metric", exc_info=True)


def _safe_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def refresh_db_gauges(db: Session) -> None:
    """Recompute business gauges from Postgres/SQLite. Best-effort."""
    try:
        from app.models.job import Job
        from app.models.transaction import Transaction

        for status, count in db.query(Job.status, func.count(Job.id)).group_by(Job.status).all():
            JOBS_BY_STATUS.labels(status=str(status)).set(_safe_int(count))
        TRANSACTIONS_TOTAL.set(_safe_int(db.query(func.count(Transaction.id)).scalar()))
        ANOMALIES_TOTAL.set(
            _safe_int(db.query(func.count(Transaction.id)).filter(Transaction.is_anomaly.is_(True)).scalar())
        )
        REJECTED_ROWS_TOTAL.set(_safe_int(db.query(func.sum(Job.row_count_rejected)).scalar()))
        LLM_FAILED_BATCHES_TOTAL.set(_safe_int(db.query(func.sum(Job.llm_failed_batches)).scalar()))
    except Exception:
        logger.debug("Failed to refresh DB gauges", exc_info=True)


def render_metrics(db: Optional[Session] = None) -> bytes:
    if db is not None:
        refresh_db_gauges(db)
    return generate_latest(REGISTRY)


METRICS_CONTENT_TYPE = CONTENT_TYPE_LATEST
