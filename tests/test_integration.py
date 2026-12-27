import io
import os
import uuid
from datetime import date as dt_date
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings as app_settings
from app.core.database import Base, get_db
from app.main import app
from app.models.job import Job
from app.tasks.worker import process_transaction_csv, resume_from_summary

# Keep tests hermetic: FX conversion uses the static fallback instead of a
# live provider call.
app_settings.FX_ENABLED = False

# Setup in-memory sqlite for integration tests
SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Auto-create tables in the test SQLite DB
Base.metadata.create_all(bind=engine)

def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()

# Override FastAPI db dependency
app.dependency_overrides[get_db] = override_get_db

client = TestClient(app)

# Sample CSV file content
CSV_CONTENT = """txn_id,date,merchant,amount,currency,status,category,account_id,notes
TXN1001,04-09-2024,Flipkart,1000.00,INR,success,Shopping,ACC001,
TXN1002,2024/02/05,Swiggy,$120.00,USD,SUCCESS,,ACC002,
TXN1003,17-02-2024,Zomato,150.00,INR,FAILED,Food,ACC001,
TXN1004,18-02-2024,Swiggy,500.00,INR,success,Food,ACC001,
"""

class FakeRedis:
    def __init__(self):
        self.store = {}
    def get(self, key):
        return self.store.get(key)
    def set(self, key, val, ex=None):
        self.store[key] = str(val)
        return True
    def incr(self, key):
        self.store[key] = int(self.store.get(key, 0)) + 1
        return self.store[key]
    def expire(self, key, ttl):
        return True
    def delete(self, key):
        self.store.pop(key, None)
        return True
    def ping(self, **kwargs):
        return True


def upload_sync(tmp_path, content: bytes, filename="test_transactions.csv", content_type="text/csv", headers=None, unique_suffix=False):
    """Upload through the API with the worker running synchronously in-process.

    unique_suffix appends one valid row so repeated uploads of the shared
    CSV_CONTENT fixture do not collide with the idempotent-upload dedupe.
    """
    if unique_suffix:
        extra = f"TXN-U{uuid.uuid4().hex[:8]},2024-02-08,Amazon,10.00,INR,SUCCESS,Shopping,ACC001,\n"
        content = content + extra.encode()
    upload_dir = str(tmp_path / f"uploads-{uuid.uuid4().hex[:8]}")
    os.makedirs(upload_dir, exist_ok=True)
    fake_redis = FakeRedis()
    with patch("app.api.routes.jobs.settings.UPLOAD_DIR", upload_dir), \
            patch("app.tasks.worker.settings.UPLOAD_DIR", upload_dir), \
            patch("app.api.routes.jobs.redis_client", fake_redis), \
            patch("app.tasks.worker.redis_client", fake_redis), \
            patch("app.tasks.worker.SessionLocal", TestingSessionLocal), \
            patch("app.tasks.worker.process_transaction_csv.delay") as mock_delay:
        mock_delay.side_effect = lambda job_id, file_path=None: process_transaction_csv(job_id, file_path)
        response = client.post(
            "/jobs/upload",
            files={"file": (filename, io.BytesIO(content), content_type)},
            headers=headers or {},
        )
    return response

