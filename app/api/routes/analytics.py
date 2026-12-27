"""Cross-job analytics: overview, per-account history, merchant drill-down.

All queries are scoped to the caller's jobs when authenticated (service-key
and dev modes are unscoped, matching /jobs behaviour).
"""

import statistics
from collections import Counter, defaultdict
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.job import Job
from app.models.transaction import Transaction
from app.models.user import User

router = APIRouter(prefix="/analytics", tags=["Analytics"], dependencies=[Depends(get_current_user)])


def _scoped_job_ids(db: Session, current_user: Optional[User]) -> list:
    query = db.query(Job.id)
    if current_user is not None:
        query = query.filter(Job.user_id == current_user.id)
    return [row[0] for row in query.all()]


def _month_expr(db: Session):
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        return func.to_char(Transaction.date, "YYYY-MM")
    return func.strftime("%Y-%m", Transaction.date)


def _dec(value) -> Decimal:
    return Decimal(str(value)) if value is not None else Decimal("0")


@router.get("/overview")
def overview(db: Session = Depends(get_db), current_user: Optional[User] = Depends(get_current_user)):
    job_ids = _scoped_job_ids(db, current_user)
    if not job_ids:
        return {"jobs_by_status": {}, "spend_by_currency": {}, "monthly_success_spend": [], "top_categories": []}

    jobs_by_status = {
        str(status): int(count)
        for status, count in db.query(Job.status, func.count(Job.id))
        .filter(Job.id.in_(job_ids)).group_by(Job.status).all()
    }
    spend_by_currency = {
        str(currency): str(_dec(total))
        for currency, total in db.query(Transaction.currency, func.sum(Transaction.amount))
        .filter(Transaction.job_id.in_(job_ids), Transaction.status == "SUCCESS")
        .group_by(Transaction.currency).all() if currency
    }
    month = _month_expr(db)
    monthly = [
        {"month": str(m), "currency": str(c), "total": str(_dec(total)), "transactions": int(count)}
        for m, c, total, count in db.query(month, Transaction.currency, func.sum(Transaction.amount), func.count(Transaction.id))
        .filter(Transaction.job_id.in_(job_ids), Transaction.status == "SUCCESS", Transaction.date.isnot(None))
        .group_by(month, Transaction.currency)
        .order_by(month)
        .all() if m
    ]
    top_categories = [
        {"category": str(cat), "total": str(_dec(total))}
        for cat, total in db.query(Transaction.category, func.sum(Transaction.amount))
        .filter(Transaction.job_id.in_(job_ids), Transaction.status == "SUCCESS")
        .group_by(Transaction.category)
        .order_by(func.sum(Transaction.amount).desc())
        .limit(10).all() if cat
    ]
    return {
        "jobs_by_status": jobs_by_status,
        "spend_by_currency": spend_by_currency,
        "monthly_success_spend": monthly,
        "top_categories": top_categories,
    }


@router.get("/accounts/{account_id}")
def account_history(
    account_id: str,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    job_ids = _scoped_job_ids(db, current_user)
    if not job_ids:
        raise HTTPException(status_code=404, detail="Account not found")
    rows = (
        db.query(Transaction)
        .filter(Transaction.job_id.in_(job_ids), Transaction.account_id == account_id)
        .order_by(Transaction.date, Transaction.txn_id)
        .all()
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Account not found")

    by_currency: dict = {}
    monthly: dict = defaultdict(lambda: defaultdict(Decimal))
    merchant_counts: Counter = Counter()
    anomaly_count = 0
    amounts_by_currency: dict[str, list] = defaultdict(list)
    job_ids_seen = set()

    for r in rows:
        job_ids_seen.add(str(r.job_id))
        if r.is_anomaly:
            anomaly_count += 1
        bucket = by_currency.setdefault(
            r.currency or "UNKNOWN",
            {"currency": r.currency or "UNKNOWN", "transactions": 0, "success_transactions": 0, "total_success": Decimal("0")},
        )
        bucket["transactions"] += 1
        if r.status == "SUCCESS":
            bucket["success_transactions"] += 1
            bucket["total_success"] += _dec(r.amount)
            amounts_by_currency[r.currency or "UNKNOWN"].append(_dec(r.amount))
            merchant_counts[r.merchant or ""] += 1
            if r.date is not None:
                monthly[r.date.strftime("%Y-%m")][r.currency or "UNKNOWN"] += _dec(r.amount)

    rolling_medians = {
        currency: str(statistics.median(amounts)) if amounts else "0"
        for currency, amounts in amounts_by_currency.items()
    }
    return {
        "account_id": account_id,
        "jobs": len(job_ids_seen),
        "transactions": len(rows),
        "anomalies": anomaly_count,
        "anomaly_rate": (anomaly_count / len(rows)) if rows else 0.0,
        "by_currency": [
            {**b, "total_success": str(b["total_success"])} for b in by_currency.values()
        ],
        "rolling_median_success_amount": rolling_medians,
        "monthly_success_spend": [
            {"month": month, "by_currency": {cur: str(total) for cur, total in monthly[month].items()}}
            for month in sorted(monthly)
        ],
        "top_merchants": [{"merchant": m, "transactions": c} for m, c in merchant_counts.most_common(10)],
    }


@router.get("/merchants")
def merchant_drilldown(
    merchant: str = Query(..., description="Merchant name to drill into"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
):
    job_ids = _scoped_job_ids(db, current_user)
    if not job_ids:
        return {"merchant": merchant, "transactions": 0, "by_category": [], "monthly": []}
    rows = (
        db.query(Transaction)
        .filter(Transaction.job_id.in_(job_ids), Transaction.merchant == merchant)
        .order_by(Transaction.date, Transaction.txn_id)
        .all()
    )
    by_category: dict = defaultdict(lambda: {"count": 0, "total_success": Decimal("0")})
    monthly: dict = defaultdict(Decimal)
    anomalies = 0
    for r in rows:
        if r.is_anomaly:
            anomalies += 1
        entry = by_category[r.category or "Uncategorised"]
        entry["count"] += 1
        if r.status == "SUCCESS":
            entry["total_success"] += _dec(r.amount)
            if r.date is not None:
                monthly[r.date.strftime("%Y-%m")] += _dec(r.amount)
    return {
        "merchant": merchant,
        "transactions": len(rows),
        "anomalies": anomalies,
        "by_category": [
            {"category": cat, "count": v["count"], "total_success": str(v["total_success"])}
            for cat, v in sorted(by_category.items())
        ],
        "monthly_success_spend": [
            {"month": month, "total": str(monthly[month])} for month in sorted(monthly)
        ],
    }
