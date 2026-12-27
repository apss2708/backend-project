import csv
import hashlib
import io
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import List, Optional
from uuid import UUID

import redis
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import check_rate_limit, identity_of
from app.core.security import get_current_user
from app.models.audit_log import AuditLog
from app.models.job import Job
from app.models.rejected_row import RejectedRow
from app.models.summary import JobSummary
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.job import (
    AuditLogResponse,
    FxInfo,
    JobListItem,
    JobProgress,
    JobResultsResponse,
    JobStatusResponse,
    JobUploadResponse,
    RejectedRowResponse,
    StatusBreakdownItem,
)
from app.schemas.summary import JobSummaryBase
from app.schemas.transaction import TransactionResponse
from app.services import storage as storage_service
from app.services.audit import record_audit
from app.services.fx_rates import convert_to_base, get_fx_rates
from app.services.job_lifecycle import delete_job_everywhere, reset_job_for_reingest

# Celery tasks (imported at module level so tests can patch .delay targets)
from app.tasks.worker import process_transaction_csv, resume_from_classification, resume_from_summary

logger = logging.getLogger("app.api.routes.jobs")

# Backward-compatible alias: the shared auth dependency now lives in core.security.
require_api_key = get_current_user

router = APIRouter(prefix="/jobs", tags=["Jobs"], dependencies=[Depends(get_current_user)])

CSV_MIME_TYPES = {"text/csv", "application/vnd.ms-excel"}
XLSX_MIME_TYPES = {
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/octet-stream",
}
EXTENSION_MIME_TYPES = {
    ".csv": CSV_MIME_TYPES,
    ".xlsx": XLSX_MIME_TYPES,
}
ALLOWED_MIME_TYPES = CSV_MIME_TYPES | XLSX_MIME_TYPES

redis_client = redis.from_url(settings.REDIS_URL, decode_responses=True)


def _max_upload_bytes() -> int:
    return settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024


MAX_UPLOAD_SIZE = _max_upload_bytes()


# --------------------------------------------------------------------- helpers
def _scope_query(db: Session, current_user: Optional[User]):
    query = db.query(Job)
    if current_user is not None:
        query = query.filter(Job.user_id == current_user.id)
    return query


def get_owned_job(db: Session, job_id: UUID, current_user: Optional[User]) -> Job:
    job = _scope_query(db, current_user).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def _init_progress(job_id) -> None:
    try:
        redis_client.set(
            f"job:{job_id}:progress",
            json.dumps({"stage": "pending", "completed": 0, "total": 0}),
            ex=86400,
        )
    except Exception as e:
        logger.error(f"Redis initialization failed: {e}")


def _enqueue_or_fail(db: Session, job: Job, delay_callable, *args) -> None:
    try:
        # Fail fast (1s) instead of blocking the upload on producer retries
        # when the broker is down; tests inject a FakeRedis with ping().
        redis_client.ping(socket_connect_timeout=1, socket_timeout=1)
        delay_callable(*args)
    except Exception as e:
        logger.error(f"Failed to queue celery task for job {job.id}: {e}")
        job.status = "failed"
        job.error_message = f"Queue worker trigger failed: {e}"
        db.commit()
        raise HTTPException(status_code=500, detail="Failed to queue job for background processing")


def _require_completed(job: Job) -> None:
    if job.status != "completed":
        raise HTTPException(
            status_code=400,
            detail=f"Job is in state '{job.status}'. Results are only available for 'completed' jobs.",
        )


def _validate_extension_and_mime(safe_filename: str, content_type: Optional[str]) -> Path:
    suffix = Path(safe_filename).suffix.lower()
    if suffix not in EXTENSION_MIME_TYPES:
        raise HTTPException(status_code=400, detail="Invalid file format. Only .csv and .xlsx files are accepted.")
    if content_type not in EXTENSION_MIME_TYPES[suffix]:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported media type '{content_type}' for {suffix} files.",
        )
    return Path(safe_filename)


# ------------------------------------------------------------------ presigned
class PresignedUploadRequest(BaseModel):
    filename: str
    content_type: str
    size: Optional[int] = None
    account_id: Optional[str] = None


