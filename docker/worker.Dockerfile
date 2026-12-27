FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /workspace
ENV PYTHONPATH=/workspace \
    PATH=/workspace/.venv/bin:$PATH \
    UV_COMPILE_BYTECODE=1

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY . .

RUN useradd --create-home appuser \
    && mkdir -p /workspace/uploads \
    && chown -R appuser:appuser /workspace
USER appuser

# CELERY_CONCURRENCY is expanded by sh at container start (default 2).
# The dedicated DLQ consumer lives in the `dlq` compose profile (-Q dlq);
# keep >=2 here if CLASSIFY_USE_CHORDS=true (the chord parent blocks a slot).
CMD ["sh", "-c", "celery -A app.tasks.worker.celery_app worker --loglevel=info -Q transactions --concurrency=${CELERY_CONCURRENCY:-2}"]
