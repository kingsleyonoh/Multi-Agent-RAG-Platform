"""Embedding generator via OpenRouter API.

Sends bounded text batches to the OpenRouter embeddings endpoint and
returns vectors.  Uses ``httpx`` for async HTTP with explicit timeouts,
redirect protection, and transient-only retries.

Usage::

    from src.ingestion.embedder import embed_texts

    vectors = await embed_texts(
        texts=["hello", "world"],
        base_url=settings.OPENROUTER_BASE_URL,
        api_key=settings.OPENROUTER_API_KEY,
        model=settings.EMBEDDING_MODEL,
    )
"""

from __future__ import annotations

import httpx
import structlog
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from src.lib.sanitize import sanitize_text

logger = structlog.get_logger(__name__)

DEFAULT_EMBED_BATCH_SIZE = 100
_EMBED_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)


class _RetryableEmbeddingError(RuntimeError):
    """Transient embedding API failure eligible for retry."""


def _is_retryable(exc: BaseException) -> bool:
    """Retry only transient network/timeout/429/5xx errors, never 4xx."""
    return isinstance(exc, (_RetryableEmbeddingError, httpx.TransportError, httpx.TimeoutException))


_embed_retry = retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    reraise=True,
)


@_embed_retry
async def _embed_batch(
    batch: list[str],
    *,
    url: str,
    api_key: str,
    model: str,
) -> list[list[float]]:
    """Embed a single bounded batch of texts."""
    async with httpx.AsyncClient(
        timeout=_EMBED_TIMEOUT,
        follow_redirects=False,
    ) as client:
        resp = await client.post(
            url,
            json={"input": batch, "model": model},
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )

    if resp.status_code == 429 or resp.status_code >= 500:
        logger.warning(
            "embedding_api_transient_error",
            status=resp.status_code,
            body=sanitize_text(resp.text[:300]),
        )
        raise _RetryableEmbeddingError(
            f"Embedding API failed with status {resp.status_code}"
        )

    if resp.status_code != 200:
        logger.error(
            "embedding_api_error",
            status=resp.status_code,
            body=sanitize_text(resp.text[:300]),
        )
        raise RuntimeError(
            f"Embedding API failed with status {resp.status_code}"
        )

    data = resp.json()
    try:
        items = sorted(data["data"], key=lambda x: x["index"])
        return [item["embedding"] for item in items]
    except (KeyError, TypeError) as exc:
        raise RuntimeError(f"Unexpected embedding response shape: {exc}") from exc


async def embed_texts(
    texts: list[str],
    *,
    base_url: str,
    api_key: str,
    model: str,
    batch_size: int = DEFAULT_EMBED_BATCH_SIZE,
) -> list[list[float]]:
    """Generate embeddings for *texts* via the OpenRouter API in bounded batches.

    Args:
        texts: List of strings to embed.
        base_url: OpenRouter base URL (e.g. ``https://openrouter.ai/api/v1``).
        api_key: API key for authentication.
        model: Embedding model identifier.
        batch_size: Maximum texts per HTTP request (default 100).

    Returns:
        List of embedding vectors (each a list of floats).

    Raises:
        RuntimeError: On API error or unexpected response shape.
    """
    if not texts:
        return []

    safe_batch_size = max(1, batch_size)
    url = f"{base_url.rstrip('/')}/embeddings"

    all_embeddings: list[list[float]] = []
    for idx in range(0, len(texts), safe_batch_size):
        batch = texts[idx : idx + safe_batch_size]
        vectors = await _embed_batch(
            batch,
            url=url,
            api_key=api_key,
            model=model,
        )
        all_embeddings.extend(vectors)

    return all_embeddings