@patch("app.tasks.worker.SessionLocal", TestingSessionLocal)
def test_full_pipeline_flow(tmp_path):
    upload_dir = str(tmp_path / "uploads")
    os.makedirs(upload_dir, exist_ok=True)

    fake_redis = FakeRedis()

    # We patch settings, Celery delay and Redis client to run worker synchronously and completely mock Redis
    with patch("app.core.config.settings.UPLOAD_DIR", upload_dir), \
         patch("app.tasks.worker.settings.UPLOAD_DIR", upload_dir), \
         patch("app.api.routes.jobs.redis_client", fake_redis), \
         patch("app.tasks.worker.redis_client", fake_redis), \
         patch("app.tasks.worker.process_transaction_csv.delay") as mock_delay:

        # Make mock_delay run the task synchronously
        def run_sync(job_id, file_path):
            process_transaction_csv(job_id, file_path)

        mock_delay.side_effect = run_sync

        # 1. Post upload request
        file_payload = {"file": ("test_transactions.csv", io.BytesIO(CSV_CONTENT.encode("utf-8")), "text/csv")}
        response = client.post("/jobs/upload", files=file_payload)

        assert response.status_code == 202
        res_data = response.json()
        assert "job_id" in res_data
        assert res_data["status"] == "pending"
        job_id = res_data["job_id"]

        # 2. Verify status endpoint reflects completion and progress stage
        status_resp = client.get(f"/jobs/{job_id}/status")
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["status"] == "completed"
        assert status_data["progress"]["stage"] == "completed"
        assert status_data["progress"]["completed"] == 4
        assert status_data["progress"]["total"] == 4

        # 3. Retrieve final results
        results_resp = client.get(f"/jobs/{job_id}/results")
        assert results_resp.status_code == 200
        results_data = results_resp.json()

        # Verify transaction fields normalized correctly
        transactions = results_data["cleaned_transactions"]
        assert len(transactions) == 4

        # Swiggy USD transaction must be marked anomalous
        swiggy_usd = [t for t in transactions if t["currency"] == "USD" and t["merchant"] == "Swiggy"][0]
        assert swiggy_usd["is_anomaly"] is True
        assert "USD currency used at domestic-only merchant" in swiggy_usd["anomaly_reason"]
        assert swiggy_usd["raw_date"] == "2024/02/05"
        assert swiggy_usd["raw_amount"] == "$120.00"

        # Category classification fallback to Other since no API key is set
        uncat_txn = [t for t in transactions if t["txn_id"] == "TXN1002"][0]
        assert uncat_txn["category"] == "Other"
        assert uncat_txn["llm_failed"] is True

        # Verify aggregates: SUCCESS rows only (1000 + 500 INR; the FAILED
        # 150 INR Zomato row must not count as spend)
        currency_totals = results_data["currency_totals"]
        assert Decimal(str(currency_totals["USD"])) == Decimal("120.00")
        assert Decimal(str(currency_totals["INR"])) == Decimal("1500.00")
        assert results_data["success_count"] == 3
        assert results_data["row_count_rejected"] == 0

        # Pagination: limit slices cleaned rows but aggregates stay global
        paged = client.get(f"/jobs/{job_id}/results?limit=2&offset=0")
        assert paged.status_code == 200
        assert len(paged.json()["cleaned_transactions"]) == 2
        assert Decimal(str(paged.json()["currency_totals"]["INR"])) == Decimal("1500.00")

        # CSV export
        export = client.get(f"/jobs/{job_id}/results.csv")
        assert export.status_code == 200
        assert export.headers["content-type"].startswith("text/csv")
        assert "txn_id,date,raw_date,merchant" in export.text
        assert "TXN1001" in export.text

        # 4. List all jobs (paginated, newest first)
        list_resp = client.get("/jobs?limit=1")
        assert list_resp.status_code == 200
        list_data = list_resp.json()
        assert len(list_data) == 1
        assert list_data[0]["job_id"] == job_id
        assert list_data[0]["llm_failed_batches"] == 1  # 1 batch failed due to unconfigured key
        assert list_data[0]["row_count_rejected"] == 0


def test_health_and_dashboard():
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    assert 'id="uploadBtn"' in dashboard.text


def test_upload_validation(tmp_path):
    upload_dir = str(tmp_path / "uploads")
    os.makedirs(upload_dir, exist_ok=True)
    with patch("app.api.routes.jobs.settings.UPLOAD_DIR", upload_dir):
        wrong_mime = client.post(
            "/jobs/upload",
            files={"file": ("x.csv", io.BytesIO(b"a,b\n1,2\n"), "application/json")},
        )
        assert wrong_mime.status_code == 415

        wrong_ext = client.post(
            "/jobs/upload",
            files={"file": ("x.txt", io.BytesIO(b"a,b\n1,2\n"), "text/csv")},
        )
        assert wrong_ext.status_code == 400

        empty = client.post(
            "/jobs/upload",
            files={"file": ("empty.csv", io.BytesIO(b""), "text/csv")},
        )
        assert empty.status_code == 400