@router.post("/presigned-upload", status_code=201)
def create_presigned_upload(
    payload: PresignedUploadRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    """Create a job and a presigned PUT URL (S3 backend only).

    The client uploads bytes directly to the bucket, then calls
    POST /jobs/{id}/complete-upload to start processing.
    """
    safe_filename = Path(payload.filename or "").name or "upload.csv"
    _validate_extension_and_mime(safe_filename, payload.content_type)
    if payload.size is not None and payload.size > _max_upload_bytes():
        raise HTTPException(status_code=413, detail=f"File too large. Maximum allowed size is {settings.MAX_UPLOAD_SIZE_MB} MB.")

    storage = storage_service.get_storage()
    if getattr(storage, "backend", None) != "s3":
        raise HTTPException(status_code=409, detail="Presigned uploads require STORAGE_BACKEND=s3; use POST /jobs/upload otherwise.")

    job_id = uuid.uuid4()
    storage_key = storage_service.make_storage_key(str(job_id), safe_filename)
    job = Job(
        id=job_id, user_id=current_user.id if current_user else None,
        filename=safe_filename, status="pending_upload", storage_key=storage_key,
        default_account_id=(payload.account_id.strip() or None) if payload.account_id else None,
    )
    db.add(job)
    db.commit()
    try:
        upload_url = storage.generate_presigned_put_url(storage_key, payload.content_type)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create upload URL: {e}")
    record_audit(db, "job.presign_created", request=request, job_id=job_id, detail={"filename": safe_filename})
    return {
        "job_id": str(job_id), "status": job.status, "storage_key": storage_key,
        "upload_url": upload_url, "expires_in": settings.PRESIGNED_URL_EXPIRE_SECONDS,
    }


@router.post("/{job_id}/complete-upload")
def complete_presigned_upload(
    job_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    job = get_owned_job(db, job_id, current_user)
    if job.status != "pending_upload":
        raise HTTPException(status_code=409, detail=f"Job is in state '{job.status}'; cannot complete upload.")
    storage = storage_service.get_storage()
    if not job.storage_key or not storage.exists(job.storage_key):
        raise HTTPException(status_code=400, detail="Uploaded object not found in storage.")
    try:
        size = storage.object_size(job.storage_key)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not inspect uploaded object: {e}")
    if size > _max_upload_bytes():
        storage.delete(job.storage_key)
        job.status = "failed"
        job.error_message = "Uploaded object exceeds maximum size."
        db.commit()
        raise HTTPException(status_code=413, detail="Uploaded object exceeds maximum allowed size.")
    if size == 0:
        raise HTTPException(status_code=400, detail="Uploaded object is empty.")

    job.status = "pending"
    db.commit()
    _init_progress(job.id)
    _enqueue_or_fail(db, job, process_transaction_csv.delay, str(job.id), None)
    record_audit(db, "job.upload_completed", request=request, job_id=job.id, detail={"size": size})
    return JobUploadResponse(job_id=job.id, status=job.status)


# ---------------------------------------------------------------------- upload
@router.post("/upload", response_model=JobUploadResponse, status_code=202)
def upload_csv(
    request: Request,
    file: UploadFile = File(...),
    account_id: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    # Sync ``def`` on purpose: FastAPI runs this in a threadpool, so blocking
    # file/DB IO does not stall the event loop. Bytes stream to a temp file
    # while hashing + counting; the size limit is enforced mid-stream.
    check_rate_limit(identity_of(request), "upload", settings.RATE_LIMIT_UPLOADS_PER_MINUTE, client=redis_client)

    safe_filename = Path(file.filename or "").name or "upload.csv"
    _validate_extension_and_mime(safe_filename, file.content_type)

    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    job_id = uuid.uuid4()
    temp_name = f"{job_id}_{safe_filename}"
    temp_path = os.path.join(settings.UPLOAD_DIR, temp_name)

    hasher = hashlib.sha256()
    total_bytes = 0
    max_bytes = _max_upload_bytes()
    try:
        with open(temp_path, "wb") as out:
            while chunk := file.file.read(1024 * 1024):
                total_bytes += len(chunk)
                hasher.update(chunk)
                if total_bytes > max_bytes:
                    out.close()
                    os.remove(temp_path)
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large. Maximum allowed size is {settings.MAX_UPLOAD_SIZE_MB} MB.",
                    )
                out.write(chunk)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to save uploaded file: {e}")
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail=f"Failed to save upload file: {e}")

    if total_bytes == 0:
        os.remove(temp_path)
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    file_hash = hasher.hexdigest()
    storage_key = None
    storage = None
    try:
        storage = storage_service.get_storage()
    except Exception:
        storage = None

    # Idempotent upload: same bytes + same owner returns the existing job
    # (and requeues it if it previously failed).
    if settings.IDEMPOTENT_UPLOADS:
        scope = db.query(Job).filter(Job.file_hash == file_hash)
        scope = scope.filter(Job.user_id == current_user.id) if current_user else scope.filter(Job.user_id.is_(None))
        existing = scope.order_by(desc(Job.created_at)).first()
        if existing:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            record_audit(db, "job.duplicate_upload", request=request, job_id=existing.id, detail={"file_hash": file_hash[:12]})
            if existing.status == "failed":
                reset_job_for_reingest(db, existing)
                _init_progress(existing.id)
                _enqueue_or_fail(db, existing, process_transaction_csv.delay, str(existing.id), existing.file_path)
                return JSONResponse(status_code=202, content=JobUploadResponse(job_id=existing.id, status=existing.status).model_dump(mode="json"))
            return JSONResponse(status_code=200, content=JobUploadResponse(job_id=existing.id, status=existing.status).model_dump(mode="json"))

    file_path_value = temp_path
    if storage is not None and getattr(storage, "backend", None) == "s3":
        storage_key = storage_service.make_storage_key(str(job_id), safe_filename)
        try:
            storage.upload_file(temp_path, storage_key)
        except Exception as e:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise HTTPException(status_code=500, detail=f"Failed to store upload: {e}")
        try:
            os.remove(temp_path)
        except OSError:
            pass
        file_path_value = None
    elif storage is not None:
        storage_key = storage_service.make_storage_key(str(job_id), safe_filename)

    db_job = Job(
        id=job_id,
        user_id=current_user.id if current_user else None,
        filename=safe_filename,
        status="pending",
        file_hash=file_hash,
        file_path=file_path_value,
        storage_key=storage_key,
        default_account_id=(account_id.strip() or None) if account_id else None,
    )
    db.add(db_job)
    db.commit()
    db.refresh(db_job)

    accepted_status = db_job.status  # capture before enqueue/audit commits expire the instance
    _init_progress(job_id)
    _enqueue_or_fail(db, db_job, process_transaction_csv.delay, str(job_id), file_path_value)
    record_audit(
        db, "job.created", request=request, job_id=job_id,
        detail={"filename": safe_filename, "size_bytes": total_bytes, "file_hash_prefix": file_hash[:12], "account_id": account_id},
    )
    return JobUploadResponse(job_id=job_id, status=accepted_status)


# ---------------------------------------------------------------------- status
def _progress_payload(job: Job) -> JobProgress:
    stage = "pending"
    completed = 0
    total = 0
    try:
        raw = redis_client.get(f"job:{job.id}:progress")
        if raw:
            data = json.loads(raw)
            stage = data.get("stage", stage)
            completed = int(data.get("completed", 0))
            total = int(data.get("total", 0))
        elif job.status == "completed":
            stage, completed, total = "completed", job.row_count_clean or 0, job.row_count_clean or 0
        elif job.status == "failed":
            stage = "failed"
        elif job.status == "processing":
            stage = "processing"
    except Exception as e:
        logger.error(f"Failed to fetch progress from Redis: {e}")
        if job.status == "completed":
            stage, completed, total = "completed", job.row_count_clean or 0, job.row_count_clean or 0
    percent = round(100 * completed / total, 1) if total else (100.0 if job.status == "completed" else 0.0)
    return JobProgress(stage=stage, completed=completed, total=total, percent=percent)


def _status_payload(db: Session, job: Job) -> dict:
    progress = _progress_payload(job)
    return {
        "status": job.status,
        "filename": job.filename,
        "created_at": job.created_at,
        "processing_started_at": job.processing_started_at,
        "completed_at": job.completed_at,
        "progress": progress.model_dump(),
        "error_message": job.error_message,
        "current_stage": job.stage,
        "row_count_rejected": job.row_count_rejected or 0,
    }


@router.get("/{job_id}/status", response_model=JobStatusResponse)
def get_job_status(
    job_id: UUID,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    job = get_owned_job(db, job_id, current_user)
    return JobStatusResponse(**_status_payload(db, job))


@router.get("/{job_id}/events")
def get_job_events(
    job_id: UUID,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    """SSE progress stream: `event: status` updates, terminal `event: done`.

    Works with fetch-streaming (Authorization header) and browser
    EventSource (``?access_token=`` handled by get_current_user).
    """
    get_owned_job(db, job_id, current_user)  # 404s for unknown/unowned jobs

    def generate():
        deadline = time.time() + settings.SSE_TIMEOUT_SECONDS
        last_payload = None
        while True:
            # Reuse the request session (dependency stays open while streaming);
            # expire_all forces a fresh read of worker-committed changes.
            db.expire_all()
            current = db.query(Job).filter(Job.id == job_id).first()
            if current is None:
                yield "event: done\ndata: {\"status\": \"deleted\"}\n\n"
                return
            payload = _status_payload(db, current)
            serialized = json.dumps(payload, default=str)
            if serialized != last_payload:
                yield f"event: status\ndata: {serialized}\n\n"
                last_payload = serialized
            else:
                yield ": keepalive\n\n"
            if payload["status"] in ("completed", "failed"):
                yield f"event: done\ndata: {serialized}\n\n"
                return
            if time.time() >= deadline:
                yield "event: timeout\ndata: {\"status\": \"timeout\"}\n\n"
                return
            time.sleep(max(0.05, settings.SSE_POLL_INTERVAL_SECONDS))

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------- results
def _decimal_or_zero(value) -> Decimal:
    return Decimal(str(value)) if value is not None else Decimal("0")


@router.get("/{job_id}/results", response_model=JobResultsResponse)
def get_job_results(
    job_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    limit: Optional[int] = Query(None, ge=1, le=10000, description="Max cleaned transactions to return (default: all)"),
    offset: int = Query(0, ge=0, description="Transactions to skip (default: 0)"),
    current_user: Optional[User] = Depends(get_current_user),
):
    job = get_owned_job(db, job_id, current_user)
    _require_completed(job)

    # SQL-side aggregates over SUCCESS rows (spend semantics).
    success_filter = [
        Transaction.job_id == job_id,
        Transaction.status == "SUCCESS",
    ]
    success_count = db.query(func.count(Transaction.id)).filter(*success_filter).scalar() or 0

    category_breakdown = {
        str(cat): _decimal_or_zero(total)
        for cat, total in db.query(Transaction.category, func.sum(Transaction.amount))
        .filter(*success_filter).group_by(Transaction.category).all()
    }
    currency_totals: dict[str, Decimal] = {"INR": Decimal("0.00"), "USD": Decimal("0.00")}
    for currency, total in db.query(Transaction.currency, func.sum(Transaction.amount)).filter(*success_filter).group_by(Transaction.currency).all():
        if currency:
            currency_totals[str(currency)] = _decimal_or_zero(total)

    breakdown_map: dict[str, dict] = {}
    for status, currency, count, total in (
        db.query(Transaction.status, Transaction.currency, func.count(Transaction.id), func.sum(Transaction.amount))
        .filter(Transaction.job_id == job_id)
        .group_by(Transaction.status, Transaction.currency)
        .all()
    ):
        key = str(status or "UNKNOWN")
        entry = breakdown_map.setdefault(key, {"status": key, "count": 0, "total_inr": Decimal("0"), "total_usd": Decimal("0")})
        entry["count"] += int(count or 0)
        if currency == "INR":
            entry["total_inr"] += _decimal_or_zero(total)
        elif currency == "USD":
            entry["total_usd"] += _decimal_or_zero(total)
    status_breakdown = [
        StatusBreakdownItem(status=entry["status"], count=entry["count"], total_inr=entry["total_inr"], total_usd=entry["total_usd"])
        for entry in (breakdown_map[k] for k in sorted(breakdown_map))
    ]

    rates = get_fx_rates()
    fx_info = FxInfo(
        base_currency=settings.BASE_CURRENCY,
        usd_inr_rate=rates.usd_inr,
        total_spend_base=convert_to_base(currency_totals, rates),
        source=rates.source,
    )

    page_query = (
        db.query(Transaction)
        .filter(Transaction.job_id == job_id)
        .order_by(Transaction.date, Transaction.txn_id, Transaction.id)
        .offset(offset)
    )
    if limit is not None:
        page_query = page_query.limit(limit)
    transactions = page_query.all()
    anomalies = (
        db.query(Transaction)
        .filter(Transaction.job_id == job_id, Transaction.is_anomaly.is_(True))
        .order_by(Transaction.date, Transaction.txn_id, Transaction.id)
        .all()
    )

    summary_record = db.query(JobSummary).filter(JobSummary.job_id == job_id).first()
    summary_response = None
    if summary_record:
        summary_response = JobSummaryBase(
            total_spend_inr=summary_record.total_spend_inr,
            total_spend_usd=summary_record.total_spend_usd,
            top_merchants_json=summary_record.top_merchants_json,
            anomaly_count=summary_record.anomaly_count,
            narrative=summary_record.narrative,
            risk_level=summary_record.risk_level,
        )

    record_audit(db, "job.results_viewed", request=request, job_id=job_id)
    return JobResultsResponse(
        cleaned_transactions=[TransactionResponse.model_validate(t) for t in transactions],
        anomalies=[TransactionResponse.model_validate(a) for a in anomalies],
        category_breakdown=category_breakdown,
        currency_totals=currency_totals,
        summary=summary_response,
        row_count_rejected=job.row_count_rejected or 0,
        success_count=int(success_count),
        status_breakdown=status_breakdown,
        fx=fx_info,
    )


# ------------------------------------------------------------------ rejected/audit
@router.get("/{job_id}/rejected", response_model=List[RejectedRowResponse])
def list_rejected_rows(
    job_id: UUID,
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: Optional[User] = Depends(get_current_user),
):
    get_owned_job(db, job_id, current_user)
    rows = (
        db.query(RejectedRow)
        .filter(RejectedRow.job_id == job_id)
        .order_by(RejectedRow.row_index)
        .offset(offset).limit(limit).all()
    )
    return [RejectedRowResponse.model_validate(r) for r in rows]


@router.get("/{job_id}/audit", response_model=List[AuditLogResponse])
def list_job_audit(
    job_id: UUID,
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: Optional[User] = Depends(get_current_user),
):
    get_owned_job(db, job_id, current_user)
    rows = (
        db.query(AuditLog)
        .filter(AuditLog.job_id == job_id)
        .order_by(desc(AuditLog.created_at))
        .offset(offset).limit(limit).all()
    )
    return [AuditLogResponse.model_validate(r) for r in rows]


# ---------------------------------------------------------------------- exports
def _export_rows(db: Session, job_id: UUID):
    return db.query(Transaction).filter(Transaction.job_id == job_id).order_by(Transaction.date, Transaction.txn_id).all()


def _txn_row_values(t) -> list:
    return [
        t.txn_id, t.date.isoformat() if t.date else "", t.raw_date, t.merchant, t.amount, t.raw_amount,
        t.currency, t.status, t.category, t.account_id, t.notes,
        t.is_anomaly, t.anomaly_reason, t.llm_category, t.llm_failed,
    ]


_EXPORT_HEADER = [
    "txn_id", "date", "raw_date", "merchant", "amount", "raw_amount",
    "currency", "status", "category", "account_id", "notes",
    "is_anomaly", "anomaly_reason", "llm_category", "llm_failed",
]


@router.get("/{job_id}/results.csv")
def export_job_results_csv(
    job_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    job = get_owned_job(db, job_id, current_user)
    _require_completed(job)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(_EXPORT_HEADER)
    for t in _export_rows(db, job_id):
        writer.writerow(_txn_row_values(t))
    record_audit(db, "job.export_csv", request=request, job_id=job_id)
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="job-{job_id}-transactions.csv"'},
    )


@router.get("/{job_id}/results.xlsx")
def export_job_results_xlsx(
    job_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    from openpyxl import Workbook

    job = get_owned_job(db, job_id, current_user)
    _require_completed(job)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Transactions"
    sheet.append(_EXPORT_HEADER)
    for t in _export_rows(db, job_id):
        sheet.append(_txn_row_values(t))
    anomaly_sheet = workbook.create_sheet("Anomalies")
    anomaly_sheet.append(_EXPORT_HEADER)
    for t in _export_rows(db, job_id):
        if t.is_anomaly:
            anomaly_sheet.append(_txn_row_values(t))

    buffer = io.BytesIO()
    workbook.save(buffer)
    record_audit(db, "job.export_xlsx", request=request, job_id=job_id)
    return Response(
        content=buffer.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="job-{job_id}-transactions.xlsx"'},
    )


def _pdf_safe(text) -> str:
    return str(text or "").encode("latin-1", "replace").decode("latin-1")


@router.get("/{job_id}/results.pdf")
def export_job_results_pdf(
    job_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    from fpdf import FPDF

    job = get_owned_job(db, job_id, current_user)
    _require_completed(job)
    summary = db.query(JobSummary).filter(JobSummary.job_id == job_id).first()
    anomalies = db.query(Transaction).filter(Transaction.job_id == job_id, Transaction.is_anomaly.is_(True)).limit(20).all()

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("helvetica", "B", 16)
    pdf.cell(0, 10, _pdf_safe("Transaction Processing Report"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("helvetica", "", 11)
    for line in [
        f"Job ID: {job.id}",
        f"File: {job.filename}",
        f"Created: {job.created_at}",
        f"Completed: {job.completed_at}",
        f"Rows: raw={job.row_count_raw} clean={job.row_count_clean} rejected={job.row_count_rejected}",
        f"Total spend INR (successful): {summary.total_spend_inr if summary else 0}",
        f"Total spend USD (successful): {summary.total_spend_usd if summary else 0}",
        f"Anomalies: {summary.anomaly_count if summary else len(anomalies)}",
        f"Risk level: {summary.risk_level if summary else 'n/a'}",
        "",
        "Narrative:",
        _pdf_safe(summary.narrative if summary else ""),
        "",
        "Top anomalies:",
    ]:
        pdf.multi_cell(0, 7, _pdf_safe(line), new_x="LMARGIN", new_y="NEXT")
    for a in anomalies:
        pdf.multi_cell(
            0, 7, _pdf_safe(f"- {a.merchant}: {a.amount} {a.currency} — {a.anomaly_reason or ''}"),
            new_x="LMARGIN", new_y="NEXT",
        )

    record_audit(db, "job.export_pdf", request=request, job_id=job_id)
    return Response(
        content=bytes(pdf.output()),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="job-{job_id}-report.pdf"'},
    )


# ------------------------------------------------------------------------ retry
class RetryRequest(BaseModel):
    from_stage: str = "ingest"  # ingest | classification | summary


@router.post("/{job_id}/retry")
def retry_job(
    job_id: UUID,
    payload: RetryRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    job = get_owned_job(db, job_id, current_user)
    from_stage = (payload.from_stage or "ingest").strip().lower()
    if from_stage not in ("ingest", "classification", "summary"):
        raise HTTPException(status_code=400, detail="from_stage must be one of: ingest, classification, summary")

    if job.status == "processing":
        started = job.processing_started_at
        if started is not None and started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        stale = started is not None and (datetime.now(timezone.utc) - started).total_seconds() > settings.PROCESSING_TIMEOUT_SECONDS
        if not stale:
            raise HTTPException(status_code=409, detail="Job is currently processing.")
    elif job.status == "pending_upload":
        raise HTTPException(status_code=409, detail="Job upload has not completed yet.")

    if from_stage == "ingest":
        source_ok = False
        try:
            if job.storage_key:
                source_ok = storage_service.get_storage().exists(job.storage_key)
            elif job.file_path:
                source_ok = os.path.exists(job.file_path)
        except Exception:
            source_ok = False
        if not source_ok:
            raise HTTPException(status_code=409, detail="Source file is no longer available; re-upload required.")
        reset_job_for_reingest(db, job)
        _init_progress(job.id)
        _enqueue_or_fail(db, job, process_transaction_csv.delay, str(job.id), job.file_path)
    else:
        txn_count = db.query(func.count(Transaction.id)).filter(Transaction.job_id == job.id).scalar() or 0
        if not txn_count:
            raise HTTPException(status_code=409, detail="No persisted transactions to resume from; retry from ingest.")
        if from_stage == "classification":
            db.query(Transaction).filter(
                Transaction.job_id == job.id,
                (Transaction.llm_category.isnot(None)) | (Transaction.llm_failed.is_(True)),
            ).update(
                {"category": "Uncategorised", "llm_category": None, "llm_raw_response": None, "llm_failed": False},
                synchronize_session=False,
            )
            db.query(JobSummary).filter(JobSummary.job_id == job.id).delete(synchronize_session=False)
            job.llm_failed_batches = 0
            job.stage = "anomalies_detected"
            job.status = "processing"
            job.processing_started_at = datetime.now(timezone.utc)
            job.error_message = None
            job.completed_at = None
            db.commit()
            _init_progress(job.id)
            _enqueue_or_fail(db, job, resume_from_classification.delay, str(job.id))
        else:  # summary
            db.query(JobSummary).filter(JobSummary.job_id == job.id).delete(synchronize_session=False)
            job.stage = "classified"
            job.status = "processing"
            job.processing_started_at = datetime.now(timezone.utc)
            job.error_message = None
            job.completed_at = None
            db.commit()
            _init_progress(job.id)
            _enqueue_or_fail(db, job, resume_from_summary.delay, str(job.id))

    record_audit(db, "job.retry", request=request, job_id=job.id, detail={"from_stage": from_stage})
    return {"job_id": str(job.id), "status": job.status, "from_stage": from_stage}


# ------------------------------------------------------------------------ delete
@router.delete("/{job_id}", status_code=204)
def delete_job(
    job_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    job = get_owned_job(db, job_id, current_user)
    if job.status == "processing":
        started = job.processing_started_at
        if started is not None and started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        stale = started is not None and (datetime.now(timezone.utc) - started).total_seconds() > settings.PROCESSING_TIMEOUT_SECONDS
        if not stale:
            raise HTTPException(status_code=409, detail="Cannot delete a job that is currently processing.")
    filename = job.filename
    record_audit(db, "job.deleted", request=request, job_id=job.id, detail={"filename": filename})
    delete_job_everywhere(db, job, delete_source=True)
    return Response(status_code=204)


# ------------------------------------------------------------------------- list
@router.get("", response_model=List[JobListItem])
def list_jobs(
    status: Optional[str] = Query(None, description="Filter jobs by status"),
    search: Optional[str] = Query(None, description="Filter jobs whose filename contains this text"),
    limit: int = Query(50, ge=1, le=200, description="Max jobs to return"),
    offset: int = Query(0, ge=0, description="Jobs to skip"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    query = _scope_query(db, current_user)
    if status:
        query = query.filter(Job.status == status.strip().lower())
    if search:
        query = query.filter(Job.filename.ilike(f"%{search.strip()}%"))
    query = query.order_by(desc(Job.created_at)).limit(limit).offset(offset)
    jobs = query.all()
    return [
        JobListItem(
            job_id=job.id,
            filename=job.filename,
            status=job.status,
            stage=job.stage,
            row_count_raw=job.row_count_raw,
            row_count_clean=job.row_count_clean,
            row_count_rejected=job.row_count_rejected or 0,
            llm_failed_batches=job.llm_failed_batches,
            created_at=job.created_at,
            processing_started_at=job.processing_started_at,
            completed_at=job.completed_at,
        )
        for job in jobs
    ]
