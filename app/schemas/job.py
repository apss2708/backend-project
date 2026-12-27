from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.schemas.summary import JobSummaryBase
from app.schemas.transaction import TransactionResponse


class JobUploadResponse(BaseModel):
    job_id: UUID
    status: str


class JobProgress(BaseModel):
    stage: str
    completed: int
    total: int
    percent: float = 0.0


class JobStatusResponse(BaseModel):
    status: str
    filename: str
    created_at: datetime
    processing_started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    progress: JobProgress
    error_message: Optional[str] = None
    current_stage: Optional[str] = None
    row_count_rejected: int = 0


class StatusBreakdownItem(BaseModel):
    status: str
    count: int
    total_inr: Decimal
    total_usd: Decimal


class FxInfo(BaseModel):
    base_currency: str
    usd_inr_rate: Optional[Decimal] = None  # INR per 1 USD
    total_spend_base: Optional[Decimal] = None  # SUCCESS spend converted to base currency
    source: str = "fallback"  # live | cache | fallback | static


class JobResultsResponse(BaseModel):
    cleaned_transactions: List[TransactionResponse]
    anomalies: List[TransactionResponse]
    # Aggregates below count SUCCESS transactions only (spend semantics).
    category_breakdown: Dict[str, Decimal]
    currency_totals: Dict[str, Decimal]
    summary: Optional[JobSummaryBase] = None
    row_count_rejected: int = 0
    success_count: int = 0
    status_breakdown: List[StatusBreakdownItem] = []
    fx: Optional[FxInfo] = None


class JobListItem(BaseModel):
    job_id: UUID
    filename: str
    status: str
    stage: Optional[str] = None
    row_count_raw: Optional[int] = None
    row_count_clean: Optional[int] = None
    row_count_rejected: int = 0
    llm_failed_batches: int = 0
    created_at: datetime
    processing_started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


class RejectedRowResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    job_id: UUID
    row_index: int
    raw_data: Optional[Dict] = None
    reason: str
    created_at: Optional[datetime] = None


class AuditLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: Optional[UUID] = None
    job_id: Optional[UUID] = None
    action: str
    ip: Optional[str] = None
    created_at: Optional[datetime] = None
