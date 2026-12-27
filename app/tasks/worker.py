"""Celery pipeline, split into replayable stage tasks.

Stages (each a `@celery_app.task` operating on persisted DB state, so a
failed stage can be replayed without re-running — and re-paying LLM calls
for — earlier stages):

    ingest_and_clean  ->  detect_anomalies_stage  ->  classify_categories_stage
        ->  summarize_stage  ->  finalize_stage

`process_transaction_csv` is the entry task used by uploads; the
`resume_from_*` tasks back the POST /jobs/{id}/retry endpoint.
Intermediate state lives in the transactions table, not in task arguments,
so every stage is independently invocable and idempotent.
"""

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date as dt_date
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

import redis
from sqlalchemy.orm import Session

from app.core.celery import celery_app
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.enums import JobStatus
from app.core.logging import setup_logging
from app.core.telemetry import init_sentry, init_tracing
from app.models.job import Job
from app.models.rejected_row import RejectedRow
from app.models.summary import JobSummary
from app.models.transaction import Transaction
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.services import storage as storage_service
from app.services.anomaly_detector import detect_anomalies
from app.services.cleaner import clean_records_report
from app.services.csv_parser import CSVParserError, parse_and_validate_csv
from app.services.fx_rates import convert_to_base, get_fx_rates
from app.services.job_lifecycle import clear_job_data
from app.services.llm_service import classify_categories_batch, generate_narrative_summary
from app.services.notifications import notify_job_event
from app.services.summary_builder import compile_job_metrics
from app.services.webhooks import build_event_payload, deliver_payload

setup_logging()
init_sentry()
init_tracing()
logger = logging.getLogger("app.tasks.worker")

redis_client = redis.from_url(settings.REDIS_URL, decode_responses=True)

ALLOWED = settings  # readability alias avoided; taxonomy via settings.allowed_categories


def update_progress(job_id_str: str, stage: str, completed: int, total: int):
    try:
        redis_client.set(
            f"job:{job_id_str}:progress",
            json.dumps({"stage": stage, "completed": completed, "total": total}),
            ex=86400,
        )
    except Exception as e:
        logger.error(f"Failed to update progress in Redis: {e}")


# --------------------------------------------------------------------- utils
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fail_job(db: Session, job: Job, message: str) -> None:
    job.status = JobStatus.FAILED.value
    job.stage = "failed"
    job.error_message = message
    job.completed_at = _now()
    db.commit()
    update_progress(str(job.id), "failed", 0, 0)
    notify_job_event(db, job, "job.failed")


def _send_to_dlq(job_id_str: str, error: str) -> None:
    try:
        redis_client.ping(socket_connect_timeout=1, socket_timeout=1)
    except Exception:
        logger.warning(f"Broker unreachable; dead-letter for job {job_id_str} recorded in DB only")
        return
    try:
        celery_app.send_task("app.tasks.worker.dead_letter", args=[job_id_str, error], queue="dlq", retry=False)
    except Exception as e:  # broker unreachable: job row already records the failure
        logger.warning(f"Failed to enqueue dead-letter for job {job_id_str}: {e}")


def _handle_unexpected(db: Session, job_id, job_id_str: str, stage_name: str, exc: Exception) -> None:
    logger.exception(f"Stage {stage_name} failed unexpectedly", extra={"job_id": job_id_str, "stage": stage_name})
    try:
        db.rollback()
        job = db.query(Job).filter(Job.id == job_id).first()
        if job:
            _fail_job(db, job, f"Internal processing error in stage '{stage_name}': {exc}")
    except Exception as db_err:
        logger.error(f"Failed to record stage failure for job {job_id_str}: {db_err}")
    _send_to_dlq(job_id_str, str(exc))


def _load_job(db: Session, job_id) -> Job | None:
    return db.query(Job).filter(Job.id == job_id).first()


