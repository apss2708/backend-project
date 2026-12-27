import uuid

from sqlalchemy import Boolean, CheckConstraint, Column, Date, ForeignKey, Index, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base
from app.core.enums import TransactionStatus

_TXN_STATUS_VALUES = ", ".join(f"'{s.value}'" for s in TransactionStatus)


class Transaction(Base):
    __tablename__ = "transactions"
    # Results/anomaly reads always filter by job, then anomaly/category;
    # analytics filter by account/date.
    __table_args__ = (
        CheckConstraint(f"status IN ({_TXN_STATUS_VALUES})", name="ck_transactions_status"),
        Index("ix_transactions_job_anomaly", "job_id", "is_anomaly"),
        Index("ix_transactions_job_category", "job_id", "category"),
        Index("ix_transactions_job_date", "job_id", "date"),
        Index("ix_transactions_account_date", "account_id", "date"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    txn_id = Column(String(100), nullable=True)  # txn_id in CSV can be empty/null
    raw_date = Column(String(100), nullable=True)
    date = Column(Date, nullable=True)  # Normalized calendar date (was VARCHAR)
    merchant = Column(String(255), nullable=True)
    raw_amount = Column(String(100), nullable=True)
    amount = Column(Numeric(18, 2), nullable=True)  # Decimal-safe amount (Numeric(18,2))
    currency = Column(String(10), nullable=True)
    status = Column(String(50), nullable=True)
    category = Column(String(100), nullable=True)
    account_id = Column(String(100), nullable=True, index=True)  # account_id is indexed
    notes = Column(Text, nullable=True)

    # Anomaly fields
    is_anomaly = Column(Boolean, default=False, nullable=False)
    anomaly_reason = Column(Text, nullable=True)

    # LLM category enrichment fields
    llm_category = Column(String(100), nullable=True)
    llm_raw_response = Column(Text, nullable=True)
    llm_failed = Column(Boolean, default=False, nullable=False)
