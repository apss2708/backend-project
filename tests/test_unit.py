import json
import logging
from decimal import Decimal

import pytest

from app.core.logging import JsonFormatter
from app.services.anomaly_detector import detect_anomalies
from app.services.cleaner import (
    CleaningError,
    clean_amount,
    clean_date,
    clean_records,
    clean_records_report,
)
from app.services.llm_service import extract_json, generate_narrative_summary
from app.services.summary_builder import compile_job_metrics


def test_clean_amount():
    assert clean_amount("$10882.55") == Decimal("10882.55")
    assert clean_amount("10882.55") == Decimal("10882.55")
    assert clean_amount("Rs. 5,000.00") == Decimal("5000.00")
    assert clean_amount("INR 5,000.00") == Decimal("5000.00")
    assert clean_amount("-123.45") == Decimal("-123.45")
    with pytest.raises(CleaningError):
        clean_amount("no digits")

def test_clean_date():
    assert clean_date("04-09-2024") == "2024-09-04"
    assert clean_date("2024/02/05") == "2024-02-05"
    assert clean_date("2024-07-15") == "2024-07-15"
    assert clean_date("20240205") == "2024-02-05"
    with pytest.raises(CleaningError):
        clean_date("invalid-date")

def test_clean_records_deduplication():
    raw = [
        {
            "txn_id": "TXN1000",
            "date": "23-11-2024",
            "merchant": "Amazon",
            "amount": "423.91",
            "currency": "INR",
            "status": "failed",
            "category": "",
            "account_id": "ACC004",
            "notes": ""
        },
        # Exact duplicate
        {
            "txn_id": "TXN1000",
            "date": "23-11-2024",
            "merchant": "Amazon",
            "amount": "423.91",
            "currency": "INR",
            "status": "failed",
            "category": "",
            "account_id": "ACC004",
            "notes": ""
        }
    ]
    cleaned = clean_records(raw)
    assert len(cleaned) == 1
    assert cleaned[0]["category"] == "Uncategorised"
    assert cleaned[0]["status"] == "FAILED"
    assert cleaned[0]["raw_amount"] == "423.91"
    assert cleaned[0]["raw_date"] == "23-11-2024"

def test_detect_anomalies_only_current_job():
    records = [
        {"account_id": "ACC001", "amount": Decimal("100.00"), "currency": "INR", "merchant": "Jio Recharge", "is_anomaly": False, "anomaly_reason": None},
        {"account_id": "ACC001", "amount": Decimal("150.00"), "currency": "INR", "merchant": "Jio Recharge", "is_anomaly": False, "anomaly_reason": None},
        {"account_id": "ACC001", "amount": Decimal("120.00"), "currency": "INR", "merchant": "Jio Recharge", "is_anomaly": False, "anomaly_reason": None},
        # Exceeds 3x median (median is 120.00, 3x is 360.00, so 500 should be anomalous)
        {"account_id": "ACC001", "amount": Decimal("500.00"), "currency": "INR", "merchant": "Jio Recharge", "is_anomaly": False, "anomaly_reason": None},
        # Domestic merchant USD check
        {"account_id": "ACC002", "amount": Decimal("50.00"), "currency": "USD", "merchant": "Swiggy", "is_anomaly": False, "anomaly_reason": None},
        {"account_id": "ACC002", "amount": Decimal("50.00"), "currency": "INR", "merchant": "Swiggy", "is_anomaly": False, "anomaly_reason": None}
    ]

    results = detect_anomalies(records)

    assert results[0]["is_anomaly"] is False
    assert results[3]["is_anomaly"] is True
    assert "exceeds 3x median" in results[3]["anomaly_reason"]

    assert results[4]["is_anomaly"] is True
    assert "Swiggy" in results[4]["anomaly_reason"]
    assert results[5]["is_anomaly"] is False

def test_extract_json():
    text = "Here is the response: ```json [1, 2, 3] ``` Hope this helps!"
    assert extract_json(text) == "[1, 2, 3]"


def test_clean_amount_parenthesized_negative():
    assert clean_amount("(1,234.00)") == Decimal("-1234.00")
    assert clean_amount("₹2,500") == Decimal("2500")


