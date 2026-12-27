import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List

from app.core.config import settings
from app.core.enums import TransactionStatus

DATE_FORMATS = [
    "%Y-%m-%d",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%d-%m-%Y",
    "%d-%m-%Y %H:%M:%S",
    "%Y/%m/%d",
    "%d/%m/%Y",
    "%d/%m/%Y %H:%M:%S",
    "%Y%m%d",
    "%d%m%Y",
    # US-style last: only reachable when the day-first parse above fails
    # (e.g. 12/31/2024), so ambiguous DD/MM dates are never misread.
    "%m/%d/%Y",
]

# Lower-cased raw status -> canonical status stored on the record.
STATUS_MAP = {
    "success": TransactionStatus.SUCCESS, "succeeded": TransactionStatus.SUCCESS,
    "successful": TransactionStatus.SUCCESS, "completed": TransactionStatus.SUCCESS,
    "complete": TransactionStatus.SUCCESS, "paid": TransactionStatus.SUCCESS,
    "credited": TransactionStatus.SUCCESS, "credit": TransactionStatus.SUCCESS,
    "failed": TransactionStatus.FAILED, "failure": TransactionStatus.FAILED,
    "declined": TransactionStatus.FAILED, "rejected": TransactionStatus.FAILED,
    "debited": TransactionStatus.FAILED, "debit": TransactionStatus.FAILED,
    "pending": TransactionStatus.PENDING, "processing": TransactionStatus.PENDING,
    "initiated": TransactionStatus.PENDING, "in progress": TransactionStatus.PENDING,
}

CURRENCY_TOKEN_MAP = {
    "RS": "INR", "RS.": "INR", "₹": "INR", "INR": "INR", "RUPEES": "INR",
    "$": "USD", "US$": "USD", "USD": "USD", "DOLLARS": "USD",
    "€": "EUR", "EUR": "EUR",
}


class CleaningError(Exception):
    pass


@dataclass
class RejectedRecord:
    row_index: int  # 1-based data row number in the source file
    record: Dict[str, Any]
    reason: str


@dataclass
class CleaningOutcome:
    """Result of cleaning a batch: good rows plus quarantined rows.

    A single dirty row must not fail a 10k-row job (the old behaviour), so
    rejected rows come back with their reason and source row number for
    persistence in the data-quality report instead of raising.
    """
    cleaned: List[Dict[str, Any]] = field(default_factory=list)
    rejected: List[RejectedRecord] = field(default_factory=list)
    duplicates_removed: int = 0


def normalize_status(raw_status: str) -> str:
    key = str(raw_status or "").strip().lower()
    mapped = STATUS_MAP.get(key)
    if mapped is not None:
        return mapped.value
    cleaned = str(raw_status or "").strip().upper()
    return cleaned if cleaned in {s.value for s in TransactionStatus} else TransactionStatus.UNKNOWN.value


def normalize_currency(raw_currency: str, raw_amount: str = "") -> str:
    cleaned = str(raw_currency or "").strip().upper()
    if cleaned in CURRENCY_TOKEN_MAP:
        return CURRENCY_TOKEN_MAP[cleaned]
    if cleaned:
        return cleaned
    # Currency column empty: infer from a symbol in the raw amount, else the
    # configured house default (INR for this pipeline).
    amount_str = str(raw_amount or "")
    if "$" in amount_str or "USD" in amount_str.upper():
        return "USD"
    return settings.DEFAULT_CURRENCY


def clean_amount(amount_str: str) -> Decimal:
    if amount_str is None or str(amount_str).strip() == "":
        raise CleaningError("Amount is missing or empty")

    cleaned = str(amount_str).strip()

    # Accounting format: (1,234.00) means -1234.00 in bank exports.
    is_negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        is_negative = True
        cleaned = cleaned[1:-1].strip()

    cleaned = cleaned.replace(",", "").replace(" ", "")
    # Strip currency symbols/codes wherever they appear ($, ₹, Rs., INR, USD…)
    cleaned = re.sub(r"(?i)\$|₹|€|rs\.?|inr|usd|eur", "", cleaned).strip()

    match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not match:
        raise CleaningError(f"Could not extract numeric amount from: {amount_str}")

    try:
        value = Decimal(match.group(0))
    except InvalidOperation:
        raise CleaningError(f"Invalid decimal format: {amount_str}")
    return -abs(value) if is_negative else value


