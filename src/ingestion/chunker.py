"""Recursive character text chunker.

Splits text into chunks of approximately ``chunk_size`` characters
with ``overlap`` characters shared between adjacent chunks.  Splits
recursively on paragraph breaks, then newlines, then sentences, then
spaces, falling back to bounded hard slicing.

Usage::

    from src.ingestion.chunker import chunk_text

    chunks = chunk_text(text, chunk_size=512, overlap=50)
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ChunkResult:
    """A single chunk produced by :func:`chunk_text`."""

    content: str
    index: int
    token_count: int


_SEPARATORS = ["\n\n", "\n", ". ", " "]


def _approx_token_count(text: str) -> int:
    """Rough token estimate: ~4 chars per token (GPT-family heuristic)."""
    return max(1, len(text) // 4)


def _hard_split(text: str, chunk_size: int, overlap: int) -> list[str]:
    """Slice *text* into bounded pieces of <= *chunk_size* chars."""
    step = max(1, chunk_size - overlap)
    return [text[i : i + chunk_size] for i in range(0, len(text), step)]


def _split_text(
    text: str,
    chunk_size: int,
    overlap: int,
    *,
    sep_index: int = 0,
) -> list[str]:
    """Recursively split *text* into pieces of <= *chunk_size* chars."""
    if len(text) <= chunk_size:
        return [text]

    # Find the next separator that splits *text*
    chosen_sep: str | None = None
    chosen_idx = sep_index
    parts: list[str] = []
    for idx in range(sep_index, len(_SEPARATORS)):
        sep = _SEPARATORS[idx]
        candidate_parts = text.split(sep)
        if len(candidate_parts) > 1:
            chosen_sep = sep
            chosen_idx = idx
            parts = candidate_parts
            break

    if chosen_sep is None:
        return _hard_split(text, chunk_size, overlap)

    # Recursively break down any individual piece that exceeds chunk_size
    normalized_parts: list[str] = []
    for part in parts:
        if len(part) > chunk_size:
            normalized_parts.extend(
                _split_text(
                    part,
                    chunk_size,
                    overlap,
                    sep_index=chosen_idx + 1,
                )
            )
        else:
            normalized_parts.append(part)

    # Merge normalized parts into chunks of <= chunk_size
    chunks: list[str] = []
    current = normalized_parts[0]
    for part in normalized_parts[1:]:
        candidate = current + chosen_sep + part
        if len(candidate) <= chunk_size:
            current = candidate
        else:
            chunks.append(current)
            if overlap > 0 and len(current) > overlap:
                overlapped = current[-overlap:] + chosen_sep + part
                if len(overlapped) <= chunk_size:
                    current = overlapped
                else:
                    current = part
            else:
                current = part
    if current:
        chunks.append(current)

    return chunks


def chunk_text(
    text: str,
    chunk_size: int = 512,
    overlap: int = 50,
    *,
    max_chunks: int | None = None,
) -> list[ChunkResult]:
    """Split *text* into overlapping chunks.

    Args:
        text: The full document text.
        chunk_size: Target maximum characters per chunk (must be >= 1).
        overlap: Characters to overlap between chunks (0 <= overlap < chunk_size).
        max_chunks: Optional upper bound on generated chunks.

    Returns:
        List of :class:`ChunkResult` in order.

    Raises:
        ValueError: If *text* is empty, chunk parameters are invalid,
            or chunk count exceeds *max_chunks*.
    """
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap must satisfy 0 <= overlap < chunk_size")
    if max_chunks is not None and max_chunks < 1:
        raise ValueError("max_chunks must be >= 1")

    if not text.strip():
        raise ValueError("EMPTY_DOCUMENT")

    raw_chunks = [
        c for c in _split_text(text.strip(), chunk_size, overlap)
        if c.strip()
    ]
    if max_chunks is not None and len(raw_chunks) > max_chunks:
        raise ValueError(
            f"TOO_MANY_CHUNKS: document produced {len(raw_chunks)} chunks (max {max_chunks})"
        )

    return [
        ChunkResult(
            content=c,
            index=i,
            token_count=_approx_token_count(c),
        )
        for i, c in enumerate(raw_chunks)
    ]
