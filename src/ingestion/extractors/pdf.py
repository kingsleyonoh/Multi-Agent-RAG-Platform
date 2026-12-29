"""PDF extractor.

Extracts text from PDF bytes using pdfplumber with bounded size and
page limits.  Raises if the document appears to be scanned / contains
no extractable text.

Usage::

    from src.ingestion.extractors.pdf import extract

    text = extract(pdf_bytes)
"""

from __future__ import annotations

import io

import pdfplumber

DEFAULT_MAX_PDF_BYTES = 10 * 1024 * 1024  # 10 MB
DEFAULT_MAX_PDF_PAGES = 200


def extract(
    file_bytes: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_PDF_BYTES,
    max_pages: int = DEFAULT_MAX_PDF_PAGES,
) -> str:
    """Extract text from *file_bytes* (a PDF binary).

    Concatenates text from every page separated by newlines.

    Raises:
        ValueError: If payload exceeds size/page caps or no text could
            be extracted (likely scanned image).
    """
    if len(file_bytes) > max_bytes:
        raise ValueError(
            f"DOCUMENT_TOO_LARGE: PDF exceeds maximum size of {max_bytes} bytes"
        )

    text_parts: list[str] = []
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        if len(pdf.pages) > max_pages:
            raise ValueError(
                f"DOCUMENT_TOO_LARGE: PDF has {len(pdf.pages)} pages (max {max_pages})"
            )
        for page in pdf.pages:
            page_text = page.extract_text()
            if page_text:
                text_parts.append(page_text)

    full_text = "\n".join(text_parts).strip()
    if not full_text:
        raise ValueError(
            "No extractable text found — document may be scanned/image-only"
        )
    return full_text