def _to_date(value) -> dt_date | None:
    if value is None:
        return None
    if isinstance(value, dt_date):
        return value
    try:
        return dt_date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _records_from_rows(rows) -> list[dict]:
    return [
        {
            "txn_id": r.txn_id, "date": r.date.isoformat() if r.date else None,
            "raw_date": r.raw_date, "merchant": r.merchant or "", "amount": r.amount,
            "raw_amount": r.raw_amount, "currency": r.currency or "", "status": r.status or "",
            "category": r.category or "", "account_id": r.account_id or "", "notes": r.notes,
            "is_anomaly": bool(r.is_anomaly), "anomaly_reason": r.anomaly_reason,
        }
        for r in rows
    ]


def _claim_for_ingest(db: Session, job: Job, job_id_str: str) -> str:
    """Atomically claim a job for ingestion. Returns 'claimed' or 'skip'.

    completed -> skip; fresh processing -> skip (another worker owns it);
    stale processing / pending / failed / pending_upload -> claim via a
    conditional UPDATE so two racing workers cannot both proceed. Safe to
    reclaim: an interrupted ingest commits nothing (single transaction).
    """
    now = _now()
    started_at = job.processing_started_at
    if started_at is not None and started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    is_stale = (
        job.status == JobStatus.PROCESSING.value
        and started_at is not None
        and (now - started_at).total_seconds() > settings.PROCESSING_TIMEOUT_SECONDS
    )
    if job.status == JobStatus.COMPLETED.value or (job.status == JobStatus.PROCESSING.value and not is_stale):
        logger.warning(
            "Task skipped – job already in terminal/active state",
            extra={"job_id": job_id_str, "stage": "idempotency_guard", "current_status": job.status},
        )
        return "skip"
    claimed = (
        db.query(Job)
        .filter(Job.id == job.id, Job.status == job.status)
        .update(
            {
                Job.status: JobStatus.PROCESSING.value,
                Job.processing_started_at: now,
                Job.llm_failed_batches: 0,
                Job.error_message: None,
            }
        )
    )
    db.commit()
    if not claimed:
        logger.warning("Task skipped – job claimed by another worker", extra={"job_id": job_id_str, "stage": "idempotency_guard"})
        return "skip"
    db.refresh(job)
    return "claimed"


def _resolve_source_path(job: Job, file_path) -> str | None:
    """Return a local path to the source bytes, fetching from storage if needed."""
    if job.storage_key:
        dest = storage_service.get_storage().ensure_local_copy(job.storage_key, settings.UPLOAD_DIR)
        job.file_path = dest
        return dest
    candidate = file_path or job.file_path
    return candidate


# ---------------------------------------------------------------- stage: ingest
@celery_app.task(name="app.tasks.worker.ingest_and_clean")
def ingest_and_clean(job_id_str: str, file_path: str | None = None):
    job_id = UUID(job_id_str)
    db: Session = SessionLocal()
    try:
        job = _load_job(db, job_id)
        if not job:
            logger.error("Job not found in database", extra={"job_id": job_id_str, "stage": "ingestion"})
            return None
        if _claim_for_ingest(db, job, job_id_str) == "skip":
            return "skip"

        local_path = _resolve_source_path(job, file_path)
        if not local_path:
            _fail_job(db, job, "Source file is no longer available; re-upload required.")
            return None

        log_ctx = {"job_id": job_id_str, "stage": "ingestion"}
        logger.info("Stage A/B: Ingesting, validating and cleaning CSV", extra=log_ctx)
        update_progress(job_id_str, "Ingestion", 0, 100)
        try:
            raw_records = parse_and_validate_csv(local_path)
        except CSVParserError as e:
            logger.error("Ingestion failed: CSV validation error", extra={**log_ctx, "error": str(e)})
            _fail_job(db, job, f"CSV validation failed: {e}")
            return None

        job.row_count_raw = len(raw_records)
        clear_job_data(db, job)  # idempotent re-ingest after a stale reclaim
        outcome = clean_records_report(raw_records, default_account_id=job.default_account_id)
        job.row_count_rejected = len(outcome.rejected)
        update_progress(job_id_str, "Cleaning", 0, 100)

        for rejected in outcome.rejected[: settings.MAX_REJECTED_ROWS_STORED]:
            db.add(
                RejectedRow(
                    job_id=job.id, row_index=rejected.row_index,
                    raw_data={k: str(v) for k, v in rejected.record.items()},
                    reason=rejected.reason,
                )
            )
        if len(outcome.rejected) > 20:
            logger.warning(
                f"{len(outcome.rejected)} rows rejected; first 20 logged, see rejected_rows table",
                extra={**log_ctx, "rejected_count": len(outcome.rejected)},
            )
        for rejected in outcome.rejected[:20]:
            logger.warning(
                "Row quarantined during cleaning",
                extra={**log_ctx, "reason": rejected.reason, "row_index": rejected.row_index},
            )

        if not outcome.cleaned:
            first_reason = outcome.rejected[0].reason if outcome.rejected else "unknown"
            _fail_job(db, job, f"Data cleaning failed: all {len(outcome.rejected)} rows rejected. First error: {first_reason}")
            return None

        for r in outcome.cleaned:
            db.add(
                Transaction(
                    job_id=job.id, txn_id=r.get("txn_id"), raw_date=r.get("raw_date"),
                    date=_to_date(r.get("date")), merchant=r["merchant"], raw_amount=r.get("raw_amount"),
                    amount=r["amount"], currency=r["currency"], status=r["status"],
                    category=r["category"], account_id=r["account_id"], notes=r.get("notes"),
                    is_anomaly=False, anomaly_reason=None, llm_category=None,
                    llm_raw_response=None, llm_failed=False,
                )
            )
        job.row_count_clean = len(outcome.cleaned)
        job.stage = "ingested"
        db.commit()
        update_progress(job_id_str, "Cleaning", 100, 100)
        logger.info("Ingestion complete", extra={**log_ctx, "raw_count": len(raw_records), "clean_count": len(outcome.cleaned), "rejected_count": len(outcome.rejected)})
        return job_id_str
    except Exception as e:
        _handle_unexpected(db, job_id, job_id_str, "ingestion", e)
        return None
    finally:
        db.close()


