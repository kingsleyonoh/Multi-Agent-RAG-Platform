"""Secret and error sanitization utilities.

Redacts credentials, API keys, bearer tokens, and connection-string
passwords from error messages and structured log events so sensitive
data never leaks into HTTP responses, health probes, or log streams.
"""

from __future__ import annotations

import re
from typing import Any

# URL credentials: scheme://user:pass@host -> scheme://***:***@host
# Supports SQLAlchemy driver schemes (e.g. postgresql+psycopg2://) and
# passwords containing '@' (greedy match up to the final '@' before host).
_URL_CRED_RE = re.compile(
    r"((?:postgres(?:ql)?(?:\+[a-z0-9_.-]+)?|mysql(?:\+[a-z0-9_.-]+)?|"
    r"rediss?|bolt(?:\+[a-z0-9_.-]+)?|neo4j(?:\+[a-z0-9_.-]+)?|"
    r"https?|amqps?|mongodb(?:\+srv)?)://)"
    r"([^:@/\s]*):([^\s/'\"]+)@",
    re.IGNORECASE,
)

# Bearer tokens in headers or error messages
_BEARER_RE = re.compile(
    r"\bBearer\s+[A-Za-z0-9._\-+/=]{4,}\b",
    re.IGNORECASE,
)

# Common API key formats (OpenAI/OpenRouter sk-..., sk-or-v1-...)
_API_KEY_TOKEN_RE = re.compile(
    r"\bsk-(?:or-v\d+-)?[A-Za-z0-9_\-]{6,}\b",
)

# JSON / dict quoted key-value secrets: "api_key": "secret" or 'password': 'secret'
_JSON_KV_SECRET_RE = re.compile(
    r"""(['"])(api[_-]?key|x[-_]api[-_]key|password|passwd|secret|access[_-]?token|token|authorization|openrouter_api_key|neo4j_password)\1\s*:\s*(['"])(.*?)\3""",
    re.IGNORECASE,
)

# Inline key=value / key: value secrets
_KV_SECRET_RE = re.compile(
    r"\b(api[_-]?key|x[-_]api[-_]key|password|passwd|secret|access[_-]?token|authorization)\s*([=:])\s*['\"]?([^\s,'\";\)\}]+)['\"]?",
    re.IGNORECASE,
)

_MAX_SANITIZE_DEPTH = 6
_MAX_DEPTH_STRING_LEN = 200

_SENSITIVE_LOG_KEYS = frozenset({
    "api_key",
    "x_api_key",
    "x-api-key",
    "authorization",
    "password",
    "passwd",
    "secret",
    "token",
    "access_token",
    "openrouter_api_key",
    "neo4j_password",
})


def sanitize_text(text: str) -> str:
    """Redact credentials, bearer tokens, and secret keys from *text*."""
    if not text:
        return text

    cleaned = _URL_CRED_RE.sub(r"\1***:***@", text)
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _API_KEY_TOKEN_RE.sub("[REDACTED_KEY]", cleaned)
    cleaned = _JSON_KV_SECRET_RE.sub(r"\1\2\1: \3[REDACTED]\3", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", cleaned)
    return cleaned


def sanitize_error_message(
    exc: BaseException,
    *,
    env: str = "production",
    fallback: str = "An upstream service error occurred.",
    max_length: int = 300,
) -> str:
    """Return a safe, client-facing error message for *exc*.

    In ``production``, always returns *fallback* so internal exception
    details are never exposed.  In non-production environments, returns
    the sanitized exception message truncated to *max_length*.
    """
    if env == "production":
        return fallback

    sanitized = sanitize_text(str(exc)).strip()
    if not sanitized:
        return fallback
    if len(sanitized) > max_length:
        return sanitized[: max_length - 3] + "..."
    return sanitized


def _sanitize_value(value: Any, *, _depth: int = 0) -> Any:
    """Recursively scrub secrets from structured log values."""
    if _depth > _MAX_SANITIZE_DEPTH:
        if isinstance(value, str):
            return sanitize_text(value)[:_MAX_DEPTH_STRING_LEN]
        return "[REDACTED_MAX_DEPTH]"
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for k, v in value.items():
            if isinstance(k, str) and k.lower() in _SENSITIVE_LOG_KEYS:
                result[k] = "[REDACTED]"
            else:
                result[k] = _sanitize_value(v, _depth=_depth + 1)
        return result
    if isinstance(value, list):
        return [_sanitize_value(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_value(item, _depth=_depth + 1) for item in value)
    return value


def sanitize_log_event(
    _logger: Any,
    _method_name: str,
    event_dict: dict[str, Any],
) -> dict[str, Any]:
    """Structlog processor that redacts sensitive fields and secret patterns."""
    return _sanitize_value(event_dict)
