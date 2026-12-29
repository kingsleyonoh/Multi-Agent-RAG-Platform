"""Rate limiting middleware — fixed-window Redis counter.

Uses ``INCR`` + ``EXPIRE`` per hashed identity, normalized route
pattern, and minute bucket to enforce per-endpoint limits from PRD §8b.
Fails open when Redis is unreachable or times out so the API degrades
gracefully.

Public API
----------
RateLimitMiddleware  — Starlette ``BaseHTTPMiddleware`` subclass.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse

from src.api.middleware.auth import is_valid_api_key
from src.config import get_settings
from src.db.redis import get_client

logger = logging.getLogger(__name__)

# Maximum time to wait for Redis rate-limit operations before failing open.
_REDIS_TIMEOUT_SECONDS: float = 2.0


# ── Per-endpoint rate limits (PRD §8b) ──────────────────────────
# Key = (HTTP method, compiled path regex, normalized bucket label, limit/min).
# Order matters — first match wins.  Default fallback at the end.

_RATE_LIMITS: list[tuple[str, re.Pattern[str], str, int]] = [
    ("POST",   re.compile(r"^/api/chat$"),                    "POST:/api/chat",                   60),
    ("POST",   re.compile(r"^/api/chat/sync$"),               "POST:/api/chat/sync",              30),
    ("POST",   re.compile(r"^/api/documents$"),               "POST:/api/documents",              20),
    ("POST",   re.compile(r"^/api/documents/url$"),           "POST:/api/documents/url",          10),
    ("GET",    re.compile(r"^/api/documents$"),               "GET:/api/documents",              100),
    ("GET",    re.compile(r"^/api/documents/[^/]+$"),         "GET:/api/documents/:id",          100),
    ("DELETE", re.compile(r"^/api/documents/[^/]+$"),         "DELETE:/api/documents/:id",        20),
    ("POST",   re.compile(r"^/api/search$"),                  "POST:/api/search",                200),
    ("GET",    re.compile(r"^/api/conversations$"),           "GET:/api/conversations",          100),
    ("GET",    re.compile(r"^/api/conversations/[^/]+$"),     "GET:/api/conversations/:id",      100),
    ("DELETE", re.compile(r"^/api/conversations/[^/]+$"),     "DELETE:/api/conversations/:id",    20),
    ("GET",    re.compile(r"^/api/graph/"),                   "GET:/api/graph/*",                 50),
    ("POST",   re.compile(r"^/api/prompts$"),                 "POST:/api/prompts",                20),
    ("GET",    re.compile(r"^/api/prompts$"),                 "GET:/api/prompts",                100),
    ("PUT",    re.compile(r"^/api/prompts/[^/]+$"),           "PUT:/api/prompts/:id",             20),
    ("GET",    re.compile(r"^/api/metrics/"),                 "GET:/api/metrics/*",               30),
    ("GET",    re.compile(r"^/api/cache/stats$"),             "GET:/api/cache/stats",             30),
]

_DEFAULT_LIMIT = 60  # fallback for unmatched routes

# Routes exempt from rate limiting
_EXEMPT_PATHS = {"/api/health"}


def _match_rule(method: str, path: str) -> tuple[str, int]:
    """Return ``(normalized_route_key, limit_per_minute)`` for *method* + *path*."""
    upper_method = method.upper()
    for rule_method, pattern, route_key, limit in _RATE_LIMITS:
        if upper_method == rule_method and pattern.match(path):
            return route_key, limit
    return f"{upper_method}:other", _DEFAULT_LIMIT


def _get_limit(method: str, path: str) -> int:
    """Return the per-minute limit for the given method + path."""
    _, limit = _match_rule(method, path)
    return limit


def _hash_identity(raw_identity: str) -> str:
    """Hash API key / client identifier so raw secrets never appear in Redis keys."""
    return hashlib.sha256(raw_identity.encode("utf-8")).hexdigest()[:24]


def _get_redis_client():
    """Return the shared Redis async client.

    Separated for easy patching in unit tests.
    """
    settings = get_settings()
    return get_client(settings.REDIS_URL)


def _is_valid_rate_limit_key(api_key: str) -> bool:
    """Return True only when *api_key* is a configured valid API key.

    Fails closed to IP-based bucketing if settings cannot be loaded so
    attackers cannot bypass IP limits or flood Redis with random keys.
    """
    if not api_key:
        return False
    try:
        return is_valid_api_key(api_key)
    except Exception:  # noqa: BLE001
        return False


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Fixed-window rate limiter backed by Redis ``INCR`` + ``EXPIRE``."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint,
    ) -> Response:
        path = request.url.path

        # Exempt paths bypass rate limiting entirely
        if path in _EXEMPT_PATHS:
            return await call_next(request)

        method = request.method
        route_key, limit = _match_rule(method, path)

        api_key = (request.headers.get("X-API-Key") or "").strip()
        if api_key and _is_valid_rate_limit_key(api_key):
            identity = f"key:{_hash_identity(api_key)}"
        else:
            client_host = request.client.host if request.client else "unknown"
            identity = f"ip:{_hash_identity(client_host)}"

        minute_bucket = int(time.time()) // 60
        redis_key = f"ratelimit:{identity}:{route_key}:{minute_bucket}"

        try:
            redis = _get_redis_client()
            count = await asyncio.wait_for(
                redis.incr(redis_key),
                timeout=_REDIS_TIMEOUT_SECONDS,
            )

            ttl = await asyncio.wait_for(
                redis.ttl(redis_key),
                timeout=_REDIS_TIMEOUT_SECONDS,
            )
            if count == 1 or ttl < 0:
                await asyncio.wait_for(
                    redis.expire(redis_key, 60),
                    timeout=_REDIS_TIMEOUT_SECONDS,
                )
                ttl = 60

            reset_at = int(time.time()) + max(ttl, 0)
            remaining = max(limit - count, 0)

        except Exception:  # noqa: BLE001
            logger.warning(
                "Redis unavailable for rate limiting — failing open",
                exc_info=True,
            )
            # Fail-open: let the request through without headers
            return await call_next(request)

        # Build rate-limit headers
        headers = {
            "X-RateLimit-Limit": str(limit),
            "X-RateLimit-Remaining": str(remaining),
            "X-RateLimit-Reset": str(reset_at),
        }

        if count > limit:
            return JSONResponse(
                status_code=429,
                content={
                    "error": {
                        "code": "RATE_LIMIT_EXCEEDED",
                        "message": f"Rate limit of {limit}/min exceeded. Try again later.",
                    },
                },
                headers={**headers, "Retry-After": str(max(ttl, 1))},
            )

        # Under limit — proceed and add headers to the response
        response = await call_next(request)
        for key, value in headers.items():
            response.headers[key] = value
        return response