# ------------------------------------------------------------- stage: anomalies
@celery_app.task(name="app.tasks.worker.detect_anomalies_stage")
def detect_anomalies_stage(job_id_str: str):
    job_id = UUID(job_id_str)
    db: Session = SessionLocal()
    try:
        job = _load_job(db, job_id)
        if not job:
            return None
        if job.status == JobStatus.COMPLETED.value or job.stage not in (None, "ingested", "anomalies_detected"):
            return "skip"
        update_progress(job_id_str, "Anomaly Detection", 0, 100)
        rows = db.query(Transaction).filter(Transaction.job_id == job_id).all()
        records = _records_from_rows(rows)
        try:
            detect_anomalies(records)
        except Exception as e:
            _fail_job(db, job, f"Anomaly detection failed: {e}")
            return None
        for row, rec in zip(rows, records):
            row.is_anomaly = bool(rec.get("is_anomaly", False))
            row.anomaly_reason = rec.get("anomaly_reason")
        job.stage = "anomalies_detected"
        db.commit()
        update_progress(job_id_str, "Anomaly Detection", 100, 100)
        return job_id_str
    except Exception as e:
        _handle_unexpected(db, job_id, job_id_str, "anomaly_detection", e)
        return None
    finally:
        db.close()


# ------------------------------------------------------------ stage: classify
def _row_to_classify_dict(row: Transaction, temp_index: int) -> dict:
    return {
        "temp_index": temp_index, "merchant": row.merchant or "",
        "amount": row.amount if row.amount is not None else Decimal("0"),
        "currency": row.currency or "", "notes": row.notes or "",
        "_row_id": row.id,
    }


def _classify_dict_batch(batch: list[dict]) -> bool:
    _, was_successful = classify_categories_batch(batch)
    return was_successful


def _write_back_classifications(db: Session, batch: list[dict]) -> None:
    for item in batch:
        row = db.query(Transaction).filter(Transaction.id == item["_row_id"]).first()
        if not row:
            continue
        row.category = item["llm_category"]
        row.llm_category = item["llm_category"]
        row.llm_raw_response = item.get("llm_raw_response")
        row.llm_failed = bool(item.get("llm_failed", False))


