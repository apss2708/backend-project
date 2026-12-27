import statistics
from decimal import Decimal
from typing import Any, Dict, List, Set, Tuple

DOMESTIC_ONLY_MERCHANTS: Set[str] = {"swiggy", "ola", "irctc"}


def detect_anomalies(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Flag anomalies using per-(account, currency) medians for this job.

    Grouping by currency matters: pooling INR and USD amounts into one
    median makes every ordinary USD row look anomalous (and vice versa).
    All statuses are evaluated — a FAILED attempt can still be suspicious —
    but spend metrics elsewhere only count SUCCESS rows.
    """
    account_currency_amounts: Dict[Tuple[str, str], List[Decimal]] = {}
    for r in records:
        key = (r["account_id"], r["currency"])
        account_currency_amounts.setdefault(key, []).append(r["amount"])

    medians: Dict[Tuple[str, str], Decimal] = {}
    for key, amounts in account_currency_amounts.items():
        medians[key] = Decimal(str(statistics.median(amounts))) if amounts else Decimal("0")

    for r in records:
        acc_id = r["account_id"]
        currency = r["currency"]
        amount = r["amount"]
        merchant = r["merchant"]

        is_anomaly = False
        reasons = []

        # Rule 1: Exceeds 3x the same account+currency median
        median = medians.get((acc_id, currency), Decimal("0"))
        if median > 0 and amount > 3 * median:
            is_anomaly = True
            reasons.append(
                f"Amount {amount} exceeds 3x median amount ({median}) "
                f"for account {acc_id} in {currency}"
            )

        # Rule 2: USD currency for domestic-only merchants
        if currency == "USD" and merchant.lower() in DOMESTIC_ONLY_MERCHANTS:
            is_anomaly = True
            reasons.append(f"USD currency used at domestic-only merchant: {merchant}")

        r["is_anomaly"] = is_anomaly
        r["anomaly_reason"] = "; ".join(reasons) if reasons else None

    return records
