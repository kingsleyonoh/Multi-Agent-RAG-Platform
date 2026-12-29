"""Vector search via pgvector cosine similarity.

Usage::

    from src.retrieval.vector_search import search

    results = await search(
        query_embedding=[0.1, ...],
        session=db_session,
        top_k=10,
        threshold=0.7,
    )
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Chunk, Document

logger = structlog.get_logger(__name__)

_MAX_TOP_K = 100
_MAX_DOCUMENT_IDS = 100


@dataclass(frozen=True, slots=True)
class SearchResult:
    """A single search result with relevance metadata."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    content: str
    score: float
    document_title: str
    document_source: str


def _validate_embedding(query_embedding: list[float]) -> list[float]:
    """Validate that *query_embedding* is a non-empty list of finite floats."""
    if not query_embedding:
        raise ValueError("query_embedding must be non-empty")

    validated: list[float] = []
    for val in query_embedding:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ValueError("query_embedding must contain only finite numbers")
        validated.append(float(val))
    return validated


async def search(
    *,
    query_embedding: list[float],
    session: AsyncSession,
    top_k: int = 10,
    threshold: float = 0.7,
    document_ids: list[uuid.UUID] | None = None,
) -> list[SearchResult]:
    """Run a parameterized cosine similarity search against chunk embeddings.

    Args:
        query_embedding: The query embedding vector.
        session: SQLAlchemy async session.
        top_k: Maximum number of results (clamped to [1, 100]).
        threshold: Minimum similarity score (clamped to [0.0, 1.0]).
        document_ids: Optional filter to specific documents (capped at 100).

    Returns:
        List of :class:`SearchResult` ordered by descending similarity.
    """
    safe_embedding = _validate_embedding(query_embedding)
    safe_top_k = max(1, min(int(top_k), _MAX_TOP_K))
    safe_threshold = max(0.0, min(float(threshold), 1.0))

    distance_expr = Chunk.embedding.cosine_distance(safe_embedding)
    similarity_expr = 1 - distance_expr

    stmt = (
        select(
            Chunk.id,
            Chunk.document_id,
            Chunk.content,
            similarity_expr.label("score"),
            Document.title,
            Document.source,
        )
        .join(Document, Chunk.document_id == Document.id)
        .where(similarity_expr >= safe_threshold)
        .order_by(distance_expr)
        .limit(safe_top_k)
    )

    if document_ids:
        stmt = stmt.where(Chunk.document_id.in_(document_ids[:_MAX_DOCUMENT_IDS]))

    result = await session.execute(stmt)
    rows = result.all()

    return [
        SearchResult(
            chunk_id=row[0],
            document_id=row[1],
            content=row[2],
            score=float(row[3]),
            document_title=row[4],
            document_source=row[5],
        )
        for row in rows
    ]
