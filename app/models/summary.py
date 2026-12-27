import uuid

from sqlalchemy import JSON, CheckConstraint, Column, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.database import Base
from app.core.enums import RiskLevel

_RISK_VALUES = ", ".join(f"'{r.value}'" for r in RiskLevel)


class JobSummary(Base):
    __tablename__ = "job_summaries"
    __table_args__ = (
        CheckConstraint(f"risk_level IN ({_RISK_VALUES})", name="ck_job_summaries_risk_level"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="CASCADE"), unique=True, nullable=False, index=True)
    total_spend_inr = Column(Numeric(18, 2), default=0.00, nullable=False)
    total_spend_usd = Column(Numeric(18, 2), default=0.00, nullable=False)
    top_merchants_json = Column(JSON().with_variant(JSONB, "postgresql"), default=list, nullable=False)  # Top merchants (JSONB on Postgres)
    anomaly_count = Column(Integer, default=0, nullable=False)
    narrative = Column(Text, nullable=True)
    risk_level = Column(String(50), default=RiskLevel.LOW.value, nullable=False)  # low, medium, high