def test_stale_processing_job_is_reclaimed(tmp_path):
    """A crashed worker leaves status=processing; a redelivery must reclaim
    a stale job instead of dropping it (old guard) — but must leave a fresh
    in-flight job alone."""
    csv_path = tmp_path / "stale.csv"
    csv_path.write_text(CSV_CONTENT, encoding="utf-8")

    db = TestingSessionLocal()
    stale_job = Job(
        filename="stale.csv", status="processing",
        processing_started_at=datetime.now(timezone.utc) - timedelta(hours=3),
    )
    fresh_job = Job(
        filename="fresh.csv", status="processing",
        processing_started_at=datetime.now(timezone.utc),
    )
    db.add_all([stale_job, fresh_job])
    db.commit()
    stale_uuid, fresh_uuid = stale_job.id, fresh_job.id
    db.close()

    fake_redis = FakeRedis()
    with patch("app.tasks.worker.SessionLocal", TestingSessionLocal), \
            patch("app.tasks.worker.redis_client", fake_redis):
        # Fresh in-flight job: skipped, untouched.
        assert process_transaction_csv(str(fresh_uuid), str(csv_path)) is True
        # Stale job: reclaimed and processed to completion.
        assert process_transaction_csv(str(stale_uuid), str(csv_path)) is True

    db = TestingSessionLocal()
    assert db.query(Job).filter(Job.id == fresh_uuid).first().status == "processing"
    reclaimed = db.query(Job).filter(Job.id == stale_uuid).first()
    assert reclaimed.status == "completed"
    assert reclaimed.row_count_rejected == 0
    db.close()


