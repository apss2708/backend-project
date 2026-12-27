import logging
import re
from pathlib import Path

import redis
from fastapi import Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.routes import analytics, auth, jobs, webhooks
from app.core.config import settings
from app.core.database import engine, get_db
from app.core.logging import setup_logging
from app.core.metrics import METRICS_CONTENT_TYPE, record_http_request, render_metrics
from app.core.telemetry import init_sentry, init_tracing

setup_logging()
init_sentry()
logger = logging.getLogger("app.main")

app = FastAPI(
    title="AI-Powered Transaction Processing Pipeline",
    description="Asynchronous processing of financial transactions using FastAPI, Celery, and PostgreSQL.",
    version="1.2.0"
)
init_tracing(app)

_cors_origins = [o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    # Browsers reject credentialed CORS with a wildcard origin; only allow
    # credentials when explicit origins are configured.
    allow_credentials="*" not in _cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


@app.middleware("http")
async def _metrics_middleware(request: Request, call_next):
    response = await call_next(request)
    path = _UUID_RE.sub("{id}", request.url.path)
    record_http_request(request.method, path, response.status_code)
    return response


app.include_router(jobs.router)
app.include_router(auth.router)
app.include_router(webhooks.router)
app.include_router(analytics.router)

_DASHBOARD_HTML = (Path(__file__).with_name("dashboard.html")).read_text(encoding="utf-8")


@app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard():
    """Zero-build-step UI: upload, live progress, results, anomalies, export."""
    return _DASHBOARD_HTML


@app.get("/")
def read_root():
    return {
        "name": "Transaction Processing Pipeline API",
        "status": "online",
        "dashboard_url": "/dashboard",
        "documentation_url": "/docs"
    }


@app.get("/health", tags=["Ops"])
def health():
    """Liveness probe: process is up (does not check dependencies)."""
    return {"status": "ok"}


@app.get("/health/ready", tags=["Ops"])
def readiness():
    """Readiness probe: DB and Redis both reachable, else 503."""
    checks = {}
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as e:
        checks["database"] = f"error: {e}"

    try:
        redis.from_url(settings.REDIS_URL, socket_connect_timeout=2).ping()
        checks["redis"] = "ok"
    except Exception as e:
        checks["redis"] = f"error: {e}"

    healthy = all(v == "ok" for v in checks.values())
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={"status": "ready" if healthy else "not_ready", "checks": checks},
    )


@app.get("/metrics", tags=["Ops"])
def metrics(db: Session = Depends(get_db)):
    """Prometheus exposition: HTTP series + DB-derived business gauges."""
    return Response(content=render_metrics(db), media_type=METRICS_CONTENT_TYPE)