def test_clean_records_quarantines_bad_rows():
    raw = [
        {
            "txn_id": "TXN1", "date": "2024-02-05", "merchant": "Amazon",
            "amount": "(250.00)", "currency": "", "status": "paid",
            "category": "", "account_id": "ACC001", "notes": "",
        },
        {
            "txn_id": "TXN2", "date": "not-a-date", "merchant": "Amazon",
            "amount": "10.00", "currency": "INR", "status": "SUCCESS",
            "category": "Shopping", "account_id": "ACC001", "notes": "",
        },
    ]
    outcome = clean_records_report(raw)
    assert len(outcome.cleaned) == 1
    assert len(outcome.rejected) == 1
    assert "Unable to parse date" in outcome.rejected[0].reason
    assert outcome.rejected[0].row_index == 2
    # Status/currency/amount normalization on the surviving row
    assert outcome.cleaned[0]["status"] == "SUCCESS"
    assert outcome.cleaned[0]["currency"] == "INR"
    assert outcome.cleaned[0]["amount"] == Decimal("-250.00")
    # Backward-compatible wrapper still works and does not raise
    assert len(clean_records(raw)) == 1


def test_anomaly_median_separate_by_currency():
    records = [
        {"account_id": "ACC001", "amount": Decimal("100.00"), "currency": "INR", "merchant": "Amazon"},
        {"account_id": "ACC001", "amount": Decimal("100.00"), "currency": "INR", "merchant": "Amazon"},
        {"account_id": "ACC001", "amount": Decimal("500.00"), "currency": "INR", "merchant": "Amazon"},
        # USD median is its own group (10000): must NOT be flagged vs INR median
        {"account_id": "ACC001", "amount": Decimal("10000.00"), "currency": "USD", "merchant": "Amazon"},
    ]
    detect_anomalies(records)
    assert records[2]["is_anomaly"] is True
    assert records[3]["is_anomaly"] is False


def test_spend_counts_success_only():
    records = [
        {"status": "SUCCESS", "currency": "INR", "category": "Food", "merchant": "Swiggy", "amount": Decimal("500.00"), "is_anomaly": False, "anomaly_reason": None},
        {"status": "FAILED", "currency": "INR", "category": "Food", "merchant": "Swiggy", "amount": Decimal("9999.00"), "is_anomaly": False, "anomaly_reason": None},
        {"status": "PENDING", "currency": "USD", "category": "Travel", "merchant": "IRCTC", "amount": Decimal("42.00"), "is_anomaly": False, "anomaly_reason": None},
    ]
    metrics = compile_job_metrics(records)
    assert metrics["total_spend_inr"] == Decimal("500.00")
    assert metrics["total_spend_usd"] == Decimal("0")
    assert metrics["success_count"] == 1
    assert metrics["total_count"] == 3


def test_llm_summary_totals_come_from_metrics(monkeypatch):
    import app.services.llm_service as llm_service

    metrics = {
        "total_count": 10, "clean_count": 10, "success_count": 8,
        "total_spend_inr": Decimal("1234.50"), "total_spend_usd": Decimal("12.00"),
        "top_merchants": ["Amazon"], "anomaly_count": 2,
        "category_spend": {"Food": 100.0}, "anomaly_details": "None",
    }
    # LLM returns wildly wrong totals: they must be ignored.
    monkeypatch.setattr(llm_service.settings, "LLM_API_KEY", "test-key")
    monkeypatch.setattr(
        llm_service, "call_llm",
        lambda *a, **k: json.dumps({
            "total_spend_inr": 999999, "total_spend_usd": 999999,
            "top_merchants": ["Hallucinated"], "anomaly_count": 99,
            "narrative": "A plausible narrative.", "risk_level": "high",
        }),
    )
    result = generate_narrative_summary(metrics)
    assert result["total_spend_inr"] == Decimal("1234.50")
    assert result["total_spend_usd"] == Decimal("12.00")
    assert result["top_merchants"] == ["Amazon"]
    assert result["anomaly_count"] == 2
    assert result["narrative"] == "A plausible narrative."
    assert result["risk_level"] == "high"


def test_dedupe_by_txn_amount_date_across_formats():
    raw = [
        {
            "txn_id": "TXN77", "date": "05-02-2024", "merchant": "Amazon",
            "amount": "$100.00", "currency": "USD", "status": "SUCCESS",
            "category": "Shopping", "account_id": "ACC001", "notes": "",
        },
        {
            # Same txn_id + amount + day, different raw formatting and merchant drift.
            "txn_id": "TXN77", "date": "2024/02/05", "merchant": "AMAZON MARKETPLACE",
            "amount": "100.00", "currency": "USD", "status": "success",
            "category": "", "account_id": "ACC001", "notes": "re-export",
        },
    ]
    outcome = clean_records_report(raw)
    assert len(outcome.cleaned) == 1
    assert outcome.duplicates_removed == 1


