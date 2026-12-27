"""100k-row ingestion load check (no DB, no LLM).

Generates a deterministic 100k-row dirty CSV, then times the pure pipeline
services (parse -> clean/quarantine -> anomalies -> metrics) with memory
tracking. Run:  uv run python scripts/load_test.py [rows]
"""

import csv
import io
import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.anomaly_detector import detect_anomalies
from app.services.cleaner import clean_records_report
from app.services.csv_parser import parse_and_validate_csv
from app.services.summary_builder import compile_job_metrics

MERCHANTS = ["Amazon", "Flipkart", "Swiggy", "Zomato", "IRCTC", "Jio Recharge", "HDFC ATM", "MakeMyTrip"]
STATUSES = ["SUCCESS"] * 7 + ["FAILED", "PENDING", "SUCCESS"]


def generate_csv(rows: int) -> io.StringIO:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["txn_id", "date", "merchant", "amount", "currency", "status", "category", "account_id", "notes"])
    for i in range(1, rows + 1):
        date = "not-a-date" if i % 100 == 0 else f"{(i % 28) + 1:02d}-{(i % 12) + 1:02d}-2024"  # 1% bad rows
        amount = f"Rs. {(i * 37) % 20000 + 10}.{(i * 13) % 100:02d}" if i % 17 == 0 else f"{(i * 37) % 20000 + 10}.{(i * 13) % 100:02d}"
        writer.writerow([
            f"TXN{i:07d}", date, MERCHANTS[i % len(MERCHANTS)], amount,
            "USD" if i % 10 == 0 else "INR", STATUSES[i % len(STATUSES)],
            "" if i % 6 == 0 else "Shopping", f"ACC{(i % 50) + 1:03d}", "",
        ])
    out.seek(0)
    return out


def main() -> None:
    rows = int(sys.argv[1]) if len(sys.argv) > 1 else 100_000
    path = Path("/tmp/load_test_transactions.csv")
    content = generate_csv(rows).getvalue()
    path.write_text(content, encoding="utf-8")
    print(f"generated {rows} rows -> {path} ({len(content) / 1e6:.1f} MB)")

    tracemalloc.start()
    started = time.perf_counter()
    raw = parse_and_validate_csv(str(path))
    t_parse = time.perf_counter() - started

    started = time.perf_counter()
    outcome = clean_records_report(raw)
    t_clean = time.perf_counter() - started

    started = time.perf_counter()
    detect_anomalies(outcome.cleaned)
    t_anomaly = time.perf_counter() - started

    started = time.perf_counter()
    metrics = compile_job_metrics(outcome.cleaned)
    t_metrics = time.perf_counter() - started

    _, peak = tracemalloc.get_traced_memory()
    total = t_parse + t_clean + t_anomaly + t_metrics
    print(f"parse:    {t_parse:.2f}s")
    print(f"clean:    {t_clean:.2f}s (cleaned={len(outcome.cleaned)} rejected={len(outcome.rejected)} duplicates_removed={outcome.duplicates_removed})")
    print(f"anomaly:  {t_anomaly:.2f}s (anomalies={metrics['anomaly_count']})")
    print(f"metrics:  {t_metrics:.2f}s (success={metrics['success_count']} spend_inr={metrics['total_spend_inr']} spend_usd={metrics['total_spend_usd']})")
    print(f"TOTAL:    {total:.2f}s for {rows} rows | peak python memory {peak / 1e6:.0f} MB")
    assert len(raw) == rows
    assert len(outcome.rejected) == rows // 100
    assert total < 120, "pipeline unexpectedly slow"


if __name__ == "__main__":
    main()
