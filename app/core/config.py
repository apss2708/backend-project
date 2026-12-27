from typing import List

from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_database_url(url: str) -> str:
    """Pin the psycopg3 driver explicitly.

    A bare ``postgresql://`` URL means different drivers across SQLAlchemy
    versions (psycopg2 in 2.0, psycopg3 in 2.1+), which broke fresh installs.
    Rewriting it makes the driver choice explicit and version-independent.
    """
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


DEFAULT_CATEGORIES = (
    "Food,Shopping,Travel,Transport,Utilities,Cash Withdrawal,Entertainment,Other"
)


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+psycopg://postgres:postgres@db:5432/transactions_db"
    # Docker-secrets style: when set, the full DB URL is read from this file.
    DATABASE_URL_FILE: str = ""
    REDIS_URL: str = "redis://redis:6379/0"
    LLM_PROVIDER: str = "gemini"  # "gemini" or "openai"
    LLM_API_KEY: str = ""
    LLM_MODEL: str = ""  # e.g., gemini-2.5-flash, gpt-4o-mini
    LLM_TIMEOUT_SECONDS: float = 30.0
    LLM_BATCH_SIZE: int = 15
    # 0 = unlimited. Spreads LLM calls out instead of bursting the provider.
    LLM_MAX_REQUESTS_PER_MINUTE: int = 60
    CLASSIFY_PARALLEL: bool = True
    CLASSIFY_MAX_WORKERS: int = 4
    CLASSIFY_USE_CHORDS: bool = False
    # Single source of truth for the category taxonomy (comma-separated).
    CATEGORIES: str = DEFAULT_CATEGORIES
    UPLOAD_DIR: str = "uploads"
    MAX_UPLOAD_SIZE_MB: int = 10
    LOG_LEVEL: str = "INFO"
    # Optional shared service key. Empty = not configured. When set (and no
    # Bearer JWT is presented) /jobs routes require header X-API-Key.
    API_KEY: str = ""
    # Per-user JWT auth. REQUIRE_AUTH=true makes Bearer tokens mandatory.
    REQUIRE_AUTH: bool = False
    JWT_SECRET: str = ""
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    # Optional external OIDC provider: tokens are verified against its JWKS.
    OIDC_JWKS_URL: str = ""
    OIDC_ISSUER: str = ""
    OIDC_AUDIENCE: str = ""
    # Fixed-window rate limits (fail-open if Redis is unreachable).
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_PER_MINUTE: int = 120
    RATE_LIMIT_UPLOADS_PER_MINUTE: int = 10
    RATE_LIMIT_AUTH_PER_MINUTE: int = 30
    # Comma-separated origins; "*" disables credentialed CORS.
    CORS_ORIGINS: str = "*"
    # A job stuck in "processing" longer than this is reclaimable by a redelivery.
    PROCESSING_TIMEOUT_SECONDS: int = 3600
    # Storage backend: "local" (UPLOAD_DIR volume) or "s3" (S3/GCS/MinIO).
    STORAGE_BACKEND: str = "local"
    S3_BUCKET: str = ""
    S3_REGION: str = ""
    S3_ENDPOINT_URL: str = ""
    STORAGE_PREFIX: str = "uploads"
    PRESIGNED_URL_EXPIRE_SECONDS: int = 900
    DELETE_SOURCE_ON_COMPLETE: bool = True
    IDEMPOTENT_UPLOADS: bool = True
    # FX-normalized totals. Only INR/USD bases are supported for conversion.
    FX_ENABLED: bool = True
    BASE_CURRENCY: str = "INR"
    FX_RATES_URL: str = "https://open.er-api.com/v6/latest/INR"
    FX_CACHE_TTL_SECONDS: int = 3600
    FX_USD_INR_FALLBACK: float = 83.0
    DEFAULT_CURRENCY: str = "INR"
    DEFAULT_ACCOUNT_ID: str = "UNKNOWN"
    # Retention: 0 = keep forever. When >0, daily purge deletes older jobs.
    DATA_RETENTION_DAYS: int = 0
    MAX_REJECTED_ROWS_STORED: int = 1000
    # Webhooks / email / alerts
    WEBHOOK_TIMEOUT_SECONDS: float = 10.0
    WEBHOOK_MAX_ATTEMPTS: int = 3
    ALERT_WEBHOOK_URL: str = ""
    EMAIL_NOTIFICATIONS_ENABLED: bool = False
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = "pipeline@localhost"
    SMTP_USE_TLS: bool = True
    # Server-Sent Events progress stream
    SSE_TIMEOUT_SECONDS: int = 300
    SSE_POLL_INTERVAL_SECONDS: float = 1.0
    # Observability
    SENTRY_DSN: str = ""
    SENTRY_ENVIRONMENT: str = "production"
    OTEL_ENABLED: bool = False
    OTEL_SERVICE_NAME: str = "backend-project"
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""

    @property
    def allowed_categories(self) -> List[str]:
        cats: List[str] = []
        for raw in self.CATEGORIES.split(","):
            cat = raw.strip()
            if cat and cat not in cats:
                cats.append(cat)
        if "Other" not in cats:
            cats.append("Other")
        return cats

    @property
    def sqlalchemy_url(self) -> str:
        if self.DATABASE_URL_FILE:
            try:
                with open(self.DATABASE_URL_FILE, encoding="utf-8") as fh:
                    content = fh.read().strip()
                if content:
                    return normalize_database_url(content)
            except OSError:
                pass  # fall through to DATABASE_URL
        return normalize_database_url(self.DATABASE_URL)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()