@celery_app.task(name="app.tasks.worker.classify_batch")
def classify_batch_task(job_id_str: str, row_ids: list):
    """Classify one batch of rows (unit of work for chord fan-out)."""
    db: Session = SessionLocal()
    try:
        rows = [db.query(Transaction).filter(Transaction.id == UUID(str(rid))).first() for rid in row_ids]
        rows = [r for r in rows if r is not None]
        batch = [_row_to_classify_dict(r, i) for i, r in enumerate(rows)]
        was_successful = _classify_dict_batch(batch)
        _write_back_classifications(db, batch)
        job = _load_job(db, UUID(job_id_str))
        if job and not was_successful:
            job.llm_failed_batches = (job.llm_failed_batches or 0) + 1
        db.commit()
        return len(batch)
    except Exception:
        logger.exception("classify_batch failed", extra={"job_id": job_id_str, "stage": "llm_classification"})
        try:
            db.rollback()
        except Exception:
            pass
        return 0
    finally:
        db.close()


@celery_app.task(name="app.tasks.worker.classification_chord_done")
def classification_chord_done(results, job_id_str: str):
    db: Session = SessionLocal()
    try:
        job = _load_job(db, UUID(job_id_str))
        if job:
            job.stage = "classified"
            db.commit()
        return job_id_str
    finally:
        db.close()


def _classify_with_chords(db: Session, job_id_str: str, batches: list[list[dict]]) -> None:
    """Fan batches out to workers via a Celery chord, then wait for completion.

    Requires broker-connected workers consuming those batch tasks; the
    blocking get() occupies one worker slot, so keep CELERY_CONCURRENCY >= 2.
    """
    from celery import chord, group

    group_tasks = group(
        classify_batch_task.s(job_id_str, [str(item["_row_id"]) for item in batch]) for batch in batches
    )
    chord(group_tasks, classification_chord_done.s(job_id_str)).apply_async().get(timeout=3600)


