"""Authentication: local per-user JWTs (register/login) with optional OIDC.

Modes (first match wins per request):
1. ``Authorization: Bearer <jwt>`` — verified locally (HS256 with
   ``JWT_SECRET``) or against an OIDC provider's JWKS when
   ``OIDC_JWKS_URL`` is configured (RS256, issuer/audience enforced when set).
   OIDC subjects are auto-provisioned as shadow users on first sight.
2. ``X-API-Key: <API_KEY>`` — shared service key (legacy/automation). Acts
   unscoped (no job ownership), like the original API-key gate.
3. Open dev mode — when neither REQUIRE_AUTH nor API_KEY is set, requests
   proceed unauthenticated (existing local-dev behaviour). ``REQUIRE_AUTH``
   or a configured ``API_KEY`` make this mode fail closed with 401.

Passwords use PBKDF2-HMAC-SHA256 (600k iterations, per OWASP guidance) from
the standard library, so no native password-hashing dependency is needed.
"""

import base64
import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.models.user import User

logger = logging.getLogger("app.core.security")

_DEV_SECRET = "dev-only-insecure-jwt-secret-change-me"
_PBKDF2_ITERATIONS = 600_000


def jwt_secret() -> str:
    if settings.JWT_SECRET:
        return settings.JWT_SECRET
    if settings.API_KEY:
        return settings.API_KEY
    if settings.REQUIRE_AUTH:
        return ""  # misconfigured: issuing/verifying must fail closed
    return _DEV_SECRET


# ---------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        _PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode(),
        base64.b64encode(digest).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt_b64, digest_b64 = stored.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), base64.b64decode(salt_b64), int(iterations)
        )
        return secrets.compare_digest(candidate, base64.b64decode(digest_b64))
    except Exception:
        return False


# --------------------------------------------------------------------- JWT
def create_access_token(user: User) -> str:
    secret = jwt_secret()
    if not secret:
        raise ValueError("JWT_SECRET (or API_KEY) is not configured")
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "iat": now,
        "exp": now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


_jwks_client: Any = None


def _decode_token(token: str) -> dict:
    """Verify a bearer token locally or via OIDC JWKS. Raises ValueError."""
    if settings.OIDC_JWKS_URL:
        global _jwks_client
        if _jwks_client is None:
            _jwks_client = jwt.PyJWKClient(settings.OIDC_JWKS_URL)
        signing_key = _jwks_client.get_signing_key_from_jwt(token)
        options = {"require": ["exp", "sub"]}
        decode_kwargs: dict[str, Any] = {
            "key": signing_key,
            "algorithms": ["RS256"],
            "options": options,
        }
        if settings.OIDC_ISSUER:
            decode_kwargs["issuer"] = settings.OIDC_ISSUER
        if settings.OIDC_AUDIENCE:
            decode_kwargs["audience"] = settings.OIDC_AUDIENCE
        return jwt.decode(token, **decode_kwargs)

    secret = jwt_secret()
    if not secret:
        raise ValueError("JWT_SECRET is not configured")
    return jwt.decode(
        token,
        secret,
        algorithms=["HS256"],
        options={"require": ["exp", "sub"]},
    )


def _user_from_subject(db: Session, payload: dict) -> User:
    subject = str(payload.get("sub", ""))
    user: Optional[User] = None
    try:
        user = db.query(User).filter(User.id == UUID(subject)).first()
    except (ValueError, AttributeError):
        user = None
    if user is None and payload.get("email"):
        user = db.query(User).filter(User.email == str(payload["email"]).lower()).first()
    if user is None and settings.OIDC_JWKS_URL:
        # First sight of an OIDC subject: provision a shadow user.
        email = str(payload.get("email") or f"{subject}@oidc.local").lower()
        user = User(email=email, password_hash="", external_subject=subject)
        db.add(user)
        db.commit()
        db.refresh(user)
        logger.info("Auto-provisioned OIDC user", extra={"user_id": str(user.id)})
    if user is None:
        raise ValueError("Token subject does not match any user")
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> Optional[User]:
    """FastAPI dependency. Returns the user, or None for service-key/dev mode.

    Also accepts ``?access_token=`` (used by the SSE endpoint, where browser
    EventSource cannot set headers; fetch-streaming clients should prefer
    the Authorization header).
    """
    auth_header = request.headers.get("authorization", "")
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    elif request.query_params.get("access_token"):
        token = request.query_params["access_token"]

    if token:
        try:
            payload = _decode_token(token)
            user = _user_from_subject(db, payload)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=401, detail=f"Invalid access token: {e}") from e
        request.state.current_user = user
        request.state.user_id = user.id
        request.state.identity = f"user:{user.id}"
        return user

    request.state.current_user = None
    request.state.user_id = None
    request.state.identity = f"ip:{request.client.host if request.client else 'unknown'}"

    if settings.API_KEY:
        if request.headers.get("x-api-key") != settings.API_KEY:
            raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key header")
        request.state.identity = "service-api-key"
        return None

    if settings.REQUIRE_AUTH:
        raise HTTPException(status_code=401, detail="Authentication required")

    return None


def require_user(request: Request) -> User:
    """For endpoints that always need an identity (export-my-data etc.)."""
    user = getattr(request.state, "current_user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user
