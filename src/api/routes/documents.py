"""Document API endpoints.

Provides CRUD operations for documents including bounded file upload,
SSRF-protected URL ingestion, listing with cursor pagination, and deletion.

Usage::

    from src.api.routes.documents import router
    app.include_router(router)
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies import get_db_session, get_settings_dep
from src.api.middleware.auth import require_api_key
from src.config import Settings
from src.db.models import Document
from src.ingestion.pipeline import ingest_document
from src.lib.sanitize import sanitize_error_message

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/documents", tags=["documents"])

_UPLOAD_READ_CHUNK_BYTES = 64 * 1024  # 64 KB
_MAX_METADATA_KEYS = 50
_MAX_METADATA_JSON_BYTES = 16 * 1024
_FILENAME_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


# ── Request / Response schemas ─────────────────────────────────


class UrlIngestRequest(BaseModel):
    """Body for URL-based ingestion."""

    url: str = Field(..., min_length=1, max_length=2048)
    title: str | None = Field(default=None, max_length=500)
    metadata: dict = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def _validate_metadata(cls, value: dict) -> dict:
        if len(value) > _MAX_METADATA_KEYS:
            raise ValueError(f"metadata cannot exceed {_MAX_METADATA_KEYS} keys")
        encoded = json.dumps(value, default=str).encode("utf-8")
        if len(encoded) > _MAX_METADATA_JSON_BYTES:
            raise ValueError(
                f"metadata payload exceeds {_MAX_METADATA_JSON_BYTES} bytes"
            )
        return value


class DocumentResponse(BaseModel):
    """Single document response."""

    id: uuid.UUID
    title: str
    source: str
    status: str
    chunk_count: int
    content_hash: str
    metadata: dict
    created_at: str

    model_config = {"from_attributes": True}


class DocumentListResponse(BaseModel):
    """Paginated document list."""

    items: list[DocumentResponse]
    next_cursor: str | None = None
    total: int


# ── Helpers ────────────────────────────────────────────────────


def _sanitize_filename(filename: str | None) -> str:
    """Strip path traversal components and control characters from *filename*."""
    base = os.path.basename((filename or "").replace("\\", "/"))
    cleaned = _FILENAME_CONTROL_RE.sub("", base).strip()
    return (cleaned or "untitled.txt")[:255]


def _detect_extractor(filename: str):
    """Return the correct extractor based on file extension."""
    name = (filename or "").lower()
    if name.endswith(".pdf"):
        return "pdf"
    if name.endswith(".md"):
        return "markdown"
    return "text"


async def _read_bounded_upload(file: UploadFile, max_bytes: int) -> bytes:
    """Read an uploaded file in bounded chunks, rejecting payloads > *max_bytes*."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file exceeds maximum allowed size of {max_bytes} bytes.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _extract_content(
    file_bytes: bytes,
    filename: str,
    *,
    max_bytes: int = 10 * 1024 * 1024,
    max_pages: int = 200,
) -> str:
    """Extract text content from uploaded file bytes off the event loop."""
    ext_type = _detect_extractor(filename)

    if ext_type == "pdf":
        from src.ingestion.extractors.pdf import extract

        return await asyncio.to_thread(
            extract,
            file_bytes,
            max_bytes=max_bytes,
            max_pages=max_pages,
        )
    if ext_type == "markdown":
        from src.ingestion.extractors.markdown import extract

        return await asyncio.to_thread(
            extract,
            file_bytes.decode("utf-8", errors="replace"),
        )

    from src.ingestion.extractors.text import extract

    return await asyncio.to_thread(
        extract,
        file_bytes.decode("utf-8", errors="replace"),
    )


# ── Endpoints ──────────────────────────────────────────────────


@router.post("", status_code=201)
async def upload_document(
    file: UploadFile = File(...),
    title: str | None = Query(default=None, max_length=500),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings_dep),
    auth: dict = Depends(require_api_key),
) -> dict:
    """Upload a file for ingestion.

    The full pipeline (extract → chunk → embed → store) runs inline with
    strict payload bounds and thread-offloaded parsing.
    """
    max_upload_bytes = getattr(settings, "MAX_UPLOAD_BYTES", 10 * 1024 * 1024)
    max_pdf_pages = getattr(settings, "MAX_PDF_PAGES", 200)
    env = getattr(settings, "ENV", "production")

    content_bytes = await _read_bounded_upload(file, max_upload_bytes)
    filename = _sanitize_filename(file.filename)

    try:
        text_content = await _extract_content(
            content_bytes,
            filename,
            max_bytes=max_upload_bytes,
            max_pages=max_pdf_pages,
        )
    except ValueError as exc:
        msg = str(exc)
        status_code = 413 if "DOCUMENT_TOO_LARGE" in msg else 400
        raise HTTPException(
            status_code=status_code,
            detail=sanitize_error_message(
                exc,
                env=env,
                fallback="Document could not be processed.",
            ),
        ) from exc

    try:
        doc_id = await ingest_document(
            title=title or filename,
            source="upload",
            content=text_content,
            metadata={"filename": filename, "user_id": auth["user_id"]},
            session=session,
            settings=settings,
        )
        await session.commit()
    except ValueError as exc:
        msg = str(exc)
        status_code = (
            413 if ("DOCUMENT_TOO_LARGE" in msg or "TOO_MANY_CHUNKS" in msg) else 400
        )
        raise HTTPException(
            status_code=status_code,
            detail=sanitize_error_message(
                exc,
                env=env,
                fallback="Document exceeds allowed ingestion limits.",
            ),
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=502,
            detail=sanitize_error_message(
                exc,
                env=env,
                fallback="Upstream embedding service failed.",
            ),
        ) from exc

    logger.info("document_uploaded", doc_id=str(doc_id), filename=filename)
    return {
        "id": str(doc_id),
        "title": title or filename,
        "filename": filename,
        "size": len(content_bytes),
        "status": "embedded",
    }