def test_clean_records_default_account_override():
    raw = [
        {
            "txn_id": "TXN1", "date": "2024-02-05", "merchant": "Amazon",
            "amount": "10.00", "currency": "INR", "status": "SUCCESS",
            "category": "Shopping", "account_id": "", "notes": "",
        }
    ]
    outcome = clean_records_report(raw, default_account_id="HDFC-XXXX1234")
    assert outcome.cleaned[0]["account_id"] == "HDFC-XXXX1234"


def test_parser_bank_alias_debit_credit(tmp_path):
    from app.services.csv_parser import parse_and_validate_csv

    path = tmp_path / "hdfc.csv"
    path.write_text(
        "Account Statement,,,,,\n"
        "Date,Description,Ref No,Debit,Credit,Balance\n"
        "05-02-2024,SWIGGY,REF1,500.00,,9500.00\n"
        "06-02-2024,SALARY,REF2,,2000.00,11500.00\n",
        encoding="utf-8",
    )
    records = parse_and_validate_csv(str(path))
    assert len(records) == 2
    assert records[0]["merchant"] == "SWIGGY"
    assert records[0]["txn_id"] == "REF1"
    assert Decimal(records[0]["amount"]) == Decimal("-500.00")
    assert Decimal(records[1]["amount"]) == Decimal("2000.00")
    assert "balance: 9500.00" in records[0]["notes"]
    assert records[0]["account_id"] == ""  # filled later by cleaner defaults


def test_parser_xlsx(tmp_path):
    from openpyxl import Workbook

    from app.services.csv_parser import parse_and_validate_csv

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["txn_id", "date", "merchant", "amount", "currency", "status", "category", "account_id", "notes"])
    sheet.append(["TXN1", "2024-02-05", "Amazon", "99.00", "INR", "SUCCESS", "Shopping", "ACC1", "hi"])
    path = tmp_path / "book.xlsx"
    workbook.save(path)
    records = parse_and_validate_csv(str(path))
    assert records[0]["merchant"] == "Amazon"
    assert records[0]["amount"] == "99.00"


def test_fx_conversion(monkeypatch):
    import app.services.fx_rates as fx

    class FakeRedis:
        def get(self, key):
            return None

        def set(self, key, val, ex=None):
            return True

    monkeypatch.setattr(fx, "_redis_client", FakeRedis())
    monkeypatch.setattr(fx, "_memory_cache", {})
    monkeypatch.setattr(fx, "_memory_cache_at", 0.0)
    monkeypatch.setattr(fx.settings, "FX_ENABLED", True)
    monkeypatch.setattr(
        fx, "_fetch_rates_from_provider",
        lambda: {"INR": 1.0, "USD": 0.0125, "EUR": 0.011},
    )
    rates = fx.get_fx_rates()
    assert rates.source == "live"
    assert rates.usd_inr == Decimal("80")
    total = fx.convert_to_base({"INR": Decimal("1000"), "USD": Decimal("10")}, rates, base="INR")
    assert total == Decimal("1800")


def test_llm_rate_limiter_spacing(monkeypatch):
    import time as _time

    import app.services.llm_service as llm

    monkeypatch.setattr(llm.settings, "LLM_MAX_REQUESTS_PER_MINUTE", 600)  # 0.1s apart
    llm._next_llm_slot = 0.0
    start = _time.monotonic()
    llm._respect_llm_rate_limit()
    llm._respect_llm_rate_limit()
    assert _time.monotonic() - start >= 0.09


def test_category_from_settings(monkeypatch):
    import app.services.llm_service as llm

    monkeypatch.setattr(llm.settings, "CATEGORIES", "Food,CustomCat,Other")
    assert llm.normalize_category("customcat") == "CustomCat"
    assert llm.normalize_category("nope") == "Other"
    assert "CustomCat" in llm.settings.allowed_categories