def test_api_key_gate(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.API_KEY", "secret-key")

    denied = client.get("/jobs")
    assert denied.status_code == 401

    allowed = client.get("/jobs", headers={"X-API-Key": "secret-key"})
    assert allowed.status_code == 200


def _register(email):
    res = client.post("/auth/register", json={"email": email, "password": "correct horse battery"})
    assert res.status_code == 201, res.text
    return res.json()["access_token"]


def test_register_login_and_job_ownership(tmp_path):
    suffix = uuid.uuid4().hex[:8]
    email_a = f"owner-a-{suffix}@example.com"
    email_b = f"owner-b-{suffix}@example.com"
    token_a = _register(email_a)
    token_b = _register(email_b)

    me = client.get("/auth/me", headers={"Authorization": f"Bearer {token_a}"})
    assert me.status_code == 200 and me.json()["email"] == email_a

    bad_login = client.post("/auth/login", json={"email": email_a, "password": "wrong-password"})
    assert bad_login.status_code == 401

    upload = upload_sync(
        tmp_path, CSV_CONTENT.encode(), headers={"Authorization": f"Bearer {token_a}"}
    )
    assert upload.status_code == 202, upload.text
    job_id = upload.json()["job_id"]

    own = client.get(f"/jobs/{job_id}/status", headers={"Authorization": f"Bearer {token_a}"})
    assert own.status_code == 200
    other = client.get(f"/jobs/{job_id}/status", headers={"Authorization": f"Bearer {token_b}"})
    assert other.status_code == 404  # unowned jobs are invisible, not forbidden

    listed_b = client.get("/jobs?limit=50", headers={"Authorization": f"Bearer {token_b}"})
    assert all(item["job_id"] != job_id for item in listed_b.json())


def test_require_auth_mode(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.REQUIRE_AUTH", True)
    monkeypatch.setattr("app.core.config.settings.JWT_SECRET", "test-secret")
    monkeypatch.setattr("app.core.config.settings.API_KEY", "")
    assert client.get("/jobs").status_code == 401
    assert client.get("/health").status_code == 200  # ops probes stay open


def test_presigned_upload_flow(monkeypatch, tmp_path):
    upload_dir = str(tmp_path / "uploads")
    os.makedirs(upload_dir, exist_ok=True)
    content = CSV_CONTENT.encode()

    class FakeS3Storage:
        backend = "s3"

        def generate_presigned_put_url(self, key, content_type):
            return f"https://s3.example.test/{key}?signature=fake"

        def exists(self, key):
            return True

        def object_size(self, key):
            return len(content)

        def delete(self, key):
            pass

    fake_storage = FakeS3Storage()
    fake_redis = FakeRedis()
    monkeypatch.setattr("app.services.storage.get_storage", lambda: fake_storage)
    with patch("app.api.routes.jobs.settings.UPLOAD_DIR", upload_dir), \
            patch("app.api.routes.jobs.redis_client", fake_redis), \
            patch("app.api.routes.jobs.process_transaction_csv.delay") as mock_delay:
        created = client.post(
            "/jobs/presigned-upload",
            json={"filename": "test.csv", "content_type": "text/csv", "size": len(content)},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["upload_url"].startswith("https://s3.example.test/")
        job_id = body["job_id"]

        completed = client.post(f"/jobs/{job_id}/complete-upload")
        assert completed.status_code == 200, completed.text
        assert mock_delay.called

        again = client.post(f"/jobs/{job_id}/complete-upload")
        assert again.status_code == 409


def test_rejected_rows_retry_and_delete(tmp_path):
    content = (
        "txn_id,date,merchant,amount,currency,status,category,account_id,notes\n"
        "TXN2001,2024-02-05,Amazon,100.00,INR,SUCCESS,Shopping,ACC009,\n"
        "TXN2002,not-a-date,Amazon,200.00,INR,SUCCESS,Shopping,ACC009,\n"
        "TXN2003,2024-02-07,Amazon,300.00,INR,FAILED,Shopping,ACC009,\n"
    ).encode()
    upload = upload_sync(tmp_path, content)
    assert upload.status_code == 202, upload.text
    job_id = upload.json()["job_id"]

    results = client.get(f"/jobs/{job_id}/results")
    assert results.status_code == 200
    assert results.json()["row_count_rejected"] == 1
    assert results.json()["status_breakdown"]
    assert results.json()["fx"] is not None

    rejected = client.get(f"/jobs/{job_id}/rejected")
    assert rejected.status_code == 200
    rows = rejected.json()
    assert len(rows) == 1
    assert rows[0]["row_index"] == 2
    assert "Unable to parse date" in rows[0]["reason"]
    assert rows[0]["raw_data"]["txn_id"] == "TXN2002"

    fake_redis = FakeRedis()
    with patch("app.tasks.worker.SessionLocal", TestingSessionLocal), \
            patch("app.tasks.worker.redis_client", fake_redis), \
            patch("app.api.routes.jobs.redis_client", fake_redis), \
            patch("app.api.routes.jobs.resume_from_summary.delay") as mock_resume:
        mock_resume.side_effect = lambda jid: resume_from_summary(jid)
        retry = client.post(f"/jobs/{job_id}/retry", json={"from_stage": "summary"})
        assert retry.status_code == 200, retry.text
    assert client.get(f"/jobs/{job_id}/results").status_code == 200

    deleted = client.delete(f"/jobs/{job_id}")
    assert deleted.status_code == 204
    assert client.get(f"/jobs/{job_id}/status").status_code == 404
    audit = client.get(f"/jobs/{job_id}/audit")
    assert audit.status_code == 404  # job gone; audit rows survive in DB but need the job to scope them


def test_exports_xlsx_pdf_and_sse(tmp_path):
    upload = upload_sync(tmp_path, CSV_CONTENT.encode(), unique_suffix=True)
    assert upload.status_code == 202, upload.text
    job_id = upload.json()["job_id"]

    xlsx = client.get(f"/jobs/{job_id}/results.xlsx")
    assert xlsx.status_code == 200
    assert xlsx.content[:2] == b"PK"
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(xlsx.content))
    assert workbook.sheetnames == ["Transactions", "Anomalies"]

    pdf = client.get(f"/jobs/{job_id}/results.pdf")
    assert pdf.status_code == 200
    assert pdf.content.startswith(b"%PDF")

    with client.stream("GET", f"/jobs/{job_id}/events") as stream:
        body = "".join(chunk.decode() if isinstance(chunk, bytes) else chunk for chunk in stream.iter_text())
    assert "event: status" in body
    assert "event: done" in body
    assert '"completed"' in body


def test_webhook_subscription_and_delivery(monkeypatch):
    created = client.post(
        "/webhooks",
        json={"url": "https://example.com/hook", "events": ["job.completed"]},
    )
    assert created.status_code == 201, created.text
    secret = created.json()["secret"]
    assert secret

    from app.services.webhooks import dispatch_event

    db = TestingSessionLocal()
    job = Job(filename="hook.csv", status="completed", stage="completed", user_id=None)
    db.add(job)
    db.commit()
    db.refresh(job)
    count = dispatch_event(db, "job.completed", job)
    assert count == 1
    deliveries = client.get("/webhooks/deliveries").json()
    assert len(deliveries) == 1 and deliveries[0]["status"] == "pending"
    delivery_id = deliveries[0]["id"]
    db.close()

    captured = {}

    class FakeResponse:
        status_code = 200

    def fake_post(url, content=None, headers=None, timeout=None):
        captured["url"] = url
        captured["content"] = content
        captured["headers"] = headers
        return FakeResponse()

    monkeypatch.setattr("app.services.webhooks.httpx.post", fake_post)
    from app.tasks.worker import deliver_webhook

    with patch("app.tasks.worker.SessionLocal", TestingSessionLocal):
        assert deliver_webhook(delivery_id) is True

    import hashlib as _hashlib
    import hmac as _hmac

    expected_sig = _hmac.new(secret.encode(), captured["content"], _hashlib.sha256).hexdigest()
    assert captured["headers"]["X-Webhook-Signature"] == expected_sig
    assert captured["headers"]["X-Webhook-Event"] == "job.completed"

    deliveries = client.get("/webhooks/deliveries").json()
    assert deliveries[0]["status"] == "delivered"
    assert deliveries[0]["attempts"] == 1


def test_analytics_endpoints(tmp_path):
    upload = upload_sync(tmp_path, CSV_CONTENT.encode(), unique_suffix=True)
    assert upload.status_code == 202, upload.text

    overview = client.get("/analytics/overview")
    assert overview.status_code == 200
    data = overview.json()
    assert data["jobs_by_status"].get("completed", 0) >= 1
    assert any(m["month"] == "2024-02" and m["currency"] == "INR" for m in data["monthly_success_spend"])

    account = client.get("/analytics/accounts/ACC001")
    assert account.status_code == 200
    acct = account.json()
    assert acct["transactions"] >= 2
    assert "INR" in acct["rolling_median_success_amount"]
    assert acct["top_merchants"]

    merchant = client.get("/analytics/merchants", params={"merchant": "Swiggy"})
    assert merchant.status_code == 200
    assert merchant.json()["transactions"] >= 2


def test_metrics_endpoint():
    res = client.get("/metrics")
    assert res.status_code == 200
    assert b"transactions_total" in res.content
    assert b"jobs_by_status" in res.content


def test_idempotent_upload(tmp_path):
    upload_dir = str(tmp_path / "uploads")
    os.makedirs(upload_dir, exist_ok=True)
    fake_redis = FakeRedis()
    unique_content = (CSV_CONTENT + f"TXN-IDEM{uuid.uuid4().hex[:8]},2024-02-09,Amazon,10.00,INR,SUCCESS,Shopping,ACC001,\n").encode()
    with patch("app.api.routes.jobs.settings.UPLOAD_DIR", upload_dir), \
            patch("app.tasks.worker.settings.UPLOAD_DIR", upload_dir), \
            patch("app.api.routes.jobs.redis_client", fake_redis), \
            patch("app.tasks.worker.redis_client", fake_redis), \
            patch("app.tasks.worker.SessionLocal", TestingSessionLocal), \
            patch("app.tasks.worker.process_transaction_csv.delay") as mock_delay:
        mock_delay.side_effect = lambda job_id, file_path=None: process_transaction_csv(job_id, file_path)
        first = client.post(
            "/jobs/upload",
            files={"file": ("test_transactions.csv", io.BytesIO(unique_content), "text/csv")},
        )
        assert first.status_code == 202
        second = client.post(
            "/jobs/upload",
            files={"file": ("test_transactions.csv", io.BytesIO(unique_content), "text/csv")},
        )
        assert second.status_code == 200  # duplicate: existing job returned, no reprocessing
        assert second.json()["job_id"] == first.json()["job_id"]


def test_xlsx_upload(tmp_path):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["txn_id", "date", "merchant", "amount", "currency", "status", "category", "account_id", "notes"])
    sheet.append(["TXN3001", "2024-02-05", "Amazon", "250.00", "INR", "SUCCESS", "Shopping", "ACC777", ""])
    sheet.append(["TXN3002", "2024-02-06", "Swiggy", "150.00", "INR", "SUCCESS", "Food", "ACC777", ""])
    buffer = io.BytesIO()
    workbook.save(buffer)

    upload = upload_sync(
        tmp_path, buffer.getvalue(), filename="statement.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    assert upload.status_code == 202, upload.text
    job_id = upload.json()["job_id"]
    results = client.get(f"/jobs/{job_id}/results")
    assert results.status_code == 200
    assert results.json()["success_count"] == 2
    assert Decimal(str(results.json()["currency_totals"]["INR"])) == Decimal("400.00")


def test_stage_failure_contracts(tmp_path):
    # Ingest failure: missing required headers -> job failed with a clear message.
    bad_headers = upload_sync(tmp_path, b"foo,bar\n1,2\n")
    assert bad_headers.status_code == 202
    status = client.get(f"/jobs/{bad_headers.json()['job_id']}/status")
    assert status.json()["status"] == "failed"
    assert "Missing required columns" in status.json()["error_message"]

    # Cleaning failure: every row invalid -> failed, not a silent empty success.
    all_bad = upload_sync(
        tmp_path,
        b"txn_id,date,merchant,amount,currency,status,category,account_id,notes\n"
        b"TXN9,garbage,Amazon,not-money,INR,SUCCESS,,ACC1,\n",
    )
    assert all_bad.status_code == 202
    status2 = client.get(f"/jobs/{all_bad.json()['job_id']}/status")
    assert status2.json()["status"] == "failed"
    assert "rows rejected" in status2.json()["error_message"]

    # Summary-stage failure falls back to a deterministic summary (job still completes).
    db = TestingSessionLocal()
    job = Job(filename="summary-fallback.csv", status="processing", stage="classified", user_id=None)
    db.add(job)
    db.commit()
    db.refresh(job)
    from app.models.transaction import Transaction as _Txn

    db.add(_Txn(job_id=job.id, date=dt_date(2024, 2, 5), merchant="Amazon", amount=Decimal("100.00"),
                currency="INR", status="SUCCESS", category="Shopping", account_id="ACC1"))
    db.commit()
    job_uuid = job.id
    db.close()
    from app.tasks.worker import summarize_stage as _summarize

    with patch("app.tasks.worker.SessionLocal", TestingSessionLocal), \
            patch("app.tasks.worker.redis_client", FakeRedis()), \
            patch("app.tasks.worker.generate_narrative_summary", side_effect=RuntimeError("llm down")):
        assert _summarize(str(job_uuid))
    db = TestingSessionLocal()
    reloaded = db.query(Job).filter(Job.id == job_uuid).first()
    assert reloaded.stage == "summarized"
    assert reloaded.status == "processing"  # summary failure must not fail the job
    db.close()