@router.post("/url", status_code=201)
async def ingest_url(
    body: UrlIngestRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings_dep),
    auth: dict = Depends(require_api_key),
) -> dict:
    """Ingest a document from a validated public URL."""
    from src.ingestion.extractors.url import extract

    max_url_bytes = getattr(settings, "MAX_URL_RESPONSE_BYTES", 5 * 1024 * 1024)
    env = getattr(settings, "ENV", "production")

    try:
        text_content = await extract(body.url, max_bytes=max_url_bytes)
    except ValueError as exc:
        msg = str(exc)
        status_code = 413 if "DOCUMENT_TOO_LARGE" in msg else 400
        raise HTTPException(
            status_code=status_code,
            detail=sanitize_error_message(
                exc,
                env=env,
                fallback="Failed to extract content from the provided URL.",
            ),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=sanitize_error_message(
                exc,
                env=env,
                fallback="Failed to fetch content from the provided URL.",
            ),
        ) from exc

    try:
        doc_id = await ingest_document(
            title=body.title or body.url,
            source="url",
            content=text_content,
            metadata={**body.metadata, "url": body.url, "user_id": auth["user_id"]},
            session=session,
            settings=settings,
        )
        await session.commit()
    except ValueError as exc:
        msg = str(exc)
        status_code = (
            413 if ("DOCUMENT_TOO_LARGE" in msg or "TOO_MANY_CHUNKS" in msg) else 400
        )
        raise HTTPException(
            status_code=status_code,
            detail=sanitize_error_message(
                exc,
                env=env,
                fallback="Document exceeds allowed ingestion limits.",
            ),
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=502,
            detail=sanitize_error_message(
                exc,
                env=env,
                fallback="Upstream embedding service failed.",
            ),
        ) from exc

    return {
        "id": str(doc_id),
        "title": body.title or body.url,
        "source": "url",
        "status": "embedded",
    }


@router.get("")
async def list_documents(
    cursor: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    status: Annotated[str | None, Query(max_length=64)] = None,
    source: Annotated[str | None, Query(max_length=64)] = None,
    session: AsyncSession = Depends(get_db_session),
    auth: dict = Depends(require_api_key),
) -> dict:
    """List documents with cursor-based pagination."""
    from src.lib.pagination import clamp_limit

    actual_limit = clamp_limit(limit)

    # Count total
    count_stmt = select(func.count()).select_from(Document)
    if status:
        count_stmt = count_stmt.where(Document.status == status)
    if source:
        count_stmt = count_stmt.where(Document.source == source)
    total = (await session.execute(count_stmt)).scalar() or 0

    # Fetch documents
    stmt = select(Document).order_by(Document.created_at.desc()).limit(actual_limit)
    if status:
        stmt = stmt.where(Document.status == status)
    if source:
        stmt = stmt.where(Document.source == source)
    if cursor:
        try:
            cursor_id = uuid.UUID(cursor)
            stmt = stmt.where(Document.id < cursor_id)
        except ValueError:
            pass

    result = await session.execute(stmt)
    docs = result.scalars().all()

    items = [
        {
            "id": str(d.id),
            "title": d.title,
            "source": d.source,
            "status": d.status,
            "chunk_count": d.chunk_count,
            "content_hash": d.content_hash,
            "metadata": d.doc_metadata or {},
            "created_at": str(d.created_at),
        }
        for d in docs
    ]

    next_cursor = str(docs[-1].id) if len(docs) == actual_limit else None

    return {
        "items": items,
        "next_cursor": next_cursor,
        "total": total,
    }


@router.get("/{doc_id}")
async def get_document(
    doc_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    auth: dict = Depends(require_api_key),
) -> dict:
    """Get a single document by ID."""
    result = await session.execute(select(Document).where(Document.id == doc_id))
    doc = result.scalar_one_or_none()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found")
    return {
        "id": str(doc.id),
        "title": doc.title,
        "source": doc.source,
        "status": doc.status,
        "chunk_count": doc.chunk_count,
        "content_hash": doc.content_hash,
        "metadata": doc.doc_metadata or {},
        "created_at": str(doc.created_at),
    }


@router.delete("/{doc_id}", status_code=204)
async def delete_document(
    doc_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    auth: dict = Depends(require_api_key),
) -> None:
    """Delete a document and its chunks."""
    result = await session.execute(select(Document).where(Document.id == doc_id))
    doc = result.scalar_one_or_none()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found")
    await session.delete(doc)
    await session.commit()
    logger.info("document_deleted", doc_id=str(doc_id))
