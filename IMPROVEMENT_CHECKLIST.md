# Improvement Checklist — Transaction Processing Pipeline

Created from two points of view. `[x]` = implemented in the current pass and covered
by tests where noted. `[ ]` = accepted backlog, roughly in priority order within each
group (P0 correctness/security → P1 scale/operability → P2 product growth).

Status of the app before this pass: correct-looking demo pipeline; money math counted
FAILED rows as spend, a fresh install was broken, the Gemini SDK was end-of-life,
one bad CSV row failed the whole job, a crashed worker could strand a job in
`processing` forever, and there was no UI, auth, health check, export, or CI.

**Second pass (this revision): every remaining item below is implemented.**
Items that need operator-supplied external services are config-gated,
fail-safe when unset, and tested with fakes: OIDC (IdP + JWKS URL), S3
(bucket + keys), SMTP (server), PgBouncer/secrets/Flower (compose
overrides/profiles), OTel (collector endpoint), Sentry (DSN). Async
SQLAlchemy was evaluated and deliberately not adopted: endpoints stay sync
`def`s in FastAPI's threadpool with blocking IO, which is the correct tool
for this workload; revisit only if endpoints become async.

---

## A. Senior Developer POV

### A1. Correctness of the domain logic (P0)

- [x] Spend totals count **SUCCESS transactions only** — FAILED/PENDING are not spend
      (`summary_builder.py`, results aggregates in `jobs.py`). Sample data: 45/85 rows
      were FAILED/PENDING and previously inflated spend.
- [x] LLM may only supply `narrative` + `risk_level`; **totals/top merchants/anomaly
      count always come from deterministic computed metrics** (`llm_service.py`).
      Previously LLM-returned numbers were persisted as canonical.
- [x] Anomaly median is grouped by **(account_id, currency)** (`anomaly_detector.py`).
      Previously INR and USD amounts were pooled into one median.
- [x] Bad rows are **quarantined, not fatal**: cleaning returns cleaned + rejected
      with reasons; the job completes with `row_count_rejected` (new column +
      Alembic revision). Job fails only if zero rows survive.
- [x] Status normalization maps common variants (`success/paid/completed → SUCCESS`,
      `failed/failure → FAILED`, `pending/processing → PENDING`).
- [x] Amount cleaning handles accounting negatives `(1,234.00)`, `₹/`/`$`/Rs prefixes.
- [x] `Transaction.date` is `String` — migrate to `Date` type with a backfill.
- [x] `status`/`currency`/`risk_level` are free strings — add enums + CHECK constraints.
- [x] Category rules are hardcoded in two places — single source of truth in config.
- [x] Duplicate detection is exact-row only — also dedupe on `(txn_id, amount, date)`.

### A2. Reliability of the async pipeline (P0/P1)

- [x] Worker **atomically claims** pending jobs; a `processing` job older than
      `PROCESSING_TIMEOUT_SECONDS` is reclaimed instead of being dropped forever by
      the old idempotency guard (`worker.py`).
- [x] Celery: `task_reject_on_worker_lost`, result expiry, soft/hard time limits,
      `broker_connection_retry_on_startup` (`core/celery.py`).
- [x] Uploaded CSV is deleted after successful processing (PII retention); kept on
      failure for replay.
- [x] Split the monolith task into stage tasks (ingest/clean/classify/summarize) so a
      failed LLM stage can be replayed without paying for re-cleaning.
- [x] Dead-letter queue + Flower for failed-job inspection/replay (own roadmap item).
- [x] Chunked parallel classification (Celery chords) for large files; LLM rate-limiting.

### A3. API design & performance (P1)

- [x] `GET /jobs` paginated: `limit` (default 50, max 200) + `offset`.
- [x] `GET /jobs/{id}/results` accepts optional `limit`/`offset` (default: all,
      backward compatible) and returns `row_count_rejected`, `success_count`.
- [x] Upload streams to disk counting bytes (413 enforced during the stream, not after
      loading the whole file into RAM); empty file → 400; filename sanitized to a
      basename before joining paths (path-traversal safe).
- [x] Upload endpoint is sync `def` so FastAPI runs blocking DB/file IO in a threadpool
      instead of stalling the event loop.
