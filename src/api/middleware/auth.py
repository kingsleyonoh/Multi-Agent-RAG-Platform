"""API key authentication dependency.

Validates ``X-API-Key`` header against the configured key list using
constant-time comparison and extracts the optional ``X-User-Id`` header
for per-user cost tracking.

Fails closed when no valid API keys are configured or when default
development placeholder keys are used in production.

Usage::

    from src.api.middleware.auth import require_api_key

    @router.get("/protected")
    async def protected(auth: dict = Depends(require_api_key)):
        user_id = auth["user_id"]
        ...
"""

from __future__ import annotations

import hmac
import re

from fastapi import HTTPException, Request

from src.config import get_settings

# Placeholder keys that must never be accepted in production.
_INSECURE_PROD_KEYS = frozenset({
    "dev-key-1",
    "test",
    "test-key",
    "changeme",
    "default",
    "secret",
})

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_USER_ID_LEN = 128


def _get_valid_api_keys(settings) -> list[str]:
    """Return configured non-empty API keys, enforcing production hygiene."""
    raw = getattr(settings, "API_KEYS", "") or ""
    keys = [k.strip() for k in raw.split(",") if k.strip()]

    if getattr(settings, "is_production", False):
        keys = [k for k in keys if k.lower() not in _INSECURE_PROD_KEYS]

    return keys


def _constant_time_key_matches(api_key: str, valid_keys: list[str]) -> bool:
    """Compare *api_key* against every key in *valid_keys* without short-circuiting.

    Encodes operands as UTF-8 bytes so non-ASCII header values never raise
    ``TypeError`` in ``hmac.compare_digest``.
    """
    candidate_bytes = api_key.encode("utf-8")
    matched = False
    for valid in valid_keys:
        matched |= hmac.compare_digest(candidate_bytes, valid.encode("utf-8"))
    return matched


def is_valid_api_key(api_key: str, settings=None) -> bool:
    """Return True iff *api_key* matches a configured valid API key."""
    cleaned = (api_key or "").strip()
    if not cleaned:
        return False
    if settings is None:
        settings = get_settings()
    valid_keys = _get_valid_api_keys(settings)
    if not valid_keys:
        return False
    return _constant_time_key_matches(cleaned, valid_keys)


async def require_api_key(request: Request) -> dict:
    """FastAPI dependency — reject requests without a valid API key.

    Returns
    -------
    dict
        ``{"api_key": str, "user_id": str}`` on success.

    Raises
    ------
    HTTPException 401
        ``X-API-Key`` header is missing.
    HTTPException 503
        Server authentication is misconfigured (fail-closed).
    HTTPException 403
        ``X-API-Key`` value is not in the configured ``API_KEYS``.
    """
    api_key = (request.headers.get("X-API-Key") or "").strip()

    if not api_key:
        raise HTTPException(
            status_code=401,
            detail={
                "error": {
                    "code": "MISSING_API_KEY",
                    "message": "X-API-Key header is required.",
                },
            },
        )

    settings = get_settings()
    valid_keys = _get_valid_api_keys(settings)

    # Fail closed if no valid keys are configured (e.g. empty API_KEYS or
    # default dev key left in production).
    if not valid_keys:
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "code": "AUTH_MISCONFIGURED",
                    "message": "Authentication is not configured.",
                },
            },
        )

    if not _constant_time_key_matches(api_key, valid_keys):
        raise HTTPException(
            status_code=403,
            detail={
                "error": {
                    "code": "INVALID_API_KEY",
                    "message": "The provided API key is not valid.",
                },
            },
        )

    raw_user_id = (request.headers.get("X-User-Id") or "").strip()
    clean_user_id = _CONTROL_CHARS_RE.sub("", raw_user_id)[:_MAX_USER_ID_LEN]
    user_id = clean_user_id or "anonymous"

    return {"api_key": api_key, "user_id": user_id}
