import uuid

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.core.database import Base
from app.core.enums import JobStatus

_JOB_STATUS_VALUES = ", ".join(f"'{s.value}'" for s in JobStatus)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(f"status IN ({_JOB_STATUS_VALUES})", name="ck_jobs_status"),
        Index("ix_jobs_user_created", "user_id", "created_at"),
        Index("ix_jobs_file_hash_user", "file_hash", "user_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    filename = Column(String(255), nullable=False)
    status = Column(String(50), default=JobStatus.PENDING.value, nullable=False, index=True)
    # Pipeline stage marker for replayable stage tasks:
    # ingested -> anomalies_detected -> classified -> summarized -> completed
    stage = Column(String(50), nullable=True, index=True)
    file_hash = Column(String(64), nullable=True, index=True)  # sha256 of source bytes (idempotent upload)
    file_path = Column(String(1024), nullable=True)  # internal local path (local backend)
    storage_key = Column(String(1024), nullable=True)  # internal object key (s3 backend)
    default_account_id = Column(String(100), nullable=True)  # per-upload account override when CSV lacks one
    row_count_raw = Column(Integer, nullable=True)
    row_count_clean = Column(Integer, nullable=True)
    row_count_rejected = Column(Integer, default=0, server_default="0", nullable=False)
    llm_failed_batches = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    processing_started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    error_message = Column(Text, nullable=True)