def _candidate_date_formats(cleaned: str) -> List[str]:
    """Order likely formats by shape so the common case parses first-try.

    strptime trial-and-error over all formats dominated cleaning time in the
    100k-row load test (~14s); shape dispatch keeps semantics identical
    (ambiguous DD/MM vs MM/DD still resolves day-first) while trying the
    right format first for the overwhelmingly common shapes.
    """
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ].*)?", cleaned):
        return ["%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"]
    if re.fullmatch(r"\d{2}-\d{2}-\d{4}( .*)?", cleaned):
        return ["%d-%m-%Y", "%d-%m-%Y %H:%M:%S"]
    if re.fullmatch(r"\d{4}/\d{2}/\d{2}", cleaned):
        return ["%Y/%m/%d"]
    if re.fullmatch(r"\d{2}/\d{2}/\d{4}( .*)?", cleaned):
        return ["%d/%m/%Y", "%d/%m/%Y %H:%M:%S", "%m/%d/%Y"]
    if re.fullmatch(r"\d{8}", cleaned):
        return ["%Y%m%d", "%d%m%Y"]
    return DATE_FORMATS


def clean_date(date_str: str) -> str:
    if not date_str:
        raise CleaningError("Date is missing or empty")

    cleaned = str(date_str).strip()

    for fmt in _candidate_date_formats(cleaned):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue

    # Fall back to the full list for shapes the dispatcher did not recognize.
    if _candidate_date_formats(cleaned) is not DATE_FORMATS:
        for fmt in DATE_FORMATS:
            try:
                dt = datetime.strptime(cleaned, fmt)
                return dt.strftime("%Y-%m-%d")
            except ValueError:
                continue

    raise CleaningError(f"Unable to parse date '{date_str}' with supported formats")


def _exact_key(rec: Dict[str, Any]) -> tuple:
    return (
        rec["txn_id"], rec["date"], rec["merchant"], rec["amount"],
        rec["currency"], rec["status"], rec["category"], rec["account_id"], rec["notes"],
    )


def _txn_key(rec: Dict[str, Any]) -> tuple | None:
    """Second dedupe pass key: same transaction id + amount + day is the same
    transaction even when a re-export formats the amount/date differently or
    the merchant text drifted. txn_id is supposed to be unique per bank."""
    if not rec["txn_id"]:
        return None
    return (rec["txn_id"], rec["amount"], rec["date"])


def clean_records_report(raw_records: List[Dict[str, Any]], default_account_id: str | None = None) -> CleaningOutcome:
    """Clean a batch, quarantining bad rows instead of failing the batch.

    Cleaning happens before dedupe so amount/date formatting differences do
    not hide duplicates; duplicates are dropped (counted, not rejected).
    """
    outcome = CleaningOutcome()
    seen_exact: set = set()
    seen_txn: set = set()

    for row_index, r in enumerate(raw_records, start=1):
        try:
            cleaned_rec = {
                "txn_id": str(r.get("txn_id", "")).strip() or None,
                "raw_date": str(r.get("date", "")),
                "date": clean_date(r.get("date")),
                "merchant": str(r.get("merchant", "")).strip(),
                "raw_amount": str(r.get("amount", "")),
                "amount": clean_amount(r.get("amount")),
                "currency": normalize_currency(r.get("currency", ""), r.get("amount", "")),
                "status": normalize_status(r.get("status", "")),
                "category": str(r.get("category", "")).strip() or "Uncategorised",
                "account_id": str(r.get("account_id", "")).strip() or default_account_id or settings.DEFAULT_ACCOUNT_ID,
                "notes": str(r.get("notes", "")).strip() or None,
            }
        except CleaningError as e:
            outcome.rejected.append(RejectedRecord(row_index=row_index, record=dict(r), reason=str(e)))
            continue

        exact_key = _exact_key(cleaned_rec)
        txn_key = _txn_key(cleaned_rec)
        if exact_key in seen_exact or (txn_key is not None and txn_key in seen_txn):
            outcome.duplicates_removed += 1
            continue
        seen_exact.add(exact_key)
        if txn_key is not None:
            seen_txn.add(txn_key)
        outcome.cleaned.append(cleaned_rec)

    return outcome


def clean_records(raw_records: List[Dict[str, Any]], default_account_id: str | None = None) -> List[Dict[str, Any]]:
    """Backward-compatible wrapper: cleaned rows only.

    Prefer :func:`clean_records_report` in the worker so rejected rows are
    counted, persisted and logged instead of silently dropped.
    """
    return clean_records_report(raw_records, default_account_id=default_account_id).cleaned
