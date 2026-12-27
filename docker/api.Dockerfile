FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /workspace
ENV PYTHONPATH=/workspace \
    PATH=/workspace/.venv/bin:$PATH \
    UV_COMPILE_BYTECODE=1

# Locked dependency layer (cached unless pyproject/uv.lock change).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY . .

# Run unprivileged; uploads dir must be writable by that user.
RUN useradd --create-home appuser \
    && mkdir -p /workspace/uploads \
    && chown -R appuser:appuser /workspace
USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