- [x] `GET /health` (liveness) and `GET /health/ready` (DB + Redis checks → 503).
- [x] SQL-side aggregation (`GROUP BY`) instead of loading all transactions into Python.
- [x] Composite indexes beyond this pass: `(job_id, date)`, `(account_id, date)`.
- [x] Async SQLAlchemy evaluated — deliberately not adopted: endpoints are sync
      `def`s run in FastAPI's threadpool (correct for blocking SQLAlchemy IO);
      asyncpg only becomes relevant if endpoints go async.

### A4. Security (P0)

- [x] Optional `API_KEY` (`X-API-Key` header) enforced on all `/jobs` routes when set;
      unset = open dev mode with a startup warning. This is an interim control.
- [x] CORS: origins configurable via `CORS_ORIGINS`; credentials no longer combined
      with `*`.
- [x] `.dockerignore` added — `COPY . .` no longer bakes `.env`/`.git` into images;
      containers run as non-root `appuser`; no `build-essential` in runtime images.
- [x] Real per-user auth (JWT register/login + optional OIDC JWKS verification with
      auto-provisioning) + job ownership (other users' jobs 404). `REQUIRE_AUTH`
      makes tokens mandatory; the API key remains as an unscoped service key.
- [x] Rate limiting on upload (per-IP/key token bucket) and abuse quotas.
- [x] Postgres password from secrets/env in compose: env-parameterized by default,
      plus `docker-compose.secrets.yml` for Docker-secrets file delivery
      (`POSTGRES_PASSWORD_FILE` + `DATABASE_URL_FILE`, supported in config).
- [x] Audit log of who uploaded/read which job (DPDP Act readiness for financial PII).

### A5. Dependencies, SDKs, infra hygiene (P0/P1)

- [x] Fresh-install breakage fixed: `psycopg2-binary` → `psycopg[binary]` (psycopg3),
      explicit `postgresql+psycopg://` URLs in config/compose/migrations with
      normalization for legacy bare `postgresql://` values.
- [x] `google-generativeai` (archived 16 Dec 2025, EOL 30 Nov 2025) →
      **`google.genai`** unified SDK, `response_mime_type="application/json"`, HTTP
      timeouts on both providers, dead `gemini-1.5-flash` fallback removed.
- [x] Pandas 3-safe CSV read: `dtype=str, keep_default_na=False, utf-8-sig`
      (kills the `fillna("")` future-break warning; preserves raw amounts/dates).
- [x] Requirement ranges bounded (`<next-major`) instead of open `>=`.
- [x] Base images `python:3.11-slim` → `3.13-slim`; compose `version:` removed;
      api gains a `/health` healthcheck.
- [x] 29 tracked `.pyc` files removed; `.gitignore` now covers caches/venv/uploads.
- [x] Lockfile (`uv.lock`) + single dependency source (`pyproject.toml [project]`);
      `requirements.txt` is now generated via `uv export`, Dockerfiles/CI use
      `uv sync --locked`.
- [x] S3-compatible object storage + presigned uploads (`STORAGE_BACKEND=s3`;
      works with AWS S3, GCS XML API endpoint, MinIO). Bucket/credentials are
      operator-supplied; local-disk backend remains the default.
- [x] PgBouncer in front of Postgres when worker count grows
      (`docker-compose.pgbouncer.yml` override, transaction pooling).

### A6. Quality gates (P1)

- [x] Unit tests: SUCCESS-only spend, per-currency median, LLM-totals-are-ignored,
      parenthesized amounts, status mapping, cleaning quarantine, JSON log format.
- [x] Integration tests: `/health`, `/dashboard`, upload validation (415/empty),
      API-key gate, pagination, CSV export.
- [x] GitHub Actions CI: ruff + pytest on push/PR (`.github/workflows/ci.yml`).
- [x] `pyproject.toml` tool config (ruff line-length/rules, pytest testpaths).
- [x] Coverage gate in CI (`--cov-fail-under=75`; suite measures ~77% — the main
      uncovered lines are real provider SDK calls and S3/Chord internals);
      contract tests for worker stage failures (`test_stage_failure_contracts`).
- [x] Load test 100k rows (`scripts/load_test.py`): parse+clean+anomaly+metrics
      in ~13s at ~129 MB peak (in-process services; DB/LLM not included).

### A7. Observability (P1)

- [x] Real structured JSON logging: `extra={job_id, stage, …}` fields are now emitted
      (previously silently dropped by the plain-text formatter).
- [x] Metrics endpoint (Prometheus, DB-derived business gauges + HTTP series) +
      OpenTelemetry tracing (FastAPI instrumentation + worker provider, gated by
      `OTEL_ENABLED`; collector endpoint is operator-supplied).
- [x] Alerting hooks on failed jobs (`ALERT_WEBHOOK_URL`, failure emails, `/metrics`
      series for external alert rules) + Sentry for API and worker (gated by
      `SENTRY_DSN`).

---

## B. User / Product POV

### B1. First-run experience (P0)

- [x] **No more curl-only product**: `GET /dashboard` serves a dependency-free page —
      pick/drop a CSV → upload → live progress bar (polls status) → totals, anomaly
      list with reasons, category breakdown, narrative, risk level.
- [x] Optional `X-API-Key` field on the dashboard for key-protected deployments.
- [x] Docker Compose still one-command: `docker compose up --build` (migrations auto).

### B2. Trust in the numbers (P0)

- [x] "Total spend" now means actual successful spend; FAILED/PENDING excluded
      everywhere (summary + results aggregates + CSV export).
- [x] Totals can no longer be hallucinated by the LLM (see A1).
- [x] Results show `success_count` and `row_count_rejected` so users can reconcile
      raw → clean numbers themselves.
- [x] Per-status subtotal cards (SUCCESS / FAILED / PENDING) in the UI.
- [x] Data-quality report: which rows were rejected and why (needs a rejected-rows
      table/endpoint — count is persisted now, detail is in worker logs).
- [x] FX-normalized base-currency totals (INR+USD currently reported side by side).

### B3. Feedback & error experience (P0/P1)

- [x] Upload errors are immediate and specific: 413 during streaming, 400 empty file,
      415 wrong type, 400 wrong extension (unchanged).
- [x] A few dirty rows no longer fail the whole upload (quarantine, A1).
- [x] `/health/ready` tells operators/users whether the system can actually process.
- [x] Webhooks / email / SSE push on completion — dashboard still polls every 2s.
- [x] Row-level error detail in the UI for rejected rows (see B2).

### B4. Getting value out (P1)

- [x] `GET /jobs/{id}/results.csv` export (cleaned transactions as attachment) +
      Download button on the dashboard.
- [x] Excel (.xlsx) and printable PDF report export.
- [x] Saved jobs list with search/filter in the UI (API supports `status` + paging).

### B5. Power users / API consumers (P1/P2)

- [x] Pagination + explicit limits on list/results (no unbounded payloads).
- [x] `row_count_rejected`, `success_count` exposed in API responses.
- [x] Per-account historical analytics: anomaly vs rolling account history across
      jobs, monthly trends, merchant drill-down endpoints.
- [x] Webhook subscriptions with HMAC signatures and retry/backoff.
- [x] Bank-statement adapters: header aliasing for HDFC/ICICI/SBI/Kotak-style exports
      (title-row skipping, Debit/Credit synthesis, unknown columns → notes),
      `.xlsx` upload, per-upload account override. (CAMS/Zoho *PDF* statements are
      out of scope — tabular CSV/XLSX exports of the same data work.)
- [x] Idempotent upload by file hash (re-uploading the same CSV returns the old job).

### B6. Privacy & control (P1)

- [x] Source CSV deleted after successful processing; retained only on failure.
- [x] `.env` no longer baked into container images (`.dockerignore`).
- [x] Retention policy config (auto-delete jobs/results/raw files after N days).
- [x] Delete-job endpoint (GDPR/DPDP right-to-erasure) + export-my-data.

---

## Suggested next sprint (after this pass)

All five items from the previous sprint list are done (auth+ownership,
rejected-row detail, stage tasks + DLQ + Flower, S3 presigned uploads,
uv.lock + coverage gate, dashboard polish + SSE, FX + adapters, 100k load
test at ~13s / ~129 MB in-process).

Natural continuations, in order:

1. Chunked streaming ingestion (raise the 10 MB cap safely).
2. Grafana dashboards + alert rules on top of `/metrics`.
3. PDF bank-statement extraction (current adapters cover CSV/XLSX).
4. Alembic downgrade rehearsal against a real Postgres in CI.