@celery_app.task(name="app.tasks.worker.classify_categories_stage")
def classify_categories_stage(job_id_str: str):
    job_id = UUID(job_id_str)
    db: Session = SessionLocal()
    try:
        job = _load_job(db, job_id)
        if not job:
            return None
        if job.status == JobStatus.COMPLETED.value or job.stage not in (None, "ingested", "anomalies_detected", "classified"):
            return "skip"

        allowed = set(settings.allowed_categories)
        rows = (
            db.query(Transaction)
            .filter(Transaction.job_id == job_id)
            .order_by(Transaction.date, Transaction.txn_id)
            .all()
        )
        to_classify = [r for r in rows if (r.category not in allowed) or r.llm_failed]
        if not to_classify:
            job.stage = "classified"
            db.commit()
            update_progress(job_id_str, "LLM Classification", 100, 100)
            return job_id_str

        batch_size = settings.LLM_BATCH_SIZE
        batches = [
            [_row_to_classify_dict(r, idx) for idx, r in enumerate(to_classify[i:i + batch_size])]
            for i in range(0, len(to_classify), batch_size)
        ]
        logger.info(
            "LLM batch classification starting",
            extra={"job_id": job_id_str, "stage": "llm_classification", "rows_to_classify": len(to_classify), "batch_size": batch_size, "batches": len(batches)},
        )

        if settings.CLASSIFY_USE_CHORDS and len(batches) > 1:
            _classify_with_chords(db, job_id_str, batches)
        elif settings.CLASSIFY_PARALLEL and len(batches) > 1:
            workers = max(1, min(settings.CLASSIFY_MAX_WORKERS, len(batches)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                successes = list(pool.map(_classify_dict_batch, batches))
            failed = successes.count(False)
            for batch in batches:
                _write_back_classifications(db, batch)
            if failed:
                job.llm_failed_batches = (job.llm_failed_batches or 0) + failed
            db.commit()
        else:
            for batch in batches:
                was_successful = _classify_dict_batch(batch)
                _write_back_classifications(db, batch)
                if not was_successful:
                    job.llm_failed_batches = (job.llm_failed_batches or 0) + 1
                db.commit()

        job.stage = "classified"
        db.commit()
        update_progress(job_id_str, "LLM Classification", len(to_classify), len(to_classify))
        logger.info("Stage D complete", extra={"job_id": job_id_str, "stage": "llm_classification"})
        return job_id_str
    except Exception as e:
        _handle_unexpected(db, job_id, job_id_str, "llm_classification", e)
        return None
    finally:
        db.close()


# ------------------------------------------------------------- stage: summarize
@celery_app.task(name="app.tasks.worker.summarize_stage")
def summarize_stage(job_id_str: str):
    job_id = UUID(job_id_str)
    db: Session = SessionLocal()
    try:
        job = _load_job(db, job_id)
        if not job:
            return None
        existing = db.query(JobSummary).filter(JobSummary.job_id == job_id).first()
        if existing and job.stage in ("summarized", "completed"):
            return "skip"

        update_progress(job_id_str, "Summary Generation", 0, 100)
        rows = db.query(Transaction).filter(Transaction.job_id == job_id).all()
        records = _records_from_rows(rows)
        metrics = compile_job_metrics(records)
        rates = get_fx_rates()
        currency_totals = {
            "INR": Decimal(str(metrics["total_spend_inr"])),
            "USD": Decimal(str(metrics["total_spend_usd"])),
        }
        # Include any other currencies present in successful rows.
        for r in records:
            if r.get("status") == "SUCCESS" and r.get("currency") not in currency_totals:
                currency_totals[r["currency"]] = currency_totals.get(r["currency"], Decimal("0")) + Decimal(str(r["amount"]))
        metrics["total_spend_base"] = convert_to_base(currency_totals, rates)
        metrics["fx_source"] = rates.source
        metrics["usd_inr_rate"] = rates.usd_inr

        try:
            summary_data = generate_narrative_summary(metrics)
        except Exception as e:
            logger.error(
                "Stage E failed – using fallback summary",
                extra={"job_id": job_id_str, "stage": "summary_generation", "error": str(e)},
            )
            summary_data = {
                "total_spend_inr": metrics["total_spend_inr"],
                "total_spend_usd": metrics["total_spend_usd"],
                "top_merchants": metrics["top_merchants"],
                "anomaly_count": metrics["anomaly_count"],
                "narrative": f"Partial pipeline completion. Narrative summary generation failed: {e}",
                "risk_level": "medium" if metrics["anomaly_count"] > 0 else "low",
            }

        if existing:
            db.delete(existing)
            db.flush()
        db.add(
            JobSummary(
                job_id=job.id,
                total_spend_inr=summary_data["total_spend_inr"],
                total_spend_usd=summary_data["total_spend_usd"],
                top_merchants_json=summary_data["top_merchants"],
                anomaly_count=summary_data["anomaly_count"],
                narrative=summary_data["narrative"],
                risk_level=summary_data["risk_level"],
            )
        )
        job.stage = "summarized"
        db.commit()
        update_progress(job_id_str, "Summary Generation", 100, 100)
        return job_id_str
    except Exception as e:
        _handle_unexpected(db, job_id, job_id_str, "summary_generation", e)
        return None
    finally:
        db.close()


# -------------------------------------------------------------- stage: finalize
@celery_app.task(name="app.tasks.worker.finalize_stage")
def finalize_stage(job_id_str: str):
    job_id = UUID(job_id_str)
    db: Session = SessionLocal()
    try:
        job = _load_job(db, job_id)
        if not job:
            return None
        if job.status == JobStatus.COMPLETED.value:
            return "skip"
        clean_count = db.query(Transaction).filter(Transaction.job_id == job_id).count()
        job.row_count_clean = clean_count
        job.status = JobStatus.COMPLETED.value
        job.stage = "completed"
        job.completed_at = _now()
        db.commit()
        update_progress(job_id_str, "completed", clean_count, clean_count)
        logger.info(
            "Processing task completed successfully",
            extra={"job_id": job_id_str, "stage": "finalization", "clean_count": clean_count},
        )
        if settings.DELETE_SOURCE_ON_COMPLETE:
            storage_service.delete_job_source(job)
        notify_job_event(db, job, "job.completed")
        return job_id_str
    except Exception as e:
        _handle_unexpected(db, job_id, job_id_str, "finalization", e)
        return None
    finally:
        db.close()


# ------------------------------------------------------------------- entrypoints
def _run_stages(job_id_str: str, stages) -> bool:
    for stage in stages:
        result = stage(job_id_str)
        if result is None:
            return False
        if result == "skip":
            return True
    return True


@celery_app.task(name="app.tasks.worker.process_transaction_csv")
def process_transaction_csv(job_id_str: str, file_path: str | None = None):
    logger.info("Starting Celery task", extra={"job_id": job_id_str, "stage": "startup"})
    try:
        ingest_result = ingest_and_clean(job_id_str, file_path)
        if ingest_result is None:
            return False
        if ingest_result == "skip":
            return True
        return _run_stages(job_id_str, [detect_anomalies_stage, classify_categories_stage, summarize_stage, finalize_stage])
    except Exception as e:
        logger.exception("Unexpected error in background worker", extra={"job_id": job_id_str, "stage": "unhandled_exception"})
        _send_to_dlq(job_id_str, str(e))
        return False


@celery_app.task(name="app.tasks.worker.resume_from_classification")
def resume_from_classification(job_id_str: str):
    return _run_stages(job_id_str, [classify_categories_stage, summarize_stage, finalize_stage])


@celery_app.task(name="app.tasks.worker.resume_from_summary")
def resume_from_summary(job_id_str: str):
    return _run_stages(job_id_str, [summarize_stage, finalize_stage])


@celery_app.task(name="app.tasks.worker.dead_letter", queue="dlq")
def dead_letter(job_id_str: str, error: str):
    """Terminal sink for permanently failed jobs (consumed by a -Q dlq worker)."""
    logger.error(
        "Job dead-lettered",
        extra={"job_id": job_id_str, "stage": "dead_letter", "error": error},
    )
    return True


@celery_app.task(name="app.tasks.worker.deliver_webhook")
def deliver_webhook(delivery_id_str: str):
    db: Session = SessionLocal()
    try:
        delivery = db.query(WebhookDelivery).filter(WebhookDelivery.id == UUID(delivery_id_str)).first()
        if not delivery:
            return False
        sub = db.query(WebhookSubscription).filter(WebhookSubscription.id == delivery.subscription_id).first()
        if not sub:
            delivery.status = "failed"
            delivery.error = "subscription no longer exists"
            db.commit()
            return False
        job = db.query(Job).filter(Job.id == delivery.job_id).first() if delivery.job_id else None
        payload = build_event_payload(delivery.event, job) if job else {"event": delivery.event, "job_id": str(delivery.job_id)}

        attempts_max = max(1, settings.WEBHOOK_MAX_ATTEMPTS)
        ok = False
        for attempt in range(1, attempts_max + 1):
            ok, status_code, error = deliver_payload(sub.url, sub.secret, delivery.event, payload)
            delivery.attempts = (delivery.attempts or 0) + 1
            delivery.status_code = status_code
            delivery.error = error
            delivery.status = "delivered" if ok else ("failed" if attempt == attempts_max else "pending")
            db.commit()
            if ok:
                break
            if attempt < attempts_max:
                time.sleep(min(30, 2 ** attempt))
        return ok
    except Exception:
        logger.exception("Webhook delivery failed", extra={"stage": "webhook_delivery"})
        try:
            db.rollback()
        except Exception:
            pass
        return False
    finally:
        db.close()


@celery_app.task(name="app.tasks.worker.purge_expired_data_task")
def purge_expired_data_task():
    """Retention purge (Celery beat, daily): delete jobs older than the cutoff."""
    if settings.DATA_RETENTION_DAYS <= 0:
        return 0
    from datetime import timedelta

    from app.services.job_lifecycle import delete_job_everywhere

    cutoff = _now() - timedelta(days=settings.DATA_RETENTION_DAYS)
    db: Session = SessionLocal()
    try:
        jobs = db.query(Job).filter(Job.created_at < cutoff).all()
        job_ids = [j.id for j in jobs]
        for job in jobs:
            delete_job_everywhere(db, job, delete_source=True)
        logger.info(f"Retention purge deleted {len(job_ids)} jobs older than {cutoff.isoformat()}")
        return len(job_ids)
    finally:
        db.close()
