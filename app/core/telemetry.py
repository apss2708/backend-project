"""Optional Sentry + OpenTelemetry wiring. Everything is fail-safe:
when the DSN / OTEL_ENABLED are unset this module is a no-op, and any
setup error logs a warning instead of crashing the app.
"""

import logging
from typing import Any, Optional

from app.core.config import settings

logger = logging.getLogger("app.core.telemetry")


def init_sentry() -> bool:
    if not settings.SENTRY_DSN:
        return False
    try:
        import sentry_sdk

        sentry_sdk.init(
            dsn=settings.SENTRY_DSN,
            environment=settings.SENTRY_ENVIRONMENT,
            traces_sample_rate=0.1,
        )
        logger.info("Sentry initialized")
        return True
    except Exception as e:  # pragma: no cover - config-dependent
        logger.warning(f"Sentry init failed, continuing without it: {e}")
        return False


def _build_tracer_provider():
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": settings.OTEL_SERVICE_NAME})
    provider = TracerProvider(resource=resource)
    endpoint = settings.OTEL_EXPORTER_OTLP_ENDPOINT or "http://localhost:4318/v1/traces"
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)
    return provider


def init_tracing(app: Optional[Any] = None) -> bool:
    if not settings.OTEL_ENABLED:
        return False
    try:
        _build_tracer_provider()
        if app is not None:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            FastAPIInstrumentor.instrument_app(app)
        logger.info("OpenTelemetry tracing initialized")
        return True
    except Exception as e:  # pragma: no cover - config-dependent
        logger.warning(f"OpenTelemetry init failed, continuing without it: {e}")
        return False


def current_tracer(name: str = "app"):
    from opentelemetry import trace

    return trace.get_tracer(name)
