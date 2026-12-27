"""Fixed-window rate limiting backed by Redis, fail-open on Redis errors.

Limits protect the expensive endpoints (uploads run an LLM pipeline once per
file; login is a credential-stuffing target). Failing open keeps a Redis
outage from taking the whole API down — the limiter is abuse protection,
not a correctness gate, so availability wins.
"""

import logging
import time

import redis
from fastapi import HTTPException, Request

from app.core.config import settings

logger = logging.getLogger("app.core.rate_limit")

_default_client = None


def _client():
    global _default_client
    if _default_client is None:
        _default_client = redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _default_client


def check_rate_limit(identity: str, action: str, limit_per_minute: int, client=None) -> None:
    """Raise 429 when `identity` exceeds `limit_per_minute` for `action`."""
    if not settings.RATE_LIMIT_ENABLED or limit_per_minute <= 0:
        return
    window = int(time.time() // 60)
    key = f"ratelimit:{identity}:{action}:{window}"
    try:
        client = client or _client()
        count = client.incr(key)
        if count == 1:
            client.expire(key, 70)
    except Exception as e:  # fail open
        logger.warning(f"Rate limiter unavailable, failing open: {e}")
        return
    if count > limit_per_minute:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded for {action}. Try again next minute.",
            headers={"Retry-After": str(70 - int(time.time() % 60))},
        )


def identity_of(request: Request) -> str:
    return getattr(request.state, "identity", None) or (
        f"ip:{request.client.host if request.client else 'unknown'}"
    )


def rate_limit_dependency(action: str, limit: int, client_getter=None):
    """Build a FastAPI dependency enforcing a fixed-window limit."""

    def _dependency(request: Request) -> None:
        client = client_getter() if client_getter else None
        check_rate_limit(identity_of(request), action, limit, client=client)

    return _dependency


# Default client used by routes that do not inject their own (auth/webhooks).
def default_client():
    return _client()
