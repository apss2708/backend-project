# AI-Powered Transaction Processing Pipeline

[![CI](https://github.com/apss2708/backend-project/actions/workflows/ci.yml/badge.svg)](https://github.com/apss2708/backend-project/actions/workflows/ci.yml)
[![GitHub Pages](https://img.shields.io/badge/GitHub%20Pages-live-brightgreen)](https://apss2708.github.io/backend-project/)

An asynchronous, production-grade backend pipeline for dirty financial transaction data. Upload a CSV → background worker cleans, validates, detects anomalies, enriches categories via LLM, and returns a structured narrative summary.

## 🔗 Links

| | Link |
|---|---|
| 🌐 **Live project page (GitHub Pages)** | [https://apss2708.github.io/backend-project/](https://apss2708.github.io/backend-project/) |
| 📦 **Source repository** | [https://github.com/apss2708/backend-project](https://github.com/apss2708/backend-project) |
| ⚙️ **CI (GitHub Actions)** | [https://github.com/apss2708/backend-project/actions/workflows/ci.yml](https://github.com/apss2708/backend-project/actions/workflows/ci.yml) |
| 🖥️ **Local dashboard** (after `docker compose up --build`) | [http://localhost:8000/dashboard](http://localhost:8000/dashboard) |
| 📖 **Local API docs (Swagger)** | [http://localhost:8000/docs](http://localhost:8000/docs) |

> **Note:** GitHub Pages hosts the static project landing page above. The FastAPI/Celery backend runs locally via Docker (`http://localhost:8000`) — see [Setup](#setup).

---

## Architecture Diagram

![Architecture Diagram](architecture.png)

**Flow:**

```
Client
  ↓  POST /jobs/upload | GET /jobs/:id/status | GET /jobs/:id/results
FastAPI API
  ↓ (1) Create Job (pending)          ↓ (2) Enqueue Task
PostgreSQL                          Redis Broker
                                        ↓ (3) Consume Task
                                    Celery Worker
                                      ├─ Stage A: CSV Ingestion (Pandas)
                                      ├─ Stage B: Data Cleaning
                                      ├─ Stage C: Anomaly Detection
                                      ├─ Stage D: LLM Category Classification → LLM Provider
                                      └─ Stage E: Narrative Summary            (Gemini / OpenAI)
                                        ↓ (5) Persist results    ↑ (6) Update progress
                                    PostgreSQL                  Redis
```

---

## Folder Structure

```text
app/
  api/routes/jobs.py         # Upload, status polling, results, job list
  core/
    config.py                # Pydantic-settings configuration
    database.py              # SQLAlchemy engine & session
    celery.py                # Celery app (acks_late=True, prefetch=1)
    logging.py               # Structured JSON logging setup
  models/
    job.py                   # Job ORM model
    transaction.py           # Transaction ORM model (raw + cleaned fields)
    summary.py               # JobSummary ORM model
  schemas/
    job.py                   # Job Pydantic schemas
    transaction.py           # Transaction Pydantic schemas
    summary.py               # JobSummary Pydantic schemas
  services/
    csv_parser.py            # Stage A – Pandas CSV ingestion & header validation
    cleaner.py               # Stage B – Deduplication, date/amount normalization
    anomaly_detector.py      # Stage C – Job-scoped median anomaly rules
    llm_service.py           # Stage D & E – Batched LLM classification & narrative
    summary_builder.py       # Metric aggregator (spend totals, top merchants)
  tasks/worker.py            # Celery pipeline orchestrator (A → F)
  main.py                    # FastAPI application entrypoint
migrations/                  # Alembic migration history (DO NOT use create_all)
docker/
  api.Dockerfile             # API container image
  worker.Dockerfile          # Celery worker container image
tests/
  test_unit.py               # Unit tests for services
  test_integration.py        # Integration tests (SQLite + mocked Celery)
docker-compose.yml           # Full stack: db, redis, migration, api, worker
.env.example                 # Environment variable template
transactions.csv             # Sample dirty transaction dataset (95 rows)
requirements.txt             # Python dependencies
```

---

## Setup

### 1. Configure environment variables

Copy the example env file and fill in your LLM API key:

```bash
cp .env.example .env
```

`.env` values:

```bash
DATABASE_URL=postgresql+psycopg://postgres:postgres@db:5432/transactions_db
REDIS_URL=redis://redis:6379/0
LLM_PROVIDER=gemini          # or: openai
LLM_API_KEY=your_api_key_here
LLM_MODEL=gemini-2.5-flash   # or: gpt-4o-mini
UPLOAD_DIR=/workspace/uploads
LOG_LEVEL=INFO
# API_KEY=                  # optional: when set, /jobs requires header X-API-Key
# CORS_ORIGINS=*            # comma-separated origins (dashboard works out of the box)
```

### 2. Start the full stack

```bash
docker compose up --build
```

This single command:
- Starts PostgreSQL and Redis (with health checks)
- **Runs Alembic migrations automatically** via a dedicated `migration` container
- Starts the FastAPI API server on port `8000`
- Starts the Celery background worker

> **Note:** The `api` and `worker` containers depend on `migration` completing successfully (`service_completed_successfully`). You never need to run migrations manually.

- API server: [http://localhost:8000](http://localhost:8000)
- Interactive Swagger docs: [http://localhost:8000/docs](http://localhost:8000/docs)

---

## Run Migrations

Migrations run **automatically** on every `docker compose up` via the `migration` service:

```yaml
# docker-compose.yml (excerpt)
migration:
  command: alembic upgrade head
  depends_on:
    db:
      condition: service_healthy
```

To run migrations manually (e.g., during development):

```bash
docker compose run --rm migration alembic upgrade head
```

To create a new migration after model changes:

```bash
docker compose run --rm migration alembic revision --autogenerate -m "describe_change"
```

---

## Test

Run the full test suite (unit + integration) with the locked dev environment (the API image is prod-only and ships no pytest):

```bash
uv sync --locked
uv run python -m pytest -q
```

Tests use an **in-memory SQLite database** and **mocked Celery tasks** — no external services required. The suite covers:

- `test_unit.py` — parser adapters (bank aliases, XLSX), cleaner quarantine/dedupe, per-currency anomalies, SUCCESS-only spend, LLM totals + rate limiting, FX conversion, JWT/passwords, webhook signing, storage, JSON logging
- `test_integration.py` — upload → stages → results lifecycle, auth + ownership, presigned S3 flow, idempotent upload, rejected-rows + retry + delete, XLSX/PDF export, SSE events, webhooks, analytics, `/metrics`, stage-failure contracts

Lint + tests (with a 75% coverage gate, currently ~77%) run in GitHub Actions (`.github/workflows/ci.yml`) via `uv sync --locked`, `ruff check .` and `pytest --cov=app`.

---

## API Docs

FastAPI automatically generates interactive API documentation:

| Interface | URL |
|-----------|-----|
| **Swagger UI** | [http://localhost:8000/docs](http://localhost:8000/docs) |
| **ReDoc** | [http://localhost:8000/redoc](http://localhost:8000/redoc) |
| **OpenAPI JSON** | [http://localhost:8000/openapi.json](http://localhost:8000/openapi.json) |

---

## API Reference

### POST `/jobs/upload` — Upload CSV/XLSX

```bash
curl -X POST "http://localhost:8000/jobs/upload" \
  -H "Content-Type: multipart/form-data" \
  -F "file=@transactions.csv" \
  -F "account_id=HDFC-XXXX1234"   # optional: fills statements without an account column
```

**Validation rules:**
- `.csv` (`text/csv`, `application/vnd.ms-excel`) or `.xlsx` (spreadsheet MIME) only (HTTP 415/400 otherwise; only the basename of the filename is used)
- File size must be ≤ 10 MB (`MAX_UPLOAD_SIZE_MB`), enforced while streaming (HTTP 413 otherwise)
- Empty files are rejected (HTTP 400)
- Re-uploading identical bytes for the same owner returns the existing job (HTTP 200; failed jobs are requeued with 202)
- Auth: `Authorization: Bearer <JWT>` (see `/auth/register`), or `X-API-Key` when `API_KEY` is configured; `REQUIRE_AUTH=true` makes a user token mandatory

**Response `202`:**
```json
{
  "job_id": "0b3aa954-1d94-420d-94f6-ef523292330b",
  "status": "pending"
}
```

---

### GET `/jobs/{job_id}/status` — Poll Status

```bash
curl "http://localhost:8000/jobs/0b3aa954-1d94-420d-94f6-ef523292330b/status"
```

**Response `200`:**
```json
{
  "status": "processing",
  "filename": "transactions.csv",
  "created_at": "2026-06-21T22:12:14.453Z",
  "processing_started_at": "2026-06-21T22:12:14.456Z",
  "completed_at": null,
  "progress": {
    "stage": "LLM Classification",
    "completed": 15,
    "total": 30
  },
  "error_message": null
}
```

`status` values: `pending` → `processing` → `completed` | `failed`

---

### GET `/jobs/{job_id}/results` — Retrieve Results

```bash
curl "http://localhost:8000/jobs/0b3aa954-1d94-420d-94f6-ef523292330b/results"
```

**Response `200`:**
```json
{
  "cleaned_transactions": [
    {
      "id": "a1f9e20a-8d19-4503-b092-2b3b8ef10928",
      "job_id": "0b3aa954-1d94-420d-94f6-ef523292330b",
      "txn_id": "TXN1065",
      "raw_date": "04-09-2024",
      "date": "2024-09-04",
      "merchant": "Flipkart",
      "raw_amount": "10882.55",
      "amount": 10882.55,
      "currency": "INR",
      "status": "SUCCESS",
      "category": "Shopping",
      "account_id": "ACC003",
      "notes": "Refund expected",
      "is_anomaly": false,
      "anomaly_reason": null,
      "llm_category": null,
      "llm_raw_response": null,
      "llm_failed": false
    }
  ],
  "anomalies": [],
  "category_breakdown": { "Shopping": 10882.55 },
  "currency_totals": { "INR": 10882.55, "USD": 0.00 },
  "summary": {
    "total_spend_inr": 10882.55,
    "total_spend_usd": 0.00,
    "top_merchants": ["Flipkart"],
    "anomaly_count": 0,
    "narrative": "Spending patterns reveal contained shopping expenses with zero anomalies detected.",
    "risk_level": "low"
  },
  "row_count_rejected": 0,
  "success_count": 1
}
```

`category_breakdown`, `currency_totals` and the summary totals count **SUCCESS transactions only** — FAILED/PENDING rows are attempts, not spend. Optional paging: `?limit=100&offset=200` (default returns all; aggregates always cover the whole job). Bad rows are quarantined instead of failing the job — see `row_count_rejected`.

### GET `/jobs/{job_id}/results.csv` — Export CSV

Downloads the cleaned transactions (raw + cleaned fields) as a CSV attachment. Completed jobs only.

---

### GET `/jobs` — List All Jobs

```bash
curl "http://localhost:8000/jobs"
curl "http://localhost:8000/jobs?status=completed&limit=50&offset=0"
```

`limit` defaults to 50 (max 200). Each item includes `row_count_rejected`.

**Response `200`:**
```json
[
  {
    "job_id": "0b3aa954-1d94-420d-94f6-ef523292330b",
    "filename": "transactions.csv",
    "status": "completed",
    "row_count_raw": 95,
    "row_count_clean": 85,
    "row_count_rejected": 0,
    "llm_failed_batches": 0,
    "created_at": "2026-06-21T22:12:14.453Z",
    "processing_started_at": "2026-06-21T22:12:14.456Z",
    "completed_at": "2026-06-21T22:12:16.890Z"
  }
]
```

---

## Pipeline Stages

| Stage | Service | Description |
|-------|---------|-------------|
| A | `csv_parser.py` | Pandas CSV ingestion as text (`utf-8-sig`); validates headers and rejects malformed files |
| B | `cleaner.py` | Deduplication; multi-format date parsing, currency/amount cleanup (incl. `(1,234)` negatives), status mapping; **bad rows quarantined** (`row_count_rejected`), job fails only if no row survives |
| C | `anomaly_detector.py` | Job-scoped **per-(account, currency)** median rules: flags amounts > 3× median and USD at domestic-only merchants |
| D | `llm_service.py` | Batched LLM category enrichment (batch size 15) with retry + fallback to `"Other"` (Google `google-genai` SDK or OpenAI, both with timeouts) |
| E | `llm_service.py` | Narrative + `risk_level` from the LLM; **all totals computed deterministically** (SUCCESS-only spend) |
| F | `worker.py` | Persists all cleaned `Transaction` records and `JobSummary` to PostgreSQL |

---

## Key Design Decisions

| Decision | Rationale |
|----------|-----------|
| **Atomic job claim + stale reclaim** | Conditional `UPDATE … WHERE status=<seen>` claims a job once; a `processing` job older than `PROCESSING_TIMEOUT_SECONDS` (3600s) is reclaimable, so a crashed worker + `acks_late` redelivery can neither double-process nor strand the job |
| **SUCCESS-only spend** | FAILED/PENDING rows never count toward spend totals (sample: ₹10,32,918.22 INR / $35,219.20 USD successful vs ₹13,39,923 / $74,185 all-status) |
| **LLM numbers never persisted** | Summary totals/top merchants/anomaly count always come from computed metrics; the LLM supplies only narrative + risk_level |
| **Redis for progress** | Lightweight polling without polling the database; keys expire in 24 hours |
| **Job-scoped anomaly detection** | Median computed only on current job's rows — avoids cross-job contamination |
| **Alembic-only migrations** | `Base.metadata.create_all` is never used; schema is versioned and reproducible |
| **acks_late=True** | Tasks are acknowledged only after completion — prevents silent data loss on worker crash |

---

## Scalability Notes

1. **Worker saturation** — `CELERY_CONCURRENCY` (default 2); LLM calls are rate-limited (`LLM_MAX_REQUESTS_PER_MINUTE`) and classification batches run in parallel (`CLASSIFY_PARALLEL`, optional Celery-chord mode via `CLASSIFY_USE_CHORDS=true`)
2. **DB connection pools** — PgBouncer via override: `docker compose -f docker-compose.yml -f docker-compose.pgbouncer.yml up -d`
3. **Large files** — Ingestion is whole-file Pandas (10 MB cap ≈ 150k rows; 100k-row local load test: ~13s, ~129 MB peak — see `scripts/load_test.py`). Chunked streaming ingestion is the next step if the cap grows.

---

## Ops Endpoints

- `GET /health` — liveness (process up)
- `GET /health/ready` — DB + Redis reachable, else HTTP 503
- `GET /metrics` — Prometheus exposition (HTTP series + DB-derived business gauges)
- `GET /dashboard` — browser UI (auth, upload, SSE progress, results, jobs browser, exports)
- Flower (Celery UI): `docker compose --profile monitoring up flower` → http://localhost:5555
- Dead-letter worker: `docker compose --profile dlq up worker-dlq`

## Auth & Ownership

- `POST /auth/register` / `POST /auth/login` → Bearer JWT (`JWT_SECRET`, HS256). Set `REQUIRE_AUTH=true` to mandate tokens.
- External OIDC: set `OIDC_JWKS_URL` (+ issuer/audience) to verify IdP tokens; first-seen subjects are auto-provisioned.
- `API_KEY` remains as a shared service key (`X-API-Key`), unscoped.
- With a user token, jobs are owned: other users' jobs return 404, not 403.
- `GET /users/me/export` downloads your data; `DELETE /users/me` erases account + jobs + files (audit rows are anonymized, kept).

## Pipeline Stages, Retry & Dead Letters

The worker is split into replayable stage tasks (`ingest_and_clean → detect_anomalies_stage → classify_categories_stage → summarize_stage → finalize_stage`) with intermediate state persisted in Postgres.

- `POST /jobs/{id}/retry` with `{"from_stage": "classification" | "summary" | "ingest"}` replays from that stage without re-paying for earlier LLM work.
- Permanently failed jobs are dead-lettered to the `dlq` queue.
- Retention: set `DATA_RETENTION_DAYS` > 0 for the daily purge (Celery beat).

## Uploads: Formats, Idempotency, Object Storage

- `.csv` and `.xlsx` uploads; bank-statement header aliasing (Description/Narration→merchant, Ref No→txn_id, Debit/Credit→amount synthesis, title-row skipping, unknown columns folded into notes). Per-upload account override via the `account_id` form field.
- Idempotent uploads: re-uploading identical bytes for the same owner returns the existing job (200; failed jobs are requeued) instead of duplicating LLM spend.
- S3-compatible storage: set `STORAGE_BACKEND=s3`, `S3_BUCKET`, optionally `S3_REGION`/`S3_ENDPOINT_URL` (works with AWS S3, GCS XML API, MinIO) and use `POST /jobs/presigned-upload` + `PUT` + `POST /jobs/{id}/complete-upload`.
- Secrets: `docker compose -f docker-compose.yml -f docker-compose.secrets.yml up -d` with `DB_PASSWORD_FILE`/`DB_URL_FILE`.

## Results, Exports, Analytics, Notifications

- `GET /jobs/{id}/results` — SQL aggregates, `status_breakdown`, `fx` (base-currency total with live/cached/static rate source), optional paging.
- `GET /jobs/{id}/results.csv|.xlsx|.pdf` — exports (PDF is a narrative/anomaly report).
- `GET /jobs/{id}/rejected` — quarantined rows with reasons; `GET /jobs/{id}/audit` — audit trail.
- `GET /jobs/{id}/events` — SSE progress stream.
- `GET /analytics/overview`, `/analytics/accounts/{account_id}`, `/analytics/merchants?merchant=…` — cross-job spend, monthly trends, rolling medians.
- `POST /webhooks` — HMAC-SHA256-signed `job.completed`/`job.failed` callbacks with persisted, retried deliveries (`GET /webhooks/deliveries`). Job failures also POST to `ALERT_WEBHOOK_URL` when set; completion/failure emails when SMTP is configured.
- `DELETE /jobs/{id}` — erasure of a job, its rows and its source file.

## Development

Dependencies live in `pyproject.toml`, locked by `uv.lock` (`requirements.txt` is generated: `uv export --frozen --no-dev --format requirements-txt --no-hashes -o requirements.txt`).

```bash
uv sync --locked
uv run ruff check .
uv run python -m pytest -q --cov=app --cov-fail-under=75
uv run python scripts/load_test.py 100000
```

Optional integrations are config-gated and fail-safe when unset: Sentry (`SENTRY_DSN`), OpenTelemetry (`OTEL_ENABLED=true` + `OTEL_EXPORTER_OTLP_ENDPOINT`), email (`EMAIL_NOTIFICATIONS_ENABLED` + SMTP settings).

## Future Improvements

External services (IdP, bucket, SMTP, collector) are operator-supplied via the documented settings. Natural next steps: chunked streaming ingestion for >10 MB files, Grafana dashboards/alert rules on top of `/metrics`, and PDF table extraction for bank statements.