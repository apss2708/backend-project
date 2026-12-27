from collections import Counter
from decimal import Decimal
from typing import Any, Dict, List


def compile_job_metrics(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate job metrics.

    Spend semantics (deliberate): only SUCCESS transactions count as spend.
    FAILED/PENDING rows are attempts, not money moved, and counting them
    previously inflated reported spend by ~25% on the sample dataset.
    Negative SUCCESS amounts (refunds/credits) net against spend, which is
    the standard "net spend" reading.
    """
    total_count = len(records)
    successful = [r for r in records if r.get("status") == "SUCCESS"]

    currency_totals: Dict[str, Decimal] = {}
    for r in successful:
        curr = r["currency"]
        currency_totals[curr] = currency_totals.get(curr, Decimal("0")) + r["amount"]

    category_breakdown: Dict[str, Decimal] = {}
    for r in successful:
        cat = r["category"]
        category_breakdown[cat] = category_breakdown.get(cat, Decimal("0")) + r["amount"]

    # Top 3 merchants by successful transaction count
    merchant_counts = Counter(r["merchant"] for r in successful)
    top_merchants = [m for m, _ in merchant_counts.most_common(3)]

    # Anomaly count & details (all statuses: failed attempts still matter)
    anomalies = [r for r in records if r["is_anomaly"]]
    anomaly_count = len(anomalies)

    anomaly_details = []
    for a in anomalies[:5]:  # Limit to top 5 anomalies in context to prevent token overflows
        anomaly_details.append(
            f"Merchant: {a['merchant']}, Amount: {a['amount']} {a['currency']}, Reason: {a['anomaly_reason']}"
        )

    # Per-status subtotals (SUCCESS / FAILED / PENDING / UNKNOWN) so users can
    # reconcile what was excluded from spend and why.
    status_map: Dict[str, Dict[str, Any]] = {}
    for r in records:
        entry = status_map.setdefault(
            str(r.get("status") or "UNKNOWN"),
            {"status": str(r.get("status") or "UNKNOWN"), "count": 0, "total_inr": Decimal("0"), "total_usd": Decimal("0")},
        )
        entry["count"] += 1
        if r["currency"] == "INR":
            entry["total_inr"] += r["amount"]
        elif r["currency"] == "USD":
            entry["total_usd"] += r["amount"]

    return {
        "total_count": total_count,
        "clean_count": total_count,
        "success_count": len(successful),
        "status_breakdown": [status_map[k] for k in sorted(status_map)],
        "total_spend_inr": currency_totals.get("INR", Decimal("0")),
        "total_spend_usd": currency_totals.get("USD", Decimal("0")),
        "currency_totals": currency_totals,
        "category_spend": {cat: float(val) for cat, val in category_breakdown.items()},
        "category_breakdown": category_breakdown,
        "top_merchants": top_merchants,
        "anomaly_count": anomaly_count,
        "anomaly_details": "; ".join(anomaly_details) if anomaly_details else "None"
    }