def test_password_and_jwt_roundtrip(monkeypatch):
    import uuid as _uuid

    from app.core import security
    from app.models.user import User

    stored = security.hash_password("correct horse battery")
    assert security.verify_password("correct horse battery", stored)
    assert not security.verify_password("wrong", stored)

    monkeypatch.setattr(security.settings, "JWT_SECRET", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(security.settings, "OIDC_JWKS_URL", "")
    user = User(id=_uuid.uuid4(), email="jwt@example.com", password_hash=stored)
    token = security.create_access_token(user)
    payload = security._decode_token(token)
    assert payload["sub"] == str(user.id)
    assert payload["email"] == "jwt@example.com"


def test_webhook_sign_and_deliver(monkeypatch):
    import hashlib
    import hmac

    from app.services.webhooks import deliver_payload, sign_payload

    captured = {}

    class FakeResponse:
        status_code = 200

    def fake_post(url, content=None, headers=None, timeout=None):
        captured["content"] = content
        captured["headers"] = headers
        return FakeResponse()

    monkeypatch.setattr("app.services.webhooks.httpx.post", fake_post)
    ok, status_code, error = deliver_payload(
        "https://example.com/hook", "s3cret", "job.completed", {"job_id": "1"}
    )
    assert ok and status_code == 200 and error is None
    expected = hmac.new(b"s3cret", captured["content"], hashlib.sha256).hexdigest()
    assert captured["headers"]["X-Webhook-Signature"] == expected == sign_payload("s3cret", captured["content"])


def test_storage_local_roundtrip(tmp_path):
    from app.services.storage import LocalStorage, make_storage_key

    store = LocalStorage(root=str(tmp_path / "store"))
    key = make_storage_key("job-123", "statement.csv")
    src = tmp_path / "src.csv"
    src.write_text("a,b\n1,2\n", encoding="utf-8")
    store.upload_file(str(src), key)
    assert store.exists(key)
    dest = store.ensure_local_copy(key, str(tmp_path / "dest"))
    assert open(dest, encoding="utf-8").read() == "a,b\n1,2\n"
    store.delete(key)
    assert not store.exists(key)


def test_status_breakdown_in_metrics():
    records = [
        {"status": "SUCCESS", "currency": "INR", "category": "Food", "merchant": "A", "amount": Decimal("10"), "is_anomaly": False, "anomaly_reason": None},
        {"status": "FAILED", "currency": "INR", "category": "Food", "merchant": "A", "amount": Decimal("99"), "is_anomaly": False, "anomaly_reason": None},
        {"status": "FAILED", "currency": "USD", "category": "Food", "merchant": "A", "amount": Decimal("5"), "is_anomaly": False, "anomaly_reason": None},
    ]
    metrics = compile_job_metrics(records)
    breakdown = {item["status"]: item for item in metrics["status_breakdown"]}
    assert breakdown["SUCCESS"]["count"] == 1
    assert breakdown["FAILED"]["count"] == 2
    assert breakdown["FAILED"]["total_inr"] == Decimal("99")
    assert breakdown["FAILED"]["total_usd"] == Decimal("5")


def test_telemetry_disabled_by_default(monkeypatch):
    from app.core import telemetry

    monkeypatch.setattr(telemetry.settings, "SENTRY_DSN", "")
    monkeypatch.setattr(telemetry.settings, "OTEL_ENABLED", False)
    assert telemetry.init_sentry() is False
    assert telemetry.init_tracing() is False


def test_database_url_file(monkeypatch, tmp_path):
    from app.core.config import settings as app_settings

    url_file = tmp_path / "db_url.txt"
    url_file.write_text("postgresql://user:pass@db:5432/app\n", encoding="utf-8")
    monkeypatch.setattr(app_settings, "DATABASE_URL_FILE", str(url_file))
    assert app_settings.sqlalchemy_url == "postgresql+psycopg://user:pass@db:5432/app"


def test_rate_limit_blocks_over_limit():
    from fastapi import HTTPException as FastAPIHTTPException

    from app.core.rate_limit import check_rate_limit

    class FakeRedis:
        def __init__(self):
            self.store = {}

        def incr(self, key):
            self.store[key] = int(self.store.get(key, 0)) + 1
            return self.store[key]

        def expire(self, key, ttl):
            return True

    fake = FakeRedis()
    check_rate_limit("tester", "upload", 1, client=fake)
    with pytest.raises(FastAPIHTTPException) as exc:
        check_rate_limit("tester", "upload", 1, client=fake)
    assert exc.value.status_code == 429


def test_json_logging_includes_extra_fields():
    record = logging.makeLogRecord({
        "name": "app.tasks.worker", "levelno": logging.INFO, "levelname": "INFO",
        "msg": "Stage complete", "job_id": "job-123", "stage": "cleaning",
    })
    payload = json.loads(JsonFormatter().format(record))
    assert payload["message"] == "Stage complete"
    assert payload["job_id"] == "job-123"
    assert payload["stage"] == "cleaning"
